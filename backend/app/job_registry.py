"""Job registry with disk-backed persistence and 30-day TTL.

Phase 3 (SOLID refactor): file I/O is isolated in ``DiskJobStateStore``.
``Job`` is now a pure state/domain object; ``JobRegistry`` delegates all
disk operations to an injected store so tests can substitute an in-memory
store without touching the filesystem.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .config import settings
from .models import AnalysisResult, BatchMetadata, JobProgress, JobState, JobStatus, LlmUsageMetrics, UnitRecord
from .upload_storage import cleanup_job_workdir

log = logging.getLogger(__name__)


@dataclass
class Job:
    job_id: str
    owner_id: str = ""
    owner_login: str = ""
    owner_role: str = "user"
    force_refresh: bool = False
    status: JobState = "pending"
    message: str = ""
    stage: str = "pending"
    processed: int = 0
    total: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    completed_at: float | None = None
    records: list[UnitRecord] = field(default_factory=list)
    workdir: str = ""
    warnings: list[str] = field(default_factory=list)
    cancel_requested: bool = False
    llm_metrics: LlmUsageMetrics = field(default_factory=LlmUsageMetrics)
    batch: BatchMetadata = field(default_factory=BatchMetadata)
    # signature -> complete analysis result reused within the current job
    signature_cache: dict[str, AnalysisResult] = field(default_factory=dict)
    # Injected by the registry so save() does not hard-code disk paths.
    # init=False keeps it out of __init__; compare=False / repr=False keep it
    # invisible to equality checks and string representations.
    _state_store: Any = field(default=None, init=False, repr=False, compare=False)

    def to_status(self) -> JobStatus:
        return JobStatus(
            job_id=self.job_id,
            status=self.status,
            progress=JobProgress(processed=self.processed, total=self.total, stage=self.stage),
            message=self.message,
            elapsed_s=round(self.elapsed_s(), 2),
            unit_count=len(self.records),
            warnings=self.warnings,
            llm_metrics=self.llm_metrics,
            batch=self.batch,
        )

    def elapsed_s(self) -> float:
        start = self.started_at or self.created_at
        if self.completed_at is not None:
            end = self.completed_at
        elif self.status in {"done", "error", "cancelled"}:
            end = start
        else:
            end = time.time()
        return max(0.0, end - start)

    def save(self) -> None:
        """Persist current job state via the injected store.

        Falls back to inline file I/O when no store is set (backward
        compatibility for Job objects created outside the registry).
        """
        if self._state_store is not None:
            self._state_store.save(self)
            return
        # Inline fallback — keeps ad-hoc Job() construction working.
        if not self.workdir:
            return
        _inline_save(self)


def _inline_save(job: Job) -> None:
    """File-I/O implementation shared by the inline fallback and DiskJobStateStore."""
    state = {
        "job_id": job.job_id,
        "owner_id": job.owner_id,
        "owner_login": job.owner_login,
        "owner_role": job.owner_role,
        "force_refresh": job.force_refresh,
        "status": job.status,
        "message": job.message,
        "stage": job.stage,
        "processed": job.processed,
        "total": job.total,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "workdir": job.workdir,
        "warnings": job.warnings,
        "cancel_requested": job.cancel_requested,
        "llm_metrics": job.llm_metrics.model_dump(),
        "batch": job.batch.model_dump(),
        "records": [r.model_dump() for r in job.records],
        "signature_cache": {
            signature: _coerce_cached_result(result).model_dump()
            for signature, result in job.signature_cache.items()
        },
    }
    path = os.path.join(job.workdir, "job_state.json")
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, path)
    except OSError:
        log.exception("Failed to persist job state for %s", job.job_id)


# ---------------------------------------------------------------------------
# DiskJobStateStore — concrete adapter for the JobStateStore contract
# ---------------------------------------------------------------------------

class DiskJobStateStore:
    """Wraps all disk I/O for job state: save, load, and delete.

    Extracted from ``Job.save()`` and ``JobRegistry.load_from_disk()``
    so that filesystem operations can be replaced in tests or swapped for
    an alternative store (Phase 7 composition root).
    """

    def save(self, job: Job) -> None:
        """Atomically write job state to ``<workdir>/job_state.json``."""
        if not job.workdir:
            return
        _inline_save(job)

    def load_all(self, work_dir: str):
        """Scan *work_dir* and yield restored ``Job`` objects.

        Expired entries (older than ``JOB_TTL_S``) are deleted from disk and
        not yielded. Jobs that were ``"running"`` when the server died are
        promoted to ``"error"`` and re-persisted before being yielded.
        """
        if not os.path.isdir(work_dir):
            return
        now = time.time()
        for entry in os.scandir(work_dir):
            if not entry.is_dir():
                continue
            state_path = os.path.join(entry.path, "job_state.json")
            if not os.path.exists(state_path):
                continue
            try:
                with open(state_path, encoding="utf-8") as fh:
                    state = json.load(fh)
                created_at = float(state.get("created_at", now))
                if now - created_at > settings.JOB_TTL_S:
                    shutil.rmtree(entry.path, ignore_errors=True)
                    log.info("Deleted expired job dir: %s", entry.path)
                    continue
                job = Job(
                    job_id=state["job_id"],
                    owner_id=state.get("owner_id", ""),
                    owner_login=state.get("owner_login", ""),
                    owner_role=state.get("owner_role", "user"),
                    force_refresh=state.get("force_refresh", False),
                    status=state.get("status", "error"),
                    message=state.get("message", ""),
                    stage=state.get("stage", "pending"),
                    processed=state.get("processed", 0),
                    total=state.get("total", 0),
                    created_at=created_at,
                    started_at=state.get("started_at"),
                    completed_at=state.get("completed_at"),
                    workdir=state.get("workdir", entry.path),
                    warnings=state.get("warnings", []),
                    cancel_requested=state.get("cancel_requested", False),
                    llm_metrics=LlmUsageMetrics(**state.get("llm_metrics", {})),
                    batch=BatchMetadata(**state.get("batch", {})),
                    records=[UnitRecord(**r) for r in state.get("records", [])],
                    signature_cache={
                        signature: _coerce_cached_result(result)
                        for signature, result in state.get("signature_cache", {}).items()
                    },
                )
                if job.status == "running":
                    job.status = "error"
                    job.completed_at = now
                    job.message = "Server restarted during processing — please re-upload"
                    self.save(job)
                yield job
            except Exception:  # noqa: BLE001
                log.exception("Failed to restore job from %s", state_path)

    def delete(self, job: Job) -> None:
        """Remove the entire job workdir (used for TTL eviction)."""
        if job.workdir and os.path.isdir(job.workdir):
            shutil.rmtree(job.workdir, ignore_errors=True)
            log.info("Evicted and deleted job dir: %s", job.workdir)


def _coerce_cached_result(value: Any) -> AnalysisResult:
    if isinstance(value, AnalysisResult):
        return value
    if isinstance(value, dict):
        return AnalysisResult(**value)
    root_cause, suggested_solution, source = value
    return AnalysisResult(
        root_cause=root_cause,
        suggested_solution=suggested_solution,
        source=source,
    )


def job_product_codes(job: Job) -> set[str]:
    """Return normalized uppercase product codes present in a job's batch or records."""
    codes = {str(p).strip().upper() for p in (job.batch.product_codes or []) if str(p).strip()}
    for rec in job.records:
        if rec.product_code:
            codes.add(str(rec.product_code).strip().upper())
    return codes


class JobRegistry:
    def __init__(self, store: DiskJobStateStore | None = None) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._store: DiskJobStateStore = store if store is not None else DiskJobStateStore()

    def create(
        self,
        job_id: str,
        workdir: str,
        owner_id: str = "",
        owner_login: str = "",
        owner_role: str = "user",
        force_refresh: bool = False,
        batch: BatchMetadata | None = None,
    ) -> Job:
        with self._lock:
            job = Job(
                job_id=job_id,
                owner_id=owner_id,
                owner_login=owner_login,
                owner_role=owner_role,
                force_refresh=force_refresh,
                batch=batch or BatchMetadata(),
                workdir=workdir,
            )
            job._state_store = self._store
            self._jobs[job_id] = job
            job.save()
            return job

    def request_cancel(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.status in {"done", "error", "cancelled"}:
                return job
            job.cancel_requested = True
            job.message = "Stopping batch after the current step"
            job.save()
            return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            self._evict_expired()
            return self._jobs.get(job_id)

    def all(self) -> list[Job]:
        with self._lock:
            self._evict_expired()
            return list(self._jobs.values())

    def list_owned(
        self,
        owner_id: str,
        *,
        limit: int,
        before: tuple[float, str] | None = None,
    ) -> tuple[list[Job], bool]:
        """Return a deterministic newest-first page without exposing other owners."""
        with self._lock:
            self._evict_expired()
            jobs = sorted(
                (job for job in self._jobs.values() if job.owner_id == owner_id),
                key=lambda job: (job.created_at, job.job_id),
                reverse=True,
            )
            if before is not None:
                jobs = [job for job in jobs if (job.created_at, job.job_id) < before]
            page = jobs[:limit]
            return page, len(jobs) > limit

    def list_accessible(
        self,
        owner_id: str,
        *,
        allowed_products: tuple[str, ...] | set[str] = (),
        limit: int,
        before: tuple[float, str] | None = None,
    ) -> tuple[list[Job], bool]:
        """Return own jobs plus (for scoped Stakeholders) cross-user jobs matching authorized products."""
        product_scope = {str(p).strip().upper() for p in allowed_products if str(p).strip()}
        if not product_scope:
            return self.list_owned(owner_id, limit=limit, before=before)
        with self._lock:
            self._evict_expired()
            jobs = sorted(
                (
                    job for job in self._jobs.values()
                    if job.owner_id == owner_id or bool(job_product_codes(job).intersection(product_scope))
                ),
                key=lambda job: (job.created_at, job.job_id),
                reverse=True,
            )
            if before is not None:
                jobs = [job for job in jobs if (job.created_at, job.job_id) < before]
            page = jobs[:limit]
            return page, len(jobs) > limit

    def load_from_disk(self) -> None:
        """Scan WORK_DIR for persisted job_state.json files and restore them."""
        for job in self._store.load_all(settings.WORK_DIR):
            # Attach the store so subsequent job.save() calls go through it.
            job._state_store = self._store
            # Cleanup payload/artifact files left over from done/error jobs.
            if job.status in {"done", "error"}:
                removed = cleanup_job_workdir(job.workdir)
                if removed:
                    log.info("Cleaned restored job %s (%s items removed)", job.job_id, len(removed))
            with self._lock:
                self._jobs[job.job_id] = job
            log.info("Restored job %s (status=%s)", job.job_id, job.status)

    def _evict_expired(self) -> None:
        now = time.time()
        expired = [k for k, j in self._jobs.items() if now - j.created_at > settings.JOB_TTL_S]
        for k in expired:
            job = self._jobs.pop(k, None)
            if job:
                self._store.delete(job)
                log.info("Evicted and deleted job dir: %s", job.workdir)


registry = JobRegistry()
