"""API tests for the knowledge management routes (auth + validation + fakes)."""
from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

from app.knowledge.models import KnowledgeManifest, ProductManifestEntry
from app.knowledge.summarizer import ProductKnowledgeError
from tests.auth_helpers import admin_auth_headers, auth_headers


def _manifest() -> KnowledgeManifest:
    return KnowledgeManifest(
        generated_at="2026-07-31T00:00:00+00:00",
        global_hash="g",
        products=[ProductManifestEntry(product_code="M79060-001", section_count=2)],
        category_counts={"debug_learning": 2},
    )


class FakeStore:
    def load_manifest(self):
        return _manifest()

    def iter_sections(self):
        return []

    def delete_pack(self):
        self.deleted = True


class FakeRetriever:
    def invalidate(self):
        self.invalidated = True


class FakeIngestion:
    def __init__(self):
        self.raise_error = False
        self.rebuilt = 0
        self.pruned = []

    def rebuild(self, progress=None):  # noqa: ARG002
        if self.raise_error:
            raise ProductKnowledgeError("no llm")
        self.rebuilt += 1
        return _manifest()

    def remove_document(self, doc_id):
        self.pruned.append(doc_id)
        removed = any(d.doc_id == doc_id for d in _manifest().documents)
        return _manifest(), removed


@pytest.fixture()
def env(tmp_path):
    import app.config as cfg

    cfg.settings.ANALYSIS_CACHE_FILE = str(tmp_path / "cache.json")
    cfg.settings.PRODUCT_KNOWLEDGE_DOCS_DIR = str(tmp_path / "product_docs")
    cfg.settings.PRODUCT_KNOWLEDGE_SOURCE_DIRS = [str(tmp_path / "empty_src")]

    from app.dependencies import (
        get_knowledge_ingestion,
        get_knowledge_retriever,
        get_knowledge_store,
    )
    from app.main import app as fastapi_app

    ingestion = FakeIngestion()
    app_state = {"ingestion": ingestion}
    fastapi_app.dependency_overrides[get_knowledge_store] = lambda: FakeStore()
    fastapi_app.dependency_overrides[get_knowledge_retriever] = lambda: FakeRetriever()
    fastapi_app.dependency_overrides[get_knowledge_ingestion] = lambda: ingestion

    client = TestClient(fastapi_app, raise_server_exceptions=True)
    yield client, app_state
    fastapi_app.dependency_overrides.clear()


def _auth(client) -> dict:  # noqa: ARG001
    return auth_headers()


def _admin_auth(client) -> dict:  # noqa: ARG001
    return admin_auth_headers()


class TestKnowledgeRoutesAuth:
    def test_shared_status_without_session_200(self, env):
        client, _ = env
        assert client.get("/api/knowledge").status_code == 200

    def test_rebuild_without_admin_403(self, env):
        client, _ = env
        assert client.post("/api/knowledge/rebuild").status_code == 403


class TestKnowledgeRoutes:
    def test_status_ok(self, env):
        client, _ = env
        resp = client.get("/api/knowledge", headers=_auth(client))
        assert resp.status_code == 200
        body = resp.json()
        assert "enabled" in body
        assert body["manifest"]["products"][0]["product_code"] == "M79060-001"

    def test_scan_ok(self, env):
        client, _ = env
        resp = client.get("/api/knowledge/scan", headers=_auth(client))
        assert resp.status_code == 200
        assert resp.json()["documents"] == []

    def test_sections_ok(self, env):
        client, _ = env
        resp = client.get("/api/knowledge/sections", headers=_auth(client))
        assert resp.status_code == 200
        assert resp.json()["sections"] == []

    def test_rebuild_ok(self, env):
        client, state = env
        resp = client.post("/api/knowledge/rebuild", headers=_admin_auth(client))
        assert resp.status_code == 200
        assert resp.json()["manifest"]["global_hash"] == "g"
        assert state["ingestion"].rebuilt == 1

    def test_rebuild_without_llm_returns_503(self, env):
        client, state = env
        state["ingestion"].raise_error = True
        resp = client.post("/api/knowledge/rebuild", headers=_admin_auth(client))
        assert resp.status_code == 503

    def test_non_admin_rebuild_forbidden(self, env):
        client, state = env
        resp = client.post("/api/knowledge/rebuild", headers=_auth(client))
        assert resp.status_code == 403
        assert state["ingestion"].rebuilt == 0

    def test_upload_rejects_unsupported_type(self, env):
        client, _ = env
        resp = client.post(
            "/api/knowledge/upload",
            headers=_admin_auth(client),
            files={"file": ("notes.txt", io.BytesIO(b"data"), "text/plain")},
        )
        assert resp.status_code == 400

    def test_upload_pdf_saves_and_rebuilds(self, env, tmp_path):
        client, state = env
        resp = client.post(
            "/api/knowledge/upload",
            headers=_admin_auth(client),
            files={"file": ("M79060-001_Debug.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")},
        )
        assert resp.status_code == 200
        assert resp.json()["filename"] == "M79060-001_Debug.pdf"
        assert state["ingestion"].rebuilt == 1
        saved = tmp_path / "product_docs" / "M79060-001_Debug.pdf"
        assert saved.exists()

    def test_upload_xlsx_accepted(self, env, tmp_path):
        client, state = env
        resp = client.post(
            "/api/knowledge/upload",
            headers=_admin_auth(client),
            files={"file": ("N32828_RFC.xlsx", io.BytesIO(b"PK fake xlsx"), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert resp.status_code == 200
        assert resp.json()["filename"] == "N32828_RFC.xlsx"
        saved = tmp_path / "product_docs" / "N32828_RFC.xlsx"
        assert saved.exists()

    def test_upload_rejects_txt(self, env):
        client, _ = env
        resp = client.post(
            "/api/knowledge/upload",
            headers=_admin_auth(client),
            files={"file": ("notes.txt", io.BytesIO(b"data"), "text/plain")},
        )
        assert resp.status_code == 400
        assert "XLSX" in resp.json()["detail"]
        client, _ = env
        resp = client.delete("/api/knowledge", headers=_admin_auth(client))
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_non_admin_delete_pack_forbidden(self, env):
        client, _ = env
        resp = client.delete("/api/knowledge", headers=_auth(client))
        assert resp.status_code == 403


class TestKnowledgeDeleteDocument:
    def _seed_doc(self, tmp_path) -> tuple[str, str]:
        from app.knowledge import parsing

        docs_dir = tmp_path / "product_docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        path = docs_dir / "M79060-001_Debug.pdf"
        path.write_bytes(b"%PDF-1.4 fake")
        return str(path), parsing.make_doc_id("M79060-001", path.name)

    def test_admin_deletes_indexed_document(self, env, tmp_path):
        client, state = env
        path, doc_id = self._seed_doc(tmp_path)
        resp = client.delete(f"/api/knowledge/documents/{doc_id}", headers=_admin_auth(client))
        assert resp.status_code == 200
        assert resp.json()["deleted"] == "M79060-001_Debug.pdf"
        assert __import__("os").path.exists(path)
        assert doc_id in state["ingestion"].pruned

    def test_admin_preserves_document_in_source_dir(self, env, tmp_path):
        client, _ = env
        from app.knowledge import parsing

        src_dir = tmp_path / "empty_src"
        src_dir.mkdir(parents=True, exist_ok=True)
        path = src_dir / "M13983-700_Card.pdf"
        path.write_bytes(b"%PDF-1.4 fake")
        doc_id = parsing.make_doc_id("M13983-700", path.name)
        resp = client.delete(f"/api/knowledge/documents/{doc_id}", headers=_admin_auth(client))
        assert resp.status_code == 200
        assert path.exists()

    def test_non_admin_delete_document_forbidden(self, env, tmp_path):
        client, _ = env
        path, doc_id = self._seed_doc(tmp_path)
        resp = client.delete(f"/api/knowledge/documents/{doc_id}", headers=_auth(client))
        assert resp.status_code == 403
        assert __import__("os").path.exists(path)

    def test_delete_unknown_document_returns_404(self, env):
        client, _ = env
        resp = client.delete("/api/knowledge/documents/deadbeef", headers=_admin_auth(client))
        assert resp.status_code == 404


class TestKnowledgeCuratorStagingWorkflow:
    def test_two_step_stage_preview_and_curator_approve(self, env, tmp_path, monkeypatch):
        from app.dependencies import get_knowledge_staging
        from app.knowledge import parsing
        from app.knowledge.models import ExtractedSection
        from app.knowledge.service import KnowledgeStagingStore
        from app.main import app as fastapi_app

        client, state = env
        staging = KnowledgeStagingStore(staging_root=str(tmp_path / "stage"))
        fastapi_app.dependency_overrides[get_knowledge_staging] = lambda: staging

        def fake_parse(doc):
            return "hash-1", [
                ExtractedSection(
                    section_id=f"{doc.doc_id}-s000",
                    doc_id=doc.doc_id,
                    product_code=doc.product_code,
                    category=doc.category,
                    heading="Power Notes",
                    text="Contact owner@intel.com at FAB-42 for lot=L778899 on 10.1.2.3.",
                )
            ]

        monkeypatch.setattr(parsing, "parse_document", fake_parse)

        # Non-curator cannot stage.
        denied = client.post(
            "/api/knowledge/stage",
            headers=_auth(client),
            files={"file": ("M79060-001_Debug.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")},
        )
        assert denied.status_code == 403

        # Step 1: Stage & inspect scrubbed preview — NO LLM summarization runs yet.
        staged = client.post(
            "/api/knowledge/stage",
            headers=_admin_auth(client),
            files={"file": ("M79060-001_Debug.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")},
        )
        assert staged.status_code == 200
        body = staged.json()
        stage_id = body["stage_id"]
        assert body["status"] == "pending_review"
        assert body["egress_safe"] is True
        assert body["total_redaction_hits"] >= 4
        preview = body["sections"][0]["scrubbed_preview"]
        assert "owner@intel.com" not in preview
        assert "FAB-42" not in preview
        assert "L778899" not in preview
        assert "10.1.2.3" not in preview
        assert state["ingestion"].rebuilt == 0
        assert not (tmp_path / "product_docs" / "M79060-001_Debug.pdf").exists()

        # Preview is retrievable by stage_id.
        fetched = client.get(f"/api/knowledge/stage/{stage_id}", headers=_admin_auth(client))
        assert fetched.status_code == 200
        assert fetched.json()["stage_id"] == stage_id

        # Non-curator cannot approve.
        assert client.post(f"/api/knowledge/stage/{stage_id}/approve", headers=_auth(client)).status_code == 403
        assert state["ingestion"].rebuilt == 0

        # Step 2: Curator approves -> file promoted & ingestion/summarization triggered.
        approved = client.post(f"/api/knowledge/stage/{stage_id}/approve", headers=_admin_auth(client))
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"
        assert approved.json()["approved_by"] == "admin"
        assert (tmp_path / "product_docs" / "M79060-001_Debug.pdf").exists()
        assert state["ingestion"].rebuilt == 1

        # Re-approving the same stage_id returns 409.
        again = client.post(f"/api/knowledge/stage/{stage_id}/approve", headers=_admin_auth(client))
        assert again.status_code == 409

    def test_staged_document_failing_dlp_cannot_be_approved(self, env, tmp_path, monkeypatch):
        from app.dependencies import get_knowledge_staging
        from app.knowledge import parsing
        from app.knowledge.models import ExtractedSection
        from app.knowledge.service import KnowledgeStagingStore
        from app.main import app as fastapi_app
        from app.redaction import EgressCheckResult

        client, state = env
        staging = KnowledgeStagingStore(staging_root=str(tmp_path / "stage"))
        fastapi_app.dependency_overrides[get_knowledge_staging] = lambda: staging

        monkeypatch.setattr(
            parsing,
            "parse_document",
            lambda doc: (
                "hash-2",
                [ExtractedSection(section_id="s0", doc_id=doc.doc_id, text="Residual sensitive text")],
            ),
        )
        monkeypatch.setattr(
            "app.knowledge.service.check_egress_safe",
            lambda _text: EgressCheckResult(allowed=False, reasons=("unredacted_custom",)),
        )

        staged = client.post(
            "/api/knowledge/stage",
            headers=_admin_auth(client),
            files={"file": ("M79060-001_Debug.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")},
        )
        assert staged.status_code == 200
        assert staged.json()["egress_safe"] is False

        stage_id = staged.json()["stage_id"]
        blocked = client.post(f"/api/knowledge/stage/{stage_id}/approve", headers=_admin_auth(client))
        assert blocked.status_code == 400
        assert state["ingestion"].rebuilt == 0


