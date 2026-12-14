"""Persistent local cache for LLM failure analysis results.

The cache is intentionally keyed by the redacted context, provider/model
identity, and prompt/cache version. It stores only the final diagnosis text and
small metadata, never the raw prompt or log excerpt.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any

from .config import normalize_llm_provider, settings

log = logging.getLogger("cotrace.cache")

_CACHE_SCHEMA_VERSION = 1
# Bumped for hardened prompt fencing, output validation, and cache governance.
_CACHE_PROMPT_VERSION = "analysis-v6"
# SDK-era key label kept so the HTTPS transport reuses existing entries; transport is not identity.
_COPILOT_CACHE_PROVIDER = "copilot_sdk"
_lock = threading.Lock()


def make_key(
    *,
    error_code: str | None,
    error_message: str | None,
    context: str,
    context_source: str,
    signature: str,
    product_code: str | None = None,
    op_id: str | None = None,
    failing_step: str | None = None,
    knowledge_hash: str | None = None,
    knowledge_sections: str | None = None,
    knowledge_categories: str | None = None,
    acronym_glossary_hash: str | None = None,
    prompt_version: str | None = None,
) -> str:
    payload = {
        "schema_version": _CACHE_SCHEMA_VERSION,
        "prompt_version": prompt_version or _CACHE_PROMPT_VERSION,
        "provider": _cache_provider(),
        "model_identity": _model_identity(),
        "signature": signature,
        "error_code": error_code or "",
        "error_message": error_message or "",
        "context_source": context_source,
        "context": context or "",
        "product_code": product_code or "",
        "op_id": op_id or "",
        "failing_step": failing_step or "",
        "knowledge_hash": knowledge_hash or "",
        "knowledge_sections": knowledge_sections or "",
        "knowledge_categories": knowledge_categories or "",
        "acronym_glossary_hash": acronym_glossary_hash or "",
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _is_eligible_for_cross_user_reuse(entry: dict[str, Any], min_confidence: float) -> bool:
    if entry.get("reviewed") is True or entry.get("is_admin_saved") is True:
        return True
    if entry.get("needs_more_evidence") is True:
        return False
    raw_conf = entry.get("confidence")
    if isinstance(raw_conf, bool) or raw_conf is None:
        return False
    try:
        conf = float(raw_conf)
    except (TypeError, ValueError):
        return False
    return conf >= min_confidence


def get_entry(
    cache_key: str,
    *,
    requester_id: str | None = None,
    min_confidence: float | None = None,
    expected_knowledge_hash: str | None = None,
    expected_prompt_version: str | None = None,
) -> dict[str, Any] | None:
    if not settings.ANALYSIS_CACHE_ENABLED:
        return None
    target_prompt_version = expected_prompt_version or _CACHE_PROMPT_VERSION
    threshold = (
        settings.ANALYSIS_CACHE_SHARED_MIN_CONFIDENCE
        if min_confidence is None
        else float(min_confidence)
    )
    with _lock:
        data = _load()
        entry = data["entries"].get(cache_key)
        if not entry:
            return None
        stored_prompt_version = entry.get("prompt_version")
        if stored_prompt_version and stored_prompt_version != target_prompt_version:
            return None
        if expected_knowledge_hash is not None:
            stored_kh = str((entry.get("metadata") or {}).get("knowledge_hash") or "")
            if stored_kh != str(expected_knowledge_hash):
                return None
        req_id = (requester_id or "").strip()
        if req_id:
            owner_id = str(entry.get("created_by") or "").strip()
            if owner_id != req_id and not _is_eligible_for_cross_user_reuse(entry, threshold):
                return None
        entry["last_used_at"] = _now()
        entry["hit_count"] = int(entry.get("hit_count", 0)) + 1
        _save(data)
        return dict(entry)


def set_entry(
    cache_key: str,
    *,
    root_cause: str,
    suggested_solution: str,
    source: str,
    metadata: dict[str, Any],
    confidence: float | None = None,
    root_cause_category: str | None = None,
    evidence_summary: str | None = None,
    next_debug_action: str | None = None,
    likely_owner: str | None = None,
    safety_or_escape_risk: str | None = None,
    needs_more_evidence: bool | None = None,
) -> None:
    if not settings.ANALYSIS_CACHE_ENABLED:
        return
    if source != "llm":
        return
    now = _now()
    created_by = str(metadata.get("created_by") or "")[:120]
    created_by_login = str(metadata.get("created_by_login") or "")[:120]
    created_by_role = "admin" if str(metadata.get("created_by_role") or "").lower() == "admin" else "user"
    protected = bool(metadata.get("protected")) or created_by_role == "admin"
    reviewed = bool(metadata.get("reviewed"))
    with _lock:
        data = _load()
        existing = data["entries"].get(cache_key, {})
        write_key = cache_key
        canonical_cache_key = existing.get("canonical_cache_key", "")
        if existing and (existing.get("protected") or existing.get("is_admin_saved")) and created_by_role != "admin":
            revision = hashlib.sha256(f"{cache_key}:{created_by}:{now}".encode("utf-8")).hexdigest()[:8]
            write_key = f"{cache_key}:{revision}"
            canonical_cache_key = cache_key
            existing = {}
        data["entries"][write_key] = {
            "cache_key": write_key,
            "canonical_cache_key": canonical_cache_key,
            "root_cause": root_cause,
            "suggested_solution": suggested_solution,
            "source": source,
            "confidence": confidence,
            "root_cause_category": root_cause_category,
            "evidence_summary": evidence_summary,
            "next_debug_action": next_debug_action,
            "likely_owner": likely_owner,
            "safety_or_escape_risk": safety_or_escape_risk,
            "needs_more_evidence": needs_more_evidence,
            "reviewed": bool(existing.get("reviewed", reviewed)) or reviewed,
            "provider": (settings.LLM_PROVIDER or "").lower(),
            "model_identity": _model_identity(),
            "prompt_version": _CACHE_PROMPT_VERSION,
            "created_at": existing.get("created_at", now),
            "created_by": existing.get("created_by", created_by),
            "created_by_login": existing.get("created_by_login", created_by_login),
            "created_by_role": existing.get("created_by_role", created_by_role),
            "is_admin_saved": bool(existing.get("is_admin_saved", protected)),
            "protected": bool(existing.get("protected", protected)),
            "updated_at": now,
            "last_used_at": now,
            "hit_count": int(existing.get("hit_count", 0)),
            "metadata": _safe_metadata(metadata),
        }
        _save(data)
    log.info("Saved analysis cache entry %s.", write_key[:8])


def purge_by_product(
    product_code: str,
    *,
    actor_is_admin: bool = False,
    actor_is_curator: bool = False,
) -> int:
    """Bulk-purge all cached analysis entries for ``product_code``.

    Requires curator or admin role. Returns the count of removed entries.
    """
    if not (actor_is_admin or actor_is_curator):
        return 0
    target = (product_code or "").strip().casefold()
    if not target:
        return 0
    with _lock:
        data = _load()
        to_remove = [
            key
            for key, entry in data["entries"].items()
            if str((entry.get("metadata") or {}).get("product_code") or "").strip().casefold() == target
        ]
        for key in to_remove:
            del data["entries"][key]
        if to_remove:
            _save(data)
    if to_remove:
        log.info("Purged %s analysis cache entries for product %s.", len(to_remove), product_code)
    return len(to_remove)


def delete_entry(
    cache_key: str,
    *,
    actor_id: str | None = None,
    actor_is_admin: bool = False,
    actor_is_curator: bool = False,
) -> bool:
    with _lock:
        data = _load()
        entry = data["entries"].get(cache_key)
        if not entry:
            return False
        allowed = (
            actor_is_admin
            or (actor_is_curator and not entry.get("is_admin_saved"))
            or (
                actor_id
                and entry.get("created_by") == actor_id
                and not entry.get("protected")
                and not entry.get("is_admin_saved")
            )
        )
        if allowed:
            del data["entries"][cache_key]
            _save(data)
    if allowed:
        log.info("Deleted analysis cache entry %s.", cache_key[:8])
    return bool(allowed)


def list_entries(*, actor_is_admin: bool = False) -> list[dict[str, Any]]:
    with _lock:
        data = _load()
        entries = [_visible_entry(entry, actor_is_admin=actor_is_admin) for entry in data["entries"].values()]
    entries.sort(key=lambda item: item.get("last_used_at") or item.get("updated_at") or "", reverse=True)
    return entries


def _visible_entry(entry: dict[str, Any], *, actor_is_admin: bool) -> dict[str, Any]:
    visible = dict(entry)
    if actor_is_admin:
        return visible
    visible.pop("created_by", None)
    visible.pop("created_by_login", None)
    metadata = dict(visible.get("metadata") or {})
    metadata.pop("unit_id", None)
    visible["metadata"] = metadata
    return visible


_COPILOT_PROVIDERS = frozenset({"copilot_http", "copilot_cli"})


def _cache_provider() -> str:
    provider = normalize_llm_provider(settings.LLM_PROVIDER)
    return _COPILOT_CACHE_PROVIDER if provider in _COPILOT_PROVIDERS else provider


def _model_identity() -> dict[str, Any]:
    provider = normalize_llm_provider(settings.LLM_PROVIDER)
    if provider == "copilot_cli":
        return {
            "mini_model": settings.COPILOT_CLI_MINI_MODEL,
            "reasoning_model": settings.COPILOT_CLI_REASONING_MODEL,
            "mini_enrich": settings.COPILOT_ENABLE_MINI_ENRICH,
        }
    if provider == "copilot_http":
        return {
            "mini_model": settings.COPILOT_MINI_MODEL,
            "reasoning_model": settings.COPILOT_REASONING_MODEL,
            "mini_enrich": settings.COPILOT_ENABLE_MINI_ENRICH,
        }
    return {"provider": provider}


def _safe_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "signature",
        "error_code",
        "error_message",
        "context_source",
        "unit_id",
        "product_code",
        "failing_step",
        "op_id",
        "knowledge_hash",
        "knowledge_match_status",
        "knowledge_section_ids",
        "knowledge_categories",
        "acronym_glossary_hash",
        "acronyms_used",
        "unknown_acronyms",
    }
    out: dict[str, Any] = {}
    for key in allowed:
        value = metadata.get(key)
        if value is not None:
            out[key] = str(value)[:240]
    return out


def _load() -> dict[str, Any]:
    path = settings.ANALYSIS_CACHE_FILE
    if not os.path.exists(path):
        return {"schema_version": _CACHE_SCHEMA_VERSION, "entries": {}}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("schema_version") != _CACHE_SCHEMA_VERSION or not isinstance(data.get("entries"), dict):
            return {"schema_version": _CACHE_SCHEMA_VERSION, "entries": {}}
        return data
    except (OSError, json.JSONDecodeError):
        log.exception("Could not read analysis cache; starting with an empty cache.")
        return {"schema_version": _CACHE_SCHEMA_VERSION, "entries": {}}


def _save(data: dict[str, Any]) -> None:
    path = settings.ANALYSIS_CACHE_FILE
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    # Write to a unique temp file so concurrent writers (another thread, or a
    # second backend instance sharing this cache dir) never collide on the same
    # scratch file.
    fd, tmp = tempfile.mkstemp(prefix="analysis_cache.", suffix=".tmp", dir=directory)
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=True, separators=(",", ":"))
        _atomic_replace(tmp, path)
        replaced = True
    except OSError:
        # Persisting the cache is best-effort; a write failure (e.g. a transient
        # Windows lock from AV/indexer or a second instance) must never abort
        # log processing. Keep the in-memory copy and move on.
        log.exception("Could not persist analysis cache to %s; keeping in-memory copy only.", path)
    finally:
        if not replaced and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _atomic_replace(src: str, dst: str, *, attempts: int = 5, delay: float = 0.1) -> None:
    """``os.replace`` with retry.

    On Windows the replace raises ``PermissionError`` (WinError 5/32) when
    another process momentarily holds the destination open — antivirus, the
    search indexer, or a concurrent backend instance. Retry briefly before
    giving up.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay * (attempt + 1))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# DiskAnalysisCache — concrete adapter for the AnalysisCache contract
# ---------------------------------------------------------------------------

class DiskAnalysisCache:
    """Wraps module-level cache functions as an ``AnalysisCache`` implementation.

    Method names match the ``AnalysisCache`` protocol (``get`` / ``put`` /
    ``make_key``). Implementations delegate to the module-level functions so
    tests that monkeypatch ``get_entry`` / ``set_entry`` continue to work.
    """

    def make_key(
        self,
        *,
        error_code: str | None,
        error_message: str | None,
        context: str,
        context_source: str,
        signature: str,
        product_code: str | None = None,
        op_id: str | None = None,
        failing_step: str | None = None,
        knowledge_hash: str | None = None,
        knowledge_sections: str | None = None,
        knowledge_categories: str | None = None,
        acronym_glossary_hash: str | None = None,
    ) -> str:
        return make_key(
            error_code=error_code,
            error_message=error_message,
            context=context,
            context_source=context_source,
            signature=signature,
            product_code=product_code,
            op_id=op_id,
            failing_step=failing_step,
            knowledge_hash=knowledge_hash,
            knowledge_sections=knowledge_sections,
            knowledge_categories=knowledge_categories,
            acronym_glossary_hash=acronym_glossary_hash,
        )

    def get(
        self,
        cache_key: str,
        *,
        requester_id: str | None = None,
        min_confidence: float | None = None,
        expected_knowledge_hash: str | None = None,
        expected_prompt_version: str | None = None,
    ) -> dict[str, Any] | None:
        """Return a cached entry or ``None`` on a miss."""
        kwargs: dict[str, Any] = {}
        if requester_id is not None:
            kwargs["requester_id"] = requester_id
        if min_confidence is not None:
            kwargs["min_confidence"] = min_confidence
        if expected_knowledge_hash is not None:
            kwargs["expected_knowledge_hash"] = expected_knowledge_hash
        if expected_prompt_version is not None:
            kwargs["expected_prompt_version"] = expected_prompt_version
        return get_entry(cache_key, **kwargs)

    def put(
        self,
        cache_key: str,
        *,
        root_cause: str,
        suggested_solution: str,
        source: str,
        metadata: dict[str, Any],
        confidence: float | None = None,
        root_cause_category: str | None = None,
        evidence_summary: str | None = None,
        next_debug_action: str | None = None,
        likely_owner: str | None = None,
        safety_or_escape_risk: str | None = None,
        needs_more_evidence: bool | None = None,
    ) -> None:
        """Store an analysis result (only persisted when source == "llm")."""
        set_entry(
            cache_key,
            root_cause=root_cause,
            suggested_solution=suggested_solution,
            source=source,
            metadata=metadata,
            confidence=confidence,
            root_cause_category=root_cause_category,
            evidence_summary=evidence_summary,
            next_debug_action=next_debug_action,
            likely_owner=likely_owner,
            safety_or_escape_risk=safety_or_escape_risk,
            needs_more_evidence=needs_more_evidence,
        )

    # --- Administrative helpers (not in the core AnalysisCache protocol) ---

    def list_entries(self, *, actor_is_admin: bool = False) -> list[dict[str, Any]]:
        """Return all cache entries, most-recently-used first."""
        return list_entries(actor_is_admin=actor_is_admin)

    def delete_entry(
        self,
        cache_key: str,
        *,
        actor_id: str | None = None,
        actor_is_admin: bool = False,
        actor_is_curator: bool = False,
    ) -> bool:
        """Delete a specific cache entry; return True if it existed and was authorized."""
        return delete_entry(
            cache_key,
            actor_id=actor_id,
            actor_is_admin=actor_is_admin,
            actor_is_curator=actor_is_curator,
        )

    def purge_by_product(
        self,
        product_code: str,
        *,
        actor_is_admin: bool = False,
        actor_is_curator: bool = False,
    ) -> int:
        """Bulk-purge all cached entries for ``product_code``."""
        return purge_by_product(
            product_code,
            actor_is_admin=actor_is_admin,
            actor_is_curator=actor_is_curator,
        )


# Module-level default instance used when no cache is explicitly injected.
_default_cache = DiskAnalysisCache()
