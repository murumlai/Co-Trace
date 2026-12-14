"""Unit and integration tests for hash-chained audit logging and append-mode rotating logs."""
from __future__ import annotations

import io
import json
import logging
import time
from logging.handlers import RotatingFileHandler

from fastapi.testclient import TestClient

from app.audit_log import GENESIS_HASH, HashChainedAuditLogger, set_audit_logger, verify_audit_chain
from app.auth import AuthenticatedUser, ROLE_ADMIN, ROLE_ENGINEER, ROLE_VIEWER, require_user
from app.config import settings
from app.logging_config import setup_backend_logging


class _CollectingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, entry: dict) -> None:
        self.events.append(entry)


class TestHashChainedAuditLogger:
    def test_hash_chain_continuity_and_restart_persistence(self, tmp_path):
        audit_file = str(tmp_path / "audit.jsonl")
        sink = _CollectingSink()
        logger1 = HashChainedAuditLogger(audit_file, sinks=[sink])

        e1 = logger1.record(
            action="auth.login",
            outcome="success",
            resource_type="session",
            resource_id="sess-1",
            actor_id="sub-alice",
            actor_login="alice",
            roles=("engineer",),
            source_ip="127.0.0.1",
        )
        e2 = logger1.record(
            action="job.upload",
            outcome="success",
            resource_type="job",
            resource_id="job-1",
            actor_id="sub-alice",
            actor_login="alice",
            roles=("engineer",),
            source_ip="127.0.0.1",
            metadata={"file_count": 3},
        )
        assert e1["prev_hash"] == GENESIS_HASH
        assert e2["prev_hash"] == e1["entry_hash"]
        assert len(sink.events) == 2

        # Simulate process restart with a brand new logger instance reading the same file.
        logger2 = HashChainedAuditLogger(audit_file)
        e3 = logger2.record(
            action="job.debug_packet.export",
            outcome="success",
            resource_type="job",
            resource_id="job-1",
            actor_id="sub-alice",
            actor_login="alice",
            roles=("engineer",),
            source_ip="127.0.0.1",
        )
        assert e3["prev_hash"] == e2["entry_hash"]

        valid, count, err = verify_audit_chain(audit_file)
        assert valid is True
        assert count == 3
        assert err is None

    def test_detects_field_tampering_and_line_deletion(self, tmp_path):
        audit_file = tmp_path / "audit_tamper.jsonl"
        logger = HashChainedAuditLogger(str(audit_file))
        for idx in range(3):
            logger.record(
                action=f"event.{idx}",
                outcome="success",
                resource_type="job",
                resource_id=f"job-{idx}",
                actor_id="sub-1",
                actor_login="alice",
            )

        lines = audit_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3

        # Tamper with entry 2's actor_login without updating hashes.
        tampered = json.loads(lines[1])
        tampered["actor_login"] = "mallory"
        tampered_file = tmp_path / "audit_modified.jsonl"
        tampered_file.write_text("\n".join([lines[0], json.dumps(tampered), lines[2]]) + "\n", encoding="utf-8")
        valid, _count, err = verify_audit_chain(str(tampered_file))
        assert valid is False
        assert err is not None and "tamper" in err.lower()

        # Delete entry 2 so line 3's prev_hash no longer links to line 1.
        deleted_file = tmp_path / "audit_deleted.jsonl"
        deleted_file.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
        valid2, _count2, err2 = verify_audit_chain(str(deleted_file))
        assert valid2 is False
        assert err2 is not None and "prev_hash mismatch" in err2.lower()

    def test_scrubs_secrets_and_raw_payloads_from_metadata(self, tmp_path):
        audit_file = str(tmp_path / "audit_scrub.jsonl")
        logger = HashChainedAuditLogger(audit_file)
        entry = logger.record(
            action="auth.login",
            outcome="success",
            resource_type="session",
            metadata={
                "password": "super-secret-password",
                "authorization": "Bearer ghp_0123456789abcdef0123456789",
                "raw_log": "very sensitive manufacturing log text",
                "note": "ok",
            },
        )
        assert entry["metadata"]["password"] == "[REDACTED]"
        assert entry["metadata"]["authorization"] == "[REDACTED]"
        assert entry["metadata"]["raw_log"] == "[REDACTED]"
        assert entry["metadata"]["note"] == "ok"


class TestAppendModeRotatingLogs:
    def test_backend_and_frontend_logs_persist_across_restarts(self, tmp_path, monkeypatch):
        backend_log = tmp_path / "backend.log"
        frontend_log = tmp_path / "frontend.log"
        monkeypatch.setattr(settings, "BACKEND_LOG_FILE", str(backend_log))
        monkeypatch.setattr(settings, "FRONTEND_LOG_FILE", str(frontend_log))

        setup_backend_logging(debug=False)
        logging.getLogger("cotrace").info("FIRST_RUN_MARKER")

        # Verify RotatingFileHandler in append mode is attached.
        root = logging.getLogger()
        cotrace_handlers = [h for h in root.handlers if getattr(h, "_cotrace_backend_file", False)]
        assert len(cotrace_handlers) == 1
        assert isinstance(cotrace_handlers[0], RotatingFileHandler)
        assert cotrace_handlers[0].mode == "a"

        # Re-run setup to simulate a process restart; prior markers must survive.
        setup_backend_logging(debug=False)
        logging.getLogger("cotrace").info("SECOND_RUN_MARKER")
        for h in root.handlers:
            h.flush()

        backend_text = backend_log.read_text(encoding="utf-8")
        assert "FIRST_RUN_MARKER" in backend_text
        assert "SECOND_RUN_MARKER" in backend_text
        frontend_lines = frontend_log.read_text(encoding="utf-8").splitlines()
        assert len(frontend_lines) >= 2


class TestApiAuditEventCoverage:
    def test_routes_emit_valid_hash_chained_audit_events(self, tmp_path, monkeypatch):
        from app.dependencies import get_analysis_cache, get_orchestrator, get_registry
        from app.job_registry import JobRegistry
        from app.main import app as fastapi_app, get_rate_limiter
        from app.models import UnitRecord

        get_rate_limiter().reset()
        audit_file = str(tmp_path / "api_audit.jsonl")
        sink = _CollectingSink()
        test_audit = HashChainedAuditLogger(audit_file, sinks=[sink])
        set_audit_logger(test_audit)

        class NoopOrch:
            def run_job(self, job_id):  # noqa: ARG002
                return None

        class StubCache:
            def delete_entry(self, key, **_kw):  # noqa: ARG002
                return True

        reg = JobRegistry()
        monkeypatch.setattr(settings, "WORK_DIR", str(tmp_path / "work"))
        fastapi_app.dependency_overrides[get_registry] = lambda: reg
        fastapi_app.dependency_overrides[get_orchestrator] = lambda: NoopOrch()
        fastapi_app.dependency_overrides[get_analysis_cache] = lambda: StubCache()
        client = TestClient(fastapi_app)

        now = int(time.time())
        eng = AuthenticatedUser(login="alice", subject_id="sub-alice", roles=(ROLE_ENGINEER,), auth_method="iis_headers", auth_time=now)
        viewer = AuthenticatedUser(login="bob", subject_id="sub-bob", roles=(ROLE_VIEWER,), auth_method="iis_headers", auth_time=now)
        admin = AuthenticatedUser(login="adm", subject_id="sub-adm", roles=(ROLE_ADMIN,), auth_method="entra_oidc", auth_time=now)

        try:
            # 1. Upload
            fastapi_app.dependency_overrides[require_user] = lambda: eng
            up = client.post(
                "/api/upload",
                files={"files": ("run.txt", io.BytesIO(b"log"), "text/plain")},
                data={"paths": ["run.txt"]},
            )
            assert up.status_code == 200
            job_id = up.json()["job_id"]
            job = reg.get(job_id)
            assert job is not None
            job.records = [UnitRecord(unit_id="u1", serial_number="SN1", result="FAIL", product_code="P1", error_code="E1", signature="0123456789abcdef")]

            # 2. View + debug-packet export + stop
            assert client.get(f"/api/jobs/{job_id}/units").status_code == 200
            assert client.get(f"/api/jobs/{job_id}/debug-packet?unit_id=u1").status_code == 200
            assert client.post(f"/api/jobs/{job_id}/stop").status_code == 200

            # 3. Denied RBAC event
            fastapi_app.dependency_overrides[require_user] = lambda: viewer
            assert client.delete("/api/cache/analysis/k1").status_code == 403

            # 4. Cache delete + logout
            fastapi_app.dependency_overrides[require_user] = lambda: admin
            assert client.delete("/api/cache/analysis/k1").status_code == 200
            assert client.post("/api/logout").status_code == 200
        finally:
            for dep in (require_user, get_registry, get_orchestrator, get_analysis_cache):
                fastapi_app.dependency_overrides.pop(dep, None)

        actions = {ev["action"] for ev in sink.events}
        assert {
            "job.upload",
            "job.view",
            "job.debug_packet.export",
            "job.stop",
            "auth.denied",
            "cache.entry_delete",
            "auth.logout",
        }.issubset(actions)

        valid, count, err = verify_audit_chain(audit_file)
        assert valid is True
        assert count == len(sink.events)
        assert err is None
