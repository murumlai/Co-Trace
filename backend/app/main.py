"""FastAPI app: auth, upload, job status, engineer & stakeholders views, static serving.

Phase 7 (SOLID refactor): routes depend on abstract service providers from
``dependencies.py`` rather than importing concrete module globals directly.
``app.dependency_overrides`` can be used in tests to inject alternative
implementations without monkeypatching module-level singletons.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import aggregator, comparison
from .audit_log import get_audit_logger
from .auth import (
    AuthenticatedUser,
    ROLE_ADMIN,
    ROLE_CURATOR,
    ROLE_ENGINEER,
    ROLE_STAKEHOLDER,
    ROLE_VIEWER,
    effective_session_ttl,
    get_auth,
    get_identity_provider,
    get_session_store,
    require_recent_auth,
    require_roles,
    require_user,
)
from .auth_providers import EntraOidcIdentityProvider
from .job_registry import job_product_codes
from .rate_limit import SlidingWindowRateLimiter
from .config import settings
from .dependencies import (
    get_analysis_cache,
    get_analyzer_service,
    get_acronym_glossary_store,
    get_feedback_store,
    get_investigation_action_store,
    get_knowledge_ingestion,
    get_knowledge_retriever,
    get_knowledge_staging,
    get_knowledge_store,
    get_orchestrator,
    get_playbook_store,
    get_product_policy_store,
    get_registry,
)
from .knowledge import parsing
from .knowledge.integrity import verify_all_grounding_artifacts
from .knowledge.models import (
    MakerCheckerViolationError,
    PlaybookCreateRequest,
    PlaybookRollbackRequest,
    PlaybookUpdateRequest,
    RevisionNotFoundError,
)
from .knowledge.service import StagingNotFoundError, StagingStateError
from .knowledge.summarizer import ProductKnowledgeError, is_llm_backend_available
from .logging_config import setup_backend_logging, write_frontend_log
from .models import AcronymRollbackRequest, AcronymUpsertRequest, AdminLoginRequest, BatchMetadata, FeedbackCreateRequest, FeedbackEntry, FrontendLogRequest, InvestigationActionCreateRequest, InvestigationActionEntry, InvestigationActionEvent, InvestigationActionUpdateRequest, JobListResponse, JobSummary
from .investigation_action_store import ActionNotFound, ActionStoreUnavailable, ActionVersionConflict
from .product_policy import ProductPolicyUpsertRequest
from .redaction import redact
from .record_views import build_debug_packet, group_units_by_serial
from .upload_storage import UploadStorageError, save_uploads

setup_backend_logging(settings.APP_DEBUG)
log = logging.getLogger("cotrace.main")


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    from . import copilot_client  # noqa: PLC0415

    settings.validate_enterprise_only()
    verify_all_grounding_artifacts(raise_on_failure=(settings.ENVIRONMENT == "production"))
    log.info(
        "Backend started. Provider: %s. Debug: %s. Work dir: %s. Copilot auth mode: %s. Copilot token configured: %s. Copilot CLI configured: %s.",
        settings.LLM_PROVIDER,
        settings.APP_DEBUG,
        settings.WORK_DIR,
        settings.COPILOT_AUTH_MODE or "unset",
        bool(settings.COPILOT_GITHUB_TOKEN),
        copilot_client.is_cli_available(),
    )
    get_registry().load_from_disk()
    yield
    copilot_client.close()
    log.info("Backend stopped.")


app = FastAPI(title="Co-Trace — Manufacturing Log Dashboard", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "").strip() or "unknown"


def _audit(
    request: Request | None,
    user: AuthenticatedUser | None,
    *,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    outcome: str = "success",
    metadata: dict[str, Any] | None = None,
) -> None:
    get_audit_logger().record(
        action=action,
        outcome=outcome,
        resource_type=resource_type,
        resource_id=resource_id,
        actor_id=user.subject_id if user else "anonymous",
        actor_login=user.login if user else "anonymous",
        roles=user.roles if user else (),
        source_ip=_client_ip(request) if request is not None else "",
        metadata=metadata,
    )


_rate_limiter = SlidingWindowRateLimiter()


def get_rate_limiter() -> SlidingWindowRateLimiter:
    return _rate_limiter


def _rate_limit_key(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    user_hdr = (request.headers.get(settings.IIS_USER_HEADER) or "").strip().lower()
    if user_hdr and settings.AUTH_MODE == "iis_headers":
        return f"user:{user_hdr}"
    session_cookie = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if session_cookie and len((settings.JWT_SECRET or "").encode("utf-8")) >= 32:
        try:
            import jwt as _jwt  # noqa: PLC0415

            payload = _jwt.decode(
                session_cookie,
                settings.JWT_SECRET,
                algorithms=["HS256"],
                options={"verify_exp": False},
            )
            sub = str(payload.get("sub") or "").strip()
            if sub:
                return f"sub:{sub}"
        except Exception:  # noqa: BLE001 - fall back to IP bucket
            pass
    return f"ip:{peer}"


@app.middleware("http")
async def log_requests(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        is_mutation = request.method not in {"GET", "HEAD", "OPTIONS"}
        if is_mutation:
            origin = request.headers.get("origin")
            allowed_origins = {*settings.CORS_ORIGINS, settings.FRONTEND_URL.rstrip("/")}
            if (origin and origin not in allowed_origins) or (
                not origin and request.headers.get("sec-fetch-site") == "cross-site"
            ):
                return JSONResponse(status_code=403, content={"detail": "Request origin is not allowed"})
        if settings.RATE_LIMIT_ENABLED and request.url.path != "/api/health/live":
            bucket = "mut" if is_mutation else "read"
            limit = settings.RATE_LIMIT_MUTATION_MAX_REQUESTS if is_mutation else settings.RATE_LIMIT_MAX_REQUESTS
            allowed, retry_after = _rate_limiter.allow(
                f"{bucket}:{_rate_limit_key(request)}",
                limit=limit,
                window_s=settings.RATE_LIMIT_WINDOW_S,
            )
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Please retry shortly."},
                    headers={"Retry-After": str(retry_after)},
                )
    started = time.perf_counter()
    if settings.APP_DEBUG:
        log.debug("%s %s started.", request.method, request.url.path)
    try:
        response = await call_next(request)
    except Exception:
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        log.exception("%s %s failed after %s ms.", request.method, request.url.path, elapsed_ms)
        raise
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    if settings.APP_DEBUG:
        log.debug(
            "%s %s -> %s in %s ms.",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
    elif response.status_code >= 400:
        log.warning(
            "%s %s returned %s in %s ms.",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
    if request.url.path.startswith("/api/") and response.status_code in (401, 403):
        _audit(
            request,
            None,
            action="auth.denied",
            resource_type="endpoint",
            resource_id=request.url.path,
            outcome="denied",
            metadata={"method": request.method, "status_code": response.status_code},
        )
    return response

os.makedirs(settings.WORK_DIR, exist_ok=True)


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
@app.get("/api/auth/github")
@app.get("/api/auth/github/callback")
def github_login_unavailable() -> None:
    raise HTTPException(410, "GitHub sign-in is no longer used. Use enterprise SSO.")


@app.get("/api/auth/config")
def auth_config(provider: Any = Depends(get_identity_provider)) -> dict:
    """Non-secret authentication routing metadata for browser SSO auto-redirect."""
    is_oidc = settings.AUTH_MODE == "entra_oidc" and isinstance(provider, EntraOidcIdentityProvider)
    sso_ready = bool(is_oidc and provider.is_configured())
    return {
        "auth_mode": settings.AUTH_MODE,
        "sso_auto_redirect": sso_ready,
        "sso_login_url": "/api/auth/login" if is_oidc else None,
    }


@app.get("/api/auth/login")
def oidc_login(
    return_to: str = Query(default="/"),
    provider: Any = Depends(get_identity_provider),
) -> RedirectResponse:
    if settings.AUTH_MODE != "entra_oidc" or not isinstance(provider, EntraOidcIdentityProvider):
        raise HTTPException(404, "OIDC login is only enabled when AUTH_MODE=entra_oidc")
    authorize_url, tx_token = provider.build_login_redirect(return_to=return_to)
    redirect = RedirectResponse(url=authorize_url, status_code=302)
    redirect.set_cookie(
        settings.OIDC_TX_COOKIE_NAME,
        tx_token,
        max_age=300,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        path="/api/auth",
    )
    return redirect


@app.get("/api/auth/callback")
def oidc_callback(
    request: Request,
    code: str = Query(default=""),
    state: str = Query(default=""),
    provider: Any = Depends(get_identity_provider),
) -> RedirectResponse:
    if settings.AUTH_MODE != "entra_oidc" or not isinstance(provider, EntraOidcIdentityProvider):
        raise HTTPException(404, "OIDC callback is only enabled when AUTH_MODE=entra_oidc")
    tx_cookie = request.cookies.get(settings.OIDC_TX_COOKIE_NAME)
    user, session_token, return_to = provider.handle_callback(
        code=code,
        state=state,
        tx_cookie=tx_cookie,
    )
    target = f"{settings.FRONTEND_URL.rstrip('/')}{return_to}" if return_to.startswith("/") else settings.FRONTEND_URL
    redirect = RedirectResponse(url=target, status_code=302)
    redirect.delete_cookie(
        settings.OIDC_TX_COOKIE_NAME,
        path="/api/auth",
        secure=settings.COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )
    redirect.set_cookie(
        settings.SESSION_COOKIE_NAME,
        session_token,
        max_age=effective_session_ttl(user.roles),
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    log.info("User signed in via Entra OIDC: %s (roles=%s).", user.login, ",".join(user.roles))
    _audit(
        request,
        user,
        action="auth.login",
        resource_type="session",
        resource_id=user.session_id,
        outcome="success",
        metadata={"auth_method": "entra_oidc"},
    )
    return redirect


@app.post("/api/logout")
def logout(request: Request, response: Response) -> dict:
    token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    actor_id = "anonymous"
    actor_login = "anonymous"
    revoked_jti: str | None = None
    if token and len((settings.JWT_SECRET or "").encode("utf-8")) >= 32:
        try:
            import jwt as _jwt  # noqa: PLC0415

            payload = _jwt.decode(
                token,
                settings.JWT_SECRET,
                algorithms=["HS256"],
                options={"verify_exp": False},
            )
            actor_id = str(payload.get("sub") or "anonymous")
            actor_login = str(payload.get("login") or "anonymous")
            jti = payload.get("jti")
            if isinstance(jti, str) and jti.strip():
                revoked_jti = jti.strip()
                get_session_store().revoke(revoked_jti, exp=payload.get("exp"))
        except Exception:  # noqa: BLE001 - still clear cookie even on malformed token
            pass
    response.delete_cookie(
        settings.SESSION_COOKIE_NAME,
        path="/",
        secure=settings.COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )
    get_audit_logger().record(
        action="auth.logout",
        outcome="success",
        resource_type="session",
        resource_id=revoked_jti,
        actor_id=actor_id,
        actor_login=actor_login,
        source_ip=_client_ip(request),
    )
    return {"ok": True}


@app.post("/api/auth/admin/login")
def admin_login(body: AdminLoginRequest, request: Request, response: Response) -> dict:
    user = get_auth().authenticate_admin(body.username, body.password)
    token = get_auth().create_session_token(user, auth_method="admin_shared")
    response.set_cookie(
        settings.SESSION_COOKIE_NAME,
        token,
        max_age=effective_session_ttl(user.roles),
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    log.info("Admin signed in via local credentials: %s.", user.login)
    _audit(
        request,
        user,
        action="auth.admin_login",
        resource_type="session",
        resource_id=user.session_id,
        outcome="success",
        metadata={"auth_method": "admin_shared"},
    )
    return {
        "ok": True,
        "user": {
            "username": user.login,
            "login": user.login,
            "github_id": user.github_id,
            "workspace_id": user.github_id,
            "is_admin": user.is_admin,
            "role": "admin",
            "name": user.name,
            "avatar_url": user.avatar_url,
        },
    }


@app.get("/api/me")
def me(user: AuthenticatedUser = Depends(require_user)) -> dict:
    return {
        "username": user.login,
        "login": user.login,
        "subject_id": user.subject_id,
        "github_id": user.github_id,
        "workspace_id": user.subject_id,
        "email": user.email,
        "is_admin": user.is_admin,
        "role": "admin" if user.is_admin else "user",
        "primary_role": user.primary_role,
        "roles": list(user.roles),
        "auth_method": user.auth_method,
        "name": user.name,
        "avatar_url": user.avatar_url,
    }


def _get_owned_job(job_id: str, user: AuthenticatedUser, reg: Any) -> Any:
    job = reg.get(job_id)
    if job is None or job.owner_id != user.subject_id:
        raise HTTPException(404, "Job not found")
    return job


def _get_readable_job(job_id: str, user: AuthenticatedUser, reg: Any) -> tuple[Any, list[Any], bool]:
    """Return ``(job, visible_records, is_cross_user_scoped)`` enforcing strict isolation.

    Owners see their full job. Stakeholders with configured ``authorized_products``
    may read cross-user jobs strictly filtered to their authorized product codes.
    """
    job = reg.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    if job.owner_id == user.subject_id:
        return job, job.records, False
    if user.has_role(ROLE_STAKEHOLDER) and user.authorized_products:
        allowed = set(user.authorized_products)
        if job_product_codes(job).intersection(allowed):
            scoped_records = [
                rec for rec in job.records
                if (rec.product_code or "").strip().upper() in allowed
            ]
            return job, scoped_records, True
    raise HTTPException(404, "Job not found")


def _delete_cache_key(cache: Any, key: str, user: AuthenticatedUser) -> bool:
    if user.is_admin:
        return bool(cache.delete_entry(key, actor_id=user.subject_id, actor_is_admin=True))
    if user.has_role(ROLE_CURATOR):
        return bool(
            cache.delete_entry(
                key,
                actor_id=user.subject_id,
                actor_is_admin=False,
                actor_is_curator=True,
            )
        )
    return bool(cache.delete_entry(key, actor_id=user.subject_id, actor_is_admin=False))


# --------------------------------------------------------------------------
# Upload + jobs
# --------------------------------------------------------------------------
def _safe_join(base: str, rel: str) -> str:
    """Prevent path traversal from client-supplied relative paths."""
    rel = rel.replace("\\", "/").lstrip("/")
    target = os.path.normpath(os.path.join(base, rel))
    if not target.startswith(os.path.normpath(base) + os.sep) and target != os.path.normpath(base):
        raise HTTPException(400, "Invalid file path")
    return target


@app.post("/api/upload")
async def upload(
    request: Request,
    background: BackgroundTasks,
    files: list[UploadFile] = File(...),
    paths: list[str] = Form(default=[]),
    force_refresh: bool = Form(default=False),
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    orch: Any = Depends(get_orchestrator),
) -> dict:
    if not files:
        raise HTTPException(400, "No files uploaded")

    job_id = uuid.uuid4().hex
    workdir = os.path.join(settings.WORK_DIR, job_id)
    os.makedirs(workdir, exist_ok=True)
    log.info("Upload started: %s files from %s (job %s).", len(files), user.login, job_id[:8])

    try:
        saved = await save_uploads(files, paths, workdir, job_id[:8])
    except UploadStorageError as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - normalize upload storage failures
        shutil.rmtree(workdir, ignore_errors=True)
        log.exception("Upload failed while storing files for job %s.", job_id[:8])
        raise HTTPException(400, f"Upload failed: {type(exc).__name__}: {exc}") from exc
    log.info("Stored upload for job %s: %s files, %s zip archives.", job_id[:8], saved.file_count, saved.zip_count)

    job = reg.create(
        job_id,
        workdir,
        owner_id=user.subject_id,
        owner_login=user.login,
        owner_role=user.primary_role,
        force_refresh=force_refresh,
        batch=BatchMetadata(
            display_name=_batch_display_name(paths, files, job_id),
            source_file_count=saved.file_count,
            source_zip_count=saved.zip_count,
        ),
    )
    background.add_task(orch.run_job, job_id)
    log.info("Upload queued for processing (job %s).", job_id[:8])
    _audit(
        request,
        user,
        action="job.upload",
        resource_type="job",
        resource_id=job_id,
        metadata={"file_count": saved.file_count, "zip_count": saved.zip_count, "force_refresh": force_refresh},
    )
    return {"job_id": job_id}


def _batch_display_name(paths: list[str], files: list[UploadFile], job_id: str) -> str:
    normalized = [path.replace("\\", "/").strip("/") for path in paths if path]
    roots = {path.split("/", 1)[0] for path in normalized if "/" in path}
    if len(roots) == 1:
        return next(iter(roots))[:120]
    filenames = [os.path.basename(path) for path in normalized] or [upload.filename or "" for upload in files]
    if len(filenames) == 1 and filenames[0]:
        return filenames[0][:120]
    return f"Batch {job_id[:8]}"


@app.get("/api/jobs/{job_id}/status")
def job_status(
    job_id: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> dict:
    job, _records, _scoped = _get_readable_job(job_id, user, reg)
    return job.to_status().model_dump()


def _encode_job_cursor(job: Any) -> str:
    payload = json.dumps([job.created_at, job.job_id], separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_job_cursor(cursor: str | None) -> tuple[float, str] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], str):
            raise ValueError
        return float(value[0]), value[1]
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(400, "Invalid jobs cursor") from exc


@app.get("/api/jobs", response_model=JobListResponse)
def list_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> JobListResponse:
    before = _decode_job_cursor(cursor)
    if user.has_role(ROLE_STAKEHOLDER) and user.authorized_products and hasattr(reg, "list_accessible"):
        jobs, has_more = reg.list_accessible(
            user.subject_id,
            allowed_products=user.authorized_products,
            limit=limit,
            before=before,
        )
    else:
        jobs, has_more = reg.list_owned(
            user.subject_id,
            limit=limit,
            before=before,
        )
    items = [
        JobSummary(
            job_id=job.job_id,
            display_name=job.batch.display_name or f"Batch {job.job_id[:8]}",
            status=job.status,
            progress=job.to_status().progress,
            message=job.message,
            created_at=job.created_at,
            completed_at=job.completed_at,
            result_available=job.status == "done",
            unit_count=len(job.records),
            batch=job.batch,
        )
        for job in jobs
    ]
    next_cursor = _encode_job_cursor(jobs[-1]) if has_more and jobs else None
    return JobListResponse(items=items, next_cursor=next_cursor)


@app.post("/api/jobs/{job_id}/stop")
def stop_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> dict:
    _get_owned_job(job_id, user, reg)
    job = reg.request_cancel(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    log.info("Stop requested for job %s.", job_id[:8])
    _audit(request, user, action="job.stop", resource_type="job", resource_id=job_id)
    return job.to_status().model_dump()


# --------------------------------------------------------------------------
# Engineer view
# --------------------------------------------------------------------------
@app.get("/api/jobs/{job_id}/units")
def units(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> dict:
    _job, records, scoped = _get_readable_job(job_id, user, reg)
    _audit(
        request,
        user,
        action="job.view",
        resource_type="job",
        resource_id=job_id,
        metadata={"view": "units", "cross_user_scoped": scoped, "run_count": len(records)},
    )
    groups = group_units_by_serial(records)
    classification_counts = {"first_pass": 0, "retry_pass": 0, "fail": 0, "unknown": 0}
    for g in groups:
        classification_counts[g.classification] += 1
    return {
        "units": [g.model_dump() for g in groups],
        "run_count": len(records),
        "unique_serial_count": len(groups),
        "classification_counts": classification_counts,
    }


@app.get("/api/jobs/{job_id}/clusters")
def clusters(
    job_id: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> dict:
    _job, records, _scoped = _get_readable_job(job_id, user, reg)
    return {"clusters": aggregator.compute_failure_clusters(records)}


@app.get("/api/jobs/{job_id}/debug-packet", response_class=PlainTextResponse)
def debug_packet(
    job_id: str,
    request: Request,
    unit_id: str | None = None,
    signature: str | None = None,
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> PlainTextResponse:
    job = _get_owned_job(job_id, user, reg)
    try:
        content = build_debug_packet(job.records, unit_id=unit_id, signature=signature)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    _audit(
        request,
        user,
        action="job.debug_packet.export",
        resource_type="job",
        resource_id=job_id,
        metadata={"unit_id": unit_id, "signature": signature},
    )
    return PlainTextResponse(
        content,
        media_type="text/markdown",
        headers={"Content-Disposition": 'attachment; filename="co-trace-debug-packet.md"'},
    )


@app.get("/api/jobs/{job_id}/feedback")
def list_feedback(
    job_id: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    store: Any = Depends(get_feedback_store),
) -> dict:
    _get_owned_job(job_id, user, reg)
    entries = store.list_for_job(job_id, user.subject_id)
    return {"entries": [entry.model_dump() for entry in entries]}


@app.post("/api/jobs/{job_id}/feedback")
def create_feedback(
    req: FeedbackCreateRequest,
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    store: Any = Depends(get_feedback_store),
) -> dict:
    job = _get_owned_job(job_id, user, reg)
    record = next((item for item in job.records if item.unit_id == req.unit_id), None)
    if record is None or record.result != "FAIL":
        raise HTTPException(404, "Failed attempt not found")
    entry = FeedbackEntry(
        feedback_id=uuid.uuid4().hex,
        job_id=job_id,
        owner_id=user.subject_id,
        owner_login=user.login,
        unit_id=record.unit_id,
        signature=record.signature,
        cache_key=record.analysis_cache_key,
        product_code=record.product_code,
        op_id=record.op_id,
        error_code=record.error_code,
        error_message=redact(record.error_message)[:500] or None,
        failing_step=record.failing_step,
        analysis_source=record.analysis_source,
        action=req.action,
        note=redact(req.note)[:2000] or None,
        created_at=datetime.now(timezone.utc).isoformat(),
        expires_at=job.created_at + settings.JOB_TTL_S,
    )
    store.add(entry)
    _audit(
        request,
        user,
        action="feedback.create",
        resource_type="feedback",
        resource_id=entry.feedback_id,
        metadata={"job_id": job_id, "unit_id": record.unit_id, "feedback_action": req.action},
    )
    return entry.model_dump()


@app.get("/api/jobs/{job_id}/actions")
def list_investigation_actions(
    job_id: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    store: Any = Depends(get_investigation_action_store),
) -> dict:
    _get_owned_job(job_id, user, reg)
    try:
        entries = store.list_for_job(job_id, user.subject_id)
    except ActionStoreUnavailable as exc:
        raise _action_store_unavailable() from exc
    return {"entries": [entry.model_dump() for entry in entries]}


@app.post("/api/jobs/{job_id}/actions")
def create_investigation_action(
    request: InvestigationActionCreateRequest,
    job_id: str,
    http_request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    store: Any = Depends(get_investigation_action_store),
) -> dict:
    job = _get_owned_job(job_id, user, reg)
    if bool(request.unit_id) == bool(request.signature):
        raise HTTPException(400, "Provide exactly one unit_id or signature")
    matching = [
        record for record in job.records
        if record.result == "FAIL" and (
            (request.unit_id and record.unit_id == request.unit_id) or
            (request.signature and record.signature == request.signature)
        )
    ]
    if not matching:
        raise HTTPException(404, "Failed attempt or failure family not found")
    now = datetime.now(timezone.utc).isoformat()
    next_action = redact(request.next_action)[:2000].strip()
    if not next_action:
        raise HTTPException(400, "Next action is empty after redaction")
    assignee = redact(request.assignee)[:120].strip() or None
    representative = matching[0]
    event = InvestigationActionEvent(
        version=1,
        actor_id=user.subject_id,
        actor_login=user.login,
        changed_at=now,
        status=request.status,
        assignee=assignee,
        next_action=next_action,
    )
    entry = InvestigationActionEntry(
        action_id=uuid.uuid4().hex,
        job_id=job_id,
        owner_id=user.subject_id,
        owner_login=user.login,
        unit_id=request.unit_id,
        signature=request.signature,
        product_code=representative.product_code,
        error_code=representative.error_code,
        assignee=assignee,
        next_action=next_action,
        status=request.status,
        created_at=now,
        updated_at=now,
        expires_at=job.created_at + settings.JOB_TTL_S,
        history=[event],
    )
    try:
        created = store.create(entry)
    except ActionStoreUnavailable as exc:
        raise _action_store_unavailable() from exc
    _audit(
        http_request,
        user,
        action="action.create",
        resource_type="investigation_action",
        resource_id=created.action_id,
        metadata={"job_id": job_id, "status": created.status},
    )
    return created.model_dump()


@app.patch("/api/jobs/{job_id}/actions/{action_id}")
def update_investigation_action(
    request: InvestigationActionUpdateRequest,
    job_id: str,
    action_id: str,
    http_request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    store: Any = Depends(get_investigation_action_store),
) -> dict:
    _get_owned_job(job_id, user, reg)
    fields_set = set(request.model_fields_set)
    next_action = redact(request.next_action)[:2000].strip() if request.next_action is not None else None
    assignee = redact(request.assignee)[:120].strip() if request.assignee is not None else None
    if "next_action" in fields_set and not next_action:
        raise HTTPException(400, "Next action is empty after redaction")
    try:
        updated = store.update(
            action_id,
            job_id,
            user.subject_id,
            request.expected_version,
            actor_id=user.subject_id,
            actor_login=user.login,
            assignee=assignee,
            next_action=next_action,
            status=request.status,
            fields_set=fields_set,
        )
    except ActionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ActionVersionConflict as exc:
        raise HTTPException(409, {"message": str(exc), "current": exc.current.model_dump()}) from exc
    except ActionStoreUnavailable as exc:
        raise _action_store_unavailable() from exc
    _audit(
        http_request,
        user,
        action="action.update",
        resource_type="investigation_action",
        resource_id=action_id,
        metadata={"job_id": job_id, "version": updated.version, "status": updated.status},
    )
    return updated.model_dump()


def _action_store_unavailable() -> HTTPException:
    return HTTPException(503, {
        "error": "actions_unavailable",
        "message": "Investigation actions are temporarily unavailable. Retry or contact the administrator.",
    })


@app.post("/api/jobs/{job_id}/units/{unit_id}/reanalyze")
def reanalyze(
    job_id: str,
    unit_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    analyzer_svc: Any = Depends(get_analyzer_service),
) -> dict:
    job = _get_owned_job(job_id, user, reg)
    rec = analyzer_svc.reanalyze_unit(job, unit_id)
    if rec is None:
        raise HTTPException(404, "Unit not found")
    _audit(
        request,
        user,
        action="job.reanalyze",
        resource_type="unit",
        resource_id=unit_id,
        metadata={"job_id": job_id},
    )
    return rec.model_dump()


@app.delete("/api/jobs/{job_id}/cache")
def clear_job_cache(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_recent_auth(ROLE_CURATOR, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
    cache: Any = Depends(get_analysis_cache),
) -> dict:
    """Delete only the analysis cache entries used by this job's records.

    Cross-upload cache entries not referenced by the currently loaded job are
    left untouched.
    """
    job = _get_owned_job(job_id, user, reg)
    keys = {rec.analysis_cache_key for rec in job.records if rec.analysis_cache_key}
    deleted = 0
    for key in keys:
        if _delete_cache_key(cache, key, user):
            deleted += 1
        rec_matches = [rec for rec in job.records if rec.analysis_cache_key == key]
        for rec in rec_matches:
            rec.analysis_cache_key = None
    log.info("Cleared %s analysis cache entr%s for job %s.", deleted,
             "y" if deleted == 1 else "ies", job_id[:8])
    _audit(
        request,
        user,
        action="cache.job_clear",
        resource_type="job_cache",
        resource_id=job_id,
        metadata={"deleted": deleted},
    )
    return {"job_id": job_id, "deleted": deleted}


# --------------------------------------------------------------------------
# Stakeholders view
# --------------------------------------------------------------------------
@app.get("/api/jobs/{job_id}/stakeholders")
def stakeholders(
    job_id: str,
    request: Request,
    product: list[str] = Query(default=[]),
    lot: list[str] = Query(default=[]),
    station: list[str] = Query(default=[]),
    start_time: str | None = Query(default=None),
    end_time: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> dict:
    job, records, is_cross_user = _get_readable_job(job_id, user, reg)
    requested_products = set(product)
    if is_cross_user and not requested_products:
        requested_products = set(user.authorized_products)
    try:
        view = aggregator.build_stakeholder_view(
            records,
            product_codes=requested_products,
            lot_ids=set(lot),
            station_keys=set(station),
            start_time=start_time,
            end_time=end_time,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    _audit(
        request,
        user,
        action="job.view",
        resource_type="job",
        resource_id=job_id,
        metadata={"view": "stakeholders", "cross_user_scoped": is_cross_user},
    )
    view["batch"] = job.batch.model_dump()
    return view


@app.get("/api/jobs/{job_id}/comparison")
def stakeholder_comparison(
    job_id: str,
    product: list[str] = Query(default=[]),
    lot: list[str] = Query(default=[]),
    station: list[str] = Query(default=[]),
    start_time: str | None = Query(default=None),
    end_time: str | None = Query(default=None),
    target_metric: str | None = Query(default=None),
    target_percent: float | None = Query(default=None, ge=0, le=100),
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_ADMIN)),
    reg: Any = Depends(get_registry),
) -> dict:
    job, _records, is_cross_user = _get_readable_job(job_id, user, reg)
    allow_cross_owner = bool(user.has_role(ROLE_STAKEHOLDER) and user.authorized_products)
    if allow_cross_owner and hasattr(reg, "list_accessible"):
        candidates, next_cursor = reg.list_accessible(
            user.subject_id,
            allowed_products=user.authorized_products,
            limit=10000,
        )
    else:
        candidates, next_cursor = reg.list_owned(user.subject_id, limit=10000)
    requested_products = set(product)
    if is_cross_user:
        allowed = set(user.authorized_products)
        if not requested_products:
            requested_products = allowed
        elif not {p.strip().upper() for p in requested_products}.issubset(allowed):
            requested_products = {p for p in requested_products if p.strip().upper() in allowed} or {"__UNAUTHORIZED__"}
    return comparison.compare_jobs(
        job,
        candidates,
        product_codes=requested_products,
        lot_ids=set(lot),
        station_keys=set(station),
        start_time=start_time,
        end_time=end_time,
        target_metric=target_metric,
        target_percent=target_percent,
        history_complete=next_cursor is None,
        allow_cross_owner=allow_cross_owner,
    )


@app.post("/api/logs/frontend")
async def frontend_log(
    body: FrontendLogRequest,
    user: AuthenticatedUser = Depends(require_user),  # noqa: ARG001
) -> dict:
    write_frontend_log(body.level, body.message, body.context)
    return {"ok": True}


@app.get("/api/cache/analysis")
def list_analysis_cache(
    user: AuthenticatedUser = Depends(require_roles(ROLE_ENGINEER, ROLE_CURATOR, ROLE_ADMIN)),
    cache: Any = Depends(get_analysis_cache),
) -> dict:
    return {"entries": cache.list_entries(actor_is_admin=user.is_admin)}


@app.delete("/api/cache/analysis")
def purge_analysis_cache_by_product(
    product: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_recent_auth(ROLE_CURATOR, ROLE_ADMIN)),
    cache: Any = Depends(get_analysis_cache),
) -> dict:
    product_code = (product or "").strip()
    if not product_code:
        raise HTTPException(400, "product query parameter is required")
    purged = cache.purge_by_product(
        product_code,
        actor_is_admin=user.is_admin,
        actor_is_curator=user.has_role(ROLE_CURATOR),
    )
    _audit(
        request,
        user,
        action="cache.product_purge",
        resource_type="analysis_cache",
        resource_id=product_code,
        metadata={"product_code": product_code, "purged_count": purged},
    )
    return {
        "product": product_code,
        "purged": purged,
    }


@app.delete("/api/cache/analysis/{cache_key}")
def clear_analysis_cache(
    cache_key: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_recent_auth(ROLE_CURATOR, ROLE_ADMIN)),
    cache: Any = Depends(get_analysis_cache),
) -> dict:
    deleted = _delete_cache_key(cache, cache_key, user)
    _audit(
        request,
        user,
        action="cache.entry_delete",
        resource_type="analysis_cache",
        resource_id=cache_key,
        metadata={"deleted": deleted},
    )
    return {
        "cache_key": cache_key,
        "deleted": deleted,
    }


# --------------------------------------------------------------------------
# Product-aware diagnosis: knowledge pack management
# --------------------------------------------------------------------------
_ALLOWED_DOC_EXTS = {".pdf", ".docx", ".xlsx"}
_KNOWLEDGE_JOB_LIMIT = 50
_knowledge_job_lock = threading.Lock()
_knowledge_jobs: dict[str, dict[str, Any]] = {}


def _sanitize_filename(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    return cleaned or "document"


def _knowledge_status(store: Any) -> dict:
    manifest = store.load_manifest()
    return {
        "enabled": settings.PRODUCT_KNOWLEDGE_ENABLED,
        "llm_available": is_llm_backend_available(),
        "summary_model": settings.PRODUCT_KNOWLEDGE_SUMMARY_MODEL,
        "source_dirs": settings.PRODUCT_KNOWLEDGE_SOURCE_DIRS,
        "docs_dir": settings.PRODUCT_KNOWLEDGE_DOCS_DIR,
        "manifest": manifest.model_dump() if manifest else None,
    }


def _uploaded_document_state(filename: str, store: Any) -> dict:
    safe_filename = _sanitize_filename(filename)
    dest = os.path.join(settings.PRODUCT_KNOWLEDGE_DOCS_DIR, safe_filename)
    exists = os.path.isfile(dest)
    doc_id = None
    product_code = None
    category = None
    size_bytes = 0
    knowledge_exists = False
    if exists:
        doc = parsing.describe_document(dest, source_root=settings.PRODUCT_KNOWLEDGE_DOCS_DIR)
        doc_id = doc.doc_id
        product_code = doc.product_code
        category = doc.category
        size_bytes = doc.size_bytes
        manifest = store.load_manifest()
        knowledge_exists = bool(
            manifest and any(meta.doc_id == doc.doc_id for meta in manifest.documents)
        )
    return {
        "filename": safe_filename,
        "exists": exists,
        "knowledge_exists": knowledge_exists,
        "doc_id": doc_id,
        "product_code": product_code,
        "category": category,
        "size_bytes": size_bytes,
    }


@app.get("/api/knowledge")
def knowledge_status(
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    store: Any = Depends(get_knowledge_store),
) -> dict:
    return _knowledge_status(store)


@app.get("/api/knowledge/upload/check")
def knowledge_upload_check(
    filename: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    store: Any = Depends(get_knowledge_store),
) -> dict:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in _ALLOWED_DOC_EXTS:
        raise HTTPException(400, f"Unsupported document type: {ext or 'unknown'} (PDF/DOCX/XLSX only)")
    return _uploaded_document_state(filename, store)


@app.get("/api/knowledge/scan")
def knowledge_scan(
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    store: Any = Depends(get_knowledge_store),  # noqa: ARG001
) -> dict:
    docs = parsing.scan_source_documents()
    return {
        "documents": [
            {
                "doc_id": d.doc_id,
                "filename": d.filename,
                "product_code": d.product_code,
                "category": d.category,
                "source_root": d.source_root,
                "size_bytes": d.size_bytes,
                "warnings": d.warnings,
            }
            for d in docs
        ]
    }


@app.get("/api/knowledge/sections")
def knowledge_sections(
    product: str | None = None,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    store: Any = Depends(get_knowledge_store),
) -> dict:
    sections = store.iter_sections()
    if product:
        sections = [s for s in sections if (s.product_code or "UNKNOWN") == product]
    return {"sections": [s.model_dump() for s in sections]}


@app.get("/api/knowledge/sections/{section_id}")
def knowledge_section(
    section_id: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    store: Any = Depends(get_knowledge_store),
) -> dict:
    for section in store.iter_sections():
        if section.section_id == section_id:
            return section.model_dump()
    raise HTTPException(404, "Section not found")


@app.get("/api/knowledge/playbooks")
def list_playbooks(
    product: str | None = None,
    status: str | None = None,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    store: Any = Depends(get_playbook_store),
) -> dict:
    return {"entries": [
        entry.model_dump()
        for entry in store.list_entries(product_code=product, review_status=status)
    ]}


@app.post("/api/knowledge/playbooks")
def create_playbook(
    req: PlaybookCreateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_playbook_store),
) -> dict:
    try:
        entry = store.create(uuid.uuid4().hex, req, owner=user.login)
    except MakerCheckerViolationError as exc:
        _audit(
            request,
            user,
            action="playbook.create",
            resource_type="playbook",
            resource_id="",
            outcome="denied",
            metadata={"product_code": req.product_code, "review_status": req.review_status, "reason": "maker_checker"},
        )
        raise HTTPException(403, str(exc)) from exc
    dumped = entry.model_dump()
    _audit(
        request,
        user,
        action="playbook.create",
        resource_type="playbook",
        resource_id=str(dumped.get("playbook_id") or ""),
        metadata={"product_code": req.product_code, "review_status": req.review_status, "version": dumped.get("version")},
    )
    return dumped


@app.patch("/api/knowledge/playbooks/{playbook_id}")
def update_playbook(
    playbook_id: str,
    req: PlaybookUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_playbook_store),
) -> dict:
    try:
        entry = store.update(playbook_id, req, actor=user.login)
    except MakerCheckerViolationError as exc:
        _audit(
            request,
            user,
            action="playbook.approve" if req.review_status == "reviewed" else "playbook.update",
            resource_type="playbook",
            resource_id=playbook_id,
            outcome="denied",
            metadata={"reason": "maker_checker"},
        )
        raise HTTPException(403, str(exc)) from exc
    if entry is None:
        raise HTTPException(404, "Playbook not found")
    _audit(
        request,
        user,
        action="playbook.approve" if req.review_status == "reviewed" else "playbook.update",
        resource_type="playbook",
        resource_id=playbook_id,
        metadata={
            "review_status": entry.review_status,
            "version": entry.version,
            "approved_by": entry.approved_by,
        },
    )
    return entry.model_dump()


@app.post("/api/knowledge/playbooks/{playbook_id}/rollback")
def rollback_playbook(
    playbook_id: str,
    req: PlaybookRollbackRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_playbook_store),
) -> dict:
    try:
        entry = store.rollback(playbook_id, req.version, actor=user.login)
    except RevisionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    if entry is None:
        raise HTTPException(404, "Playbook not found")
    _audit(
        request,
        user,
        action="playbook.rollback",
        resource_type="playbook",
        resource_id=playbook_id,
        metadata={"target_version": req.version, "version": entry.version, "review_status": entry.review_status},
    )
    return entry.model_dump()


@app.delete("/api/knowledge/playbooks/{playbook_id}")
def retire_playbook(
    playbook_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_playbook_store),
) -> dict:
    entry = store.retire(playbook_id, actor=user.login)
    if entry is None:
        raise HTTPException(404, "Playbook not found")
    _audit(
        request,
        user,
        action="playbook.retire",
        resource_type="playbook",
        resource_id=playbook_id,
        metadata={"version": entry.version},
    )
    return entry.model_dump()


@app.get("/api/knowledge/acronyms")
def list_acronyms(
    product: str | None = None,
    status: str | None = None,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    store: Any = Depends(get_acronym_glossary_store),
) -> dict:
    entries = store.list_entries(product_code=product, status=status)
    return {
        "enabled": settings.PRODUCT_ACRONYM_GLOSSARY_ENABLED,
        "unknown_append_enabled": settings.PRODUCT_ACRONYM_UNKNOWN_APPEND_ENABLED,
        "entries": [e.model_dump() for e in entries],
    }


@app.post("/api/knowledge/acronyms")
def upsert_acronym(
    req: AcronymUpsertRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_acronym_glossary_store),
) -> dict:
    acronym = (req.acronym or "").strip()
    if not acronym:
        raise HTTPException(400, "acronym is required")
    if req.status == "approved" and not (req.definition or "").strip():
        raise HTTPException(400, "definition is required to approve an acronym")
    try:
        entry = store.upsert_entry(
            acronym=acronym,
            definition=req.definition,
            product_code=req.product_code,
            status=req.status,
            notes=req.notes,
            source="manual",
            actor=user.login,
        )
    except MakerCheckerViolationError as exc:
        _audit(
            request,
            user,
            action="acronym.approve" if req.status == "approved" else "acronym.upsert",
            resource_type="acronym",
            resource_id=acronym.upper(),
            outcome="denied",
            metadata={"product_code": req.product_code, "status": req.status, "reason": "maker_checker"},
        )
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    log.info("Acronym glossary upsert: %s (%s) -> %s.", entry.acronym, entry.product_code or "global", entry.status)
    _audit(
        request,
        user,
        action="acronym.approve" if entry.status == "approved" else "acronym.upsert",
        resource_type="acronym",
        resource_id=entry.acronym,
        metadata={
            "product_code": entry.product_code,
            "status": entry.status,
            "version": entry.version,
            "approved_by": entry.approved_by,
        },
    )
    return entry.model_dump()


@app.post("/api/knowledge/acronyms/rollback")
def rollback_acronym(
    req: AcronymRollbackRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_acronym_glossary_store),
) -> dict:
    acronym = (req.acronym or "").strip()
    if not acronym:
        raise HTTPException(400, "acronym is required")
    try:
        entry = store.rollback_entry(acronym, req.product_code, req.version, actor=user.login)
    except RevisionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    if entry is None:
        raise HTTPException(404, "Acronym not found")
    _audit(
        request,
        user,
        action="acronym.rollback",
        resource_type="acronym",
        resource_id=entry.acronym,
        metadata={"target_version": req.version, "version": entry.version, "status": entry.status},
    )
    return entry.model_dump()


@app.delete("/api/knowledge/acronyms")
def delete_acronym(
    acronym: str,
    request: Request,
    product: str | None = None,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_acronym_glossary_store),
) -> dict:
    if not store.delete_entry(acronym, product):
        raise HTTPException(404, "Acronym not found")
    log.info("Deleted acronym glossary entry %s (%s).", acronym.upper(), product or "global")
    _audit(
        request,
        user,
        action="acronym.delete",
        resource_type="acronym",
        resource_id=acronym.upper(),
        metadata={"product_code": product},
    )
    return {"deleted": acronym.upper(), "product_code": product}


@app.post("/api/knowledge/stage")
async def knowledge_stage_upload(
    request: Request,
    file: UploadFile = File(...),
    duplicate_policy: str = Form("error"),
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    store: Any = Depends(get_knowledge_store),
    staging: Any = Depends(get_knowledge_staging),
) -> dict:
    """Step 1 of two-step curator upload: parse, redact, and preview without calling the LLM."""
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in _ALLOWED_DOC_EXTS:
        raise HTTPException(400, f"Unsupported document type: {ext or 'unknown'} (PDF/DOCX/XLSX only)")
    existing = _uploaded_document_state(file.filename or "", store)
    policy = (duplicate_policy or "error").strip().lower()
    if policy not in {"error", "replace", "keep"}:
        raise HTTPException(400, "duplicate_policy must be one of: error, replace, keep")
    if existing["exists"] and policy == "error":
        raise HTTPException(409, f"{existing['filename']} already exists in the product-docs folder.")

    stage_id, staged_path = staging.allocate_stage_path(existing["filename"])
    size = 0
    limit = settings.PRODUCT_KNOWLEDGE_UPLOAD_MAX_BYTES
    try:
        with open(staged_path, "wb") as fh:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    fh.close()
                    os.remove(staged_path)
                    raise HTTPException(400, f"Document exceeds size limit ({limit} bytes)")
                fh.write(chunk)
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(400, f"Could not stage document: {exc}") from exc

    try:
        record = staging.stage_file(
            staged_path,
            filename=existing["filename"],
            staged_by=user.login,
            duplicate_policy=policy,
            stage_id=stage_id,
        )
    except ProductKnowledgeError as exc:
        staging.reject(stage_id)
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        staging.reject(stage_id)
        raise HTTPException(400, f"Could not parse staged document: {type(exc).__name__}: {exc}") from exc

    _audit(
        request,
        user,
        action="knowledge.stage",
        resource_type="knowledge_document",
        resource_id=record.stage_id,
        metadata={
            "filename": record.filename,
            "product_code": record.product_code,
            "section_count": len(record.sections),
            "total_redaction_hits": record.total_redaction_hits,
            "egress_safe": record.egress_safe,
        },
    )
    return record.model_dump()


@app.get("/api/knowledge/stage/{stage_id}")
def knowledge_stage_preview(
    stage_id: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    staging: Any = Depends(get_knowledge_staging),
) -> dict:
    record = staging.get(stage_id)
    if record is None:
        raise HTTPException(404, "Staged document not found")
    return record.model_dump()


@app.post("/api/knowledge/stage/{stage_id}/approve")
def knowledge_stage_approve(
    stage_id: str,
    request: Request,
    background: BackgroundTasks,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    ingestion: Any = Depends(get_knowledge_ingestion),
    retriever: Any = Depends(get_knowledge_retriever),
    staging: Any = Depends(get_knowledge_staging),
    product_policy: Any = Depends(get_product_policy_store),
) -> dict:
    """Step 2 of two-step curator upload: approve scrubbed preview and trigger summarization."""
    try:
        record, dest = staging.approve(
            stage_id,
            approved_by=user.login,
            dest_dir=settings.PRODUCT_KNOWLEDGE_DOCS_DIR,
            product_policy=product_policy,
        )
    except StagingNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except StagingStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ProductKnowledgeError as exc:
        _audit(
            request,
            user,
            action="knowledge.stage_approve",
            resource_type="knowledge_document",
            resource_id=stage_id,
            outcome="denied",
            metadata={"reason": "dlp_egress_blocked"},
        )
        raise HTTPException(400, str(exc)) from exc

    job = _create_knowledge_job("upload", record.filename)
    background.add_task(
        _run_uploaded_document_knowledge_job,
        job["job_id"],
        ingestion,
        retriever,
        dest,
        user.login,
    )
    _audit(
        request,
        user,
        action="knowledge.stage_approve",
        resource_type="knowledge_document",
        resource_id=stage_id,
        metadata={"filename": record.filename, "product_code": record.product_code, "job_id": job["job_id"]},
    )
    return {
        "stage_id": record.stage_id,
        "filename": record.filename,
        "status": record.status,
        "approved_by": record.approved_by,
        "approved_at": record.approved_at,
        "job_id": job["job_id"],
        "job": job,
    }


@app.delete("/api/knowledge/stage/{stage_id}")
def knowledge_stage_reject(
    stage_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    staging: Any = Depends(get_knowledge_staging),
) -> dict:
    if not staging.reject(stage_id):
        raise HTTPException(404, "Staged document not found")
    _audit(
        request,
        user,
        action="knowledge.stage_reject",
        resource_type="knowledge_document",
        resource_id=stage_id,
    )
    return {"stage_id": stage_id, "deleted": True}


@app.post("/api/knowledge/upload")
async def knowledge_upload(
    request: Request,
    background: BackgroundTasks,
    file: UploadFile = File(...),
    duplicate_policy: str = Form("error"),
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    ingestion: Any = Depends(get_knowledge_ingestion),
    retriever: Any = Depends(get_knowledge_retriever),
    store: Any = Depends(get_knowledge_store),
) -> dict:
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in _ALLOWED_DOC_EXTS:
        raise HTTPException(400, f"Unsupported document type: {ext or 'unknown'} (PDF/DOCX/XLSX only)")
    os.makedirs(settings.PRODUCT_KNOWLEDGE_DOCS_DIR, exist_ok=True)
    existing = _uploaded_document_state(file.filename or "", store)
    policy = (duplicate_policy or "error").strip().lower()
    if policy not in {"error", "replace", "keep"}:
        raise HTTPException(400, "duplicate_policy must be one of: error, replace, keep")
    dest = os.path.join(settings.PRODUCT_KNOWLEDGE_DOCS_DIR, existing["filename"])
    if existing["exists"] and policy == "error":
        raise HTTPException(409, f"{existing['filename']} already exists in the product-docs folder.")
    if existing["exists"] and policy == "keep":
        await file.close()
        if existing["knowledge_exists"]:
            return {
                "filename": existing["filename"],
                "job_id": None,
                "job": None,
                "kept_existing": True,
                "knowledge_exists": True,
                "message": f"Kept existing {existing['filename']}; knowledge already exists.",
            }
        job = _create_knowledge_job("upload", existing["filename"])
        background.add_task(
            _run_uploaded_document_knowledge_job,
            job["job_id"],
            ingestion,
            retriever,
            dest,
            user.login,
        )
        return {
            "filename": existing["filename"],
            "job_id": job["job_id"],
            "job": job,
            "kept_existing": True,
            "knowledge_exists": False,
        }
    size = 0
    limit = settings.PRODUCT_KNOWLEDGE_UPLOAD_MAX_BYTES
    try:
        with open(dest, "wb") as fh:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    fh.close()
                    os.remove(dest)
                    raise HTTPException(400, f"Document exceeds size limit ({limit} bytes)")
                fh.write(chunk)
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(400, f"Could not store document: {exc}") from exc
    log.info("Product doc uploaded: %s (%s bytes).", os.path.basename(dest), size)
    job = _create_knowledge_job("upload", os.path.basename(dest))
    background.add_task(
        _run_uploaded_document_knowledge_job,
        job["job_id"],
        ingestion,
        retriever,
        dest,
        user.login,
    )
    _audit(
        request,
        user,
        action="knowledge.upload",
        resource_type="knowledge_document",
        resource_id=os.path.basename(dest),
        metadata={"size_bytes": size, "duplicate_policy": policy},
    )
    return {
        "filename": os.path.basename(dest),
        "job_id": job["job_id"],
        "job": job,
        "replaced_existing": existing["exists"] and policy == "replace",
    }


@app.get("/api/knowledge/jobs/{job_id}")
def knowledge_job(
    job_id: str,
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
) -> dict:
    job = _knowledge_job_snapshot(job_id)
    if job is None:
        raise HTTPException(404, "Knowledge job not found")
    return job


@app.post("/api/knowledge/rebuild")
def knowledge_rebuild(
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    ingestion: Any = Depends(get_knowledge_ingestion),
    retriever: Any = Depends(get_knowledge_retriever),
) -> dict:
    manifest = _rebuild_knowledge(ingestion, retriever, triggered_by=user.login)
    _audit(request, user, action="knowledge.rebuild", resource_type="knowledge_pack", resource_id="pack")
    return {"manifest": manifest}


@app.delete("/api/knowledge/documents/{doc_id}")
def knowledge_delete_document(
    doc_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    ingestion: Any = Depends(get_knowledge_ingestion),
    retriever: Any = Depends(get_knowledge_retriever),
) -> dict:
    search_dirs = [*settings.PRODUCT_KNOWLEDGE_SOURCE_DIRS, settings.PRODUCT_KNOWLEDGE_DOCS_DIR]
    allowed_roots = [
        os.path.normcase(os.path.abspath(root))
        for root in search_dirs
        if root and os.path.isdir(root)
    ]
    target = next(
        (doc for doc in parsing.scan_source_documents(source_dirs=search_dirs)
         if doc.doc_id == doc_id),
        None,
    )
    removed_filename: str | None = target.filename if target is not None else None
    if target is not None:
        doc_path = os.path.abspath(target.path)
        if not any(
            os.path.normcase(doc_path).startswith(root + os.sep) for root in allowed_roots
        ):
            raise HTTPException(403, "Document is outside the allowed knowledge directories.")
    # Prune the doc from the curated pack directly — no LLM rebuild needed, so
    # deletion is instant and works even without a summarization backend.
    manifest, pruned = ingestion.remove_document(doc_id)
    if target is None and not pruned:
        raise HTTPException(404, "Document not found in the product-knowledge sources.")
    retriever.invalidate()
    log.info("Removed product doc %s (%s) from knowledge pack.", doc_id, removed_filename or doc_id)
    _audit(
        request,
        user,
        action="knowledge.document_delete",
        resource_type="knowledge_document",
        resource_id=doc_id,
        metadata={"filename": removed_filename},
    )
    return {
        "deleted": removed_filename or doc_id,
        "manifest": manifest.model_dump() if manifest else None,
    }


@app.delete("/api/knowledge")
def knowledge_delete_pack(
    request: Request,
    user: AuthenticatedUser = Depends(require_recent_auth(ROLE_ADMIN)),
    store: Any = Depends(get_knowledge_store),
    retriever: Any = Depends(get_knowledge_retriever),
) -> dict:
    store.delete_pack()
    retriever.invalidate()
    log.info("Deleted the entire product-knowledge pack.")
    _audit(request, user, action="knowledge.pack_delete", resource_type="knowledge_pack", resource_id="pack")
    return {"ok": True}


def _rebuild_knowledge(
    ingestion: Any,
    retriever: Any,
    *,
    triggered_by: str | None = None,
) -> dict | None:
    try:
        try:
            manifest = ingestion.rebuild(triggered_by=triggered_by)
        except TypeError:
            manifest = ingestion.rebuild()
    except ProductKnowledgeError as exc:
        raise HTTPException(503, str(exc)) from exc
    retriever.invalidate()
    return manifest.model_dump()


def _build_uploaded_document_knowledge(
    ingestion: Any,
    retriever: Any,
    path: str,
    progress: Any | None = None,
    uploaded_by: str | None = None,
) -> dict | None:
    source_dirs = [*settings.PRODUCT_KNOWLEDGE_SOURCE_DIRS, settings.PRODUCT_KNOWLEDGE_DOCS_DIR]
    docs = parsing.scan_source_documents(source_dirs=source_dirs)
    try:
        if hasattr(ingestion, "build"):
            try:
                manifest = ingestion.build(
                    docs,
                    progress=progress,
                    uploaded_by=uploaded_by,
                    source_origin="ui_upload",
                    target_filename=os.path.basename(path),
                )
            except TypeError:
                manifest = ingestion.build(docs, progress=progress)
        else:
            manifest = ingestion.rebuild()
    except ProductKnowledgeError as exc:
        raise HTTPException(503, str(exc)) from exc
    retriever.invalidate()
    return manifest.model_dump()


def _create_knowledge_job(kind: str, filename: str | None = None) -> dict:
    job = {
        "job_id": uuid.uuid4().hex,
        "kind": kind,
        "filename": filename,
        "status": "pending",
        "progress": {"processed": 0, "total": 1},
        "message": "Queued",
        "error": None,
        "manifest": None,
    }
    with _knowledge_job_lock:
        _knowledge_jobs[job["job_id"]] = job
        while len(_knowledge_jobs) > _KNOWLEDGE_JOB_LIMIT:
            oldest = next(iter(_knowledge_jobs))
            _knowledge_jobs.pop(oldest, None)
    return _copy_knowledge_job(job)


def _knowledge_job_snapshot(job_id: str) -> dict | None:
    with _knowledge_job_lock:
        job = _knowledge_jobs.get(job_id)
        return _copy_knowledge_job(job) if job else None


def _update_knowledge_job(job_id: str, **updates: Any) -> None:
    with _knowledge_job_lock:
        job = _knowledge_jobs.get(job_id)
        if job is None:
            return
        job.update(updates)


def _copy_knowledge_job(job: dict[str, Any]) -> dict[str, Any]:
    copied = dict(job)
    copied["progress"] = dict(job.get("progress") or {})
    return copied


def _run_uploaded_document_knowledge_job(
    job_id: str,
    ingestion: Any,
    retriever: Any,
    path: str,
    uploaded_by: str | None = None,
) -> None:
    filename = os.path.basename(path)
    _update_knowledge_job(
        job_id,
        status="running",
        progress={"processed": 0, "total": 1},
        message=f"Preparing {filename}",
    )

    def progress(processed: int, total: int, message: str) -> None:
        _update_knowledge_job(
            job_id,
            status="running",
            progress={"processed": processed, "total": max(1, total)},
            message=message,
        )

    try:
        manifest = _build_uploaded_document_knowledge(
            ingestion,
            retriever,
            path,
            progress=progress,
            uploaded_by=uploaded_by,
        )
    except Exception as exc:  # noqa: BLE001 - surface ingestion failures through job status
        detail = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
        log.exception("Knowledge upload job %s failed for %s.", job_id[:8], filename)
        _update_knowledge_job(job_id, status="error", message=str(detail), error=str(detail))
        return

    _update_knowledge_job(
        job_id,
        status="done",
        progress={"processed": 1, "total": 1},
        message=f"Ingested {filename}",
        manifest=manifest,
    )


@app.get("/api/policy/products")
def list_product_policies(
    user: AuthenticatedUser = Depends(require_roles(ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)),  # noqa: ARG001
    policy: Any = Depends(get_product_policy_store),
) -> dict:
    return {
        "strict_mode": settings.STRICT_PRODUCT_CLASSIFICATION,
        "entries": [entry.model_dump() for entry in policy.list_entries()],
    }


@app.post("/api/policy/products")
def upsert_product_policy(
    req: ProductPolicyUpsertRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    policy: Any = Depends(get_product_policy_store),
) -> dict:
    try:
        entry = policy.set_classification(
            req.product_code,
            req.classification,
            actor=user.login,
            notes=req.notes,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    _audit(
        request,
        user,
        action="policy.product_upsert",
        resource_type="product_policy",
        resource_id=entry.product_code,
        metadata={"classification": entry.classification},
    )
    return entry.model_dump()


@app.delete("/api/policy/products/{product_code}")
def delete_product_policy(
    product_code: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN)),
    policy: Any = Depends(get_product_policy_store),
) -> dict:
    if not policy.delete_entry(product_code):
        raise HTTPException(404, "Product policy entry not found")
    _audit(
        request,
        user,
        action="policy.product_delete",
        resource_type="product_policy",
        resource_id=product_code.strip().upper(),
    )
    return {"deleted": product_code.strip().upper()}


@app.get("/api/health/live")
def health_live() -> dict:
    return {"status": "ok"}


@app.get("/api/health")
def health(user: AuthenticatedUser = Depends(require_user)) -> dict:  # noqa: ARG001
    from . import copilot_client  # noqa: PLC0415

    return {
        "status": "ok",
        "llm_provider": settings.LLM_PROVIDER,
        "copilot_gh_host": settings.COPILOT_GH_HOST,
        "debug": settings.APP_DEBUG,
        "llm_auth": {
            "copilot_http_configured": copilot_client.is_http_available(),
            "copilot_cli_configured": copilot_client.is_cli_available(),
            "copilot_token_configured": bool(settings.COPILOT_GITHUB_TOKEN),
        },
    }


# --------------------------------------------------------------------------
# Static frontend (built React assets), served last so /api takes precedence.
# --------------------------------------------------------------------------
_FRONTEND_DIST = os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "dist")
if os.path.isdir(_FRONTEND_DIST):
    app.mount("/assets", StaticFiles(directory=os.path.join(_FRONTEND_DIST, "assets")), name="assets")

    @app.get("/{full_path:path}")
    def spa(full_path: str) -> FileResponse:
        index = os.path.join(_FRONTEND_DIST, "index.html")
        return FileResponse(index)
