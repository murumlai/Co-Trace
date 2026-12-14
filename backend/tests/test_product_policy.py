"""Tests for per-product sensitivity classification and zero-egress enforcement."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.analyzer import analyze_job, reanalyze_unit
from app.audit_log import HashChainedAuditLogger, get_audit_logger, set_audit_logger
from app.auth import ROLE_CURATOR, ROLE_ENGINEER, get_identity_provider
from app.auth_providers import EntraOidcIdentityProvider
from app.config import settings
from app.job_registry import Job
from app.knowledge import parsing as parsing_mod
from app.knowledge.models import (
    ExtractedSection,
    KnowledgeSection,
    PlaybookCreateRequest,
    PlaybookUpdateRequest,
    SourceDocument,
)
from app.knowledge.playbook_store import AdminPlaybookStore
from app.knowledge.service import KnowledgeIngestionService
from app.knowledge.storage import KnowledgeStore
from app.knowledge.summarizer import ProductKnowledgeError
from app.models import UnitRecord
from app.product_policy import DiskProductPolicyStore
from app.record_views import signature_for
from tests.auth_helpers import sso_auth_headers


class _CapturingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, entry: dict) -> None:
        self.events.append(entry)


@pytest.fixture()
def audit_capture(tmp_path):
    sink = _CapturingSink()
    prev = get_audit_logger()
    set_audit_logger(HashChainedAuditLogger(path=str(tmp_path / "audit.jsonl"), sinks=[sink]))
    try:
        yield sink
    finally:
        set_audit_logger(prev)


def _rec(product_code: str | None = "M79060-001", unit_id: str = "u1") -> UnitRecord:
    return UnitRecord(
        unit_id=unit_id,
        serial_number=unit_id,
        product_code=product_code,
        result="FAIL",
        error_code="E_PWR",
        error_message="12V rail droop",
        run_folder=unit_id,
    )


class TestProductPolicyStore:
    def test_crud_family_inheritance_and_strict_mode(self, tmp_path):
        store = DiskProductPolicyStore(str(tmp_path / "policy.json"))
        store.set_classification("M79060", "restricted", actor="curator_alice", notes="Restricted family")
        store.set_classification("N32828-201", "standard", actor="curator_alice")
        store.set_classification("EMB-900", "embargoed", actor="curator_alice")

        # Revision inherits family classification.
        dec_rev = store.check_ai_egress("M79060-001", strict=False)
        assert dec_rev.allowed is False
        assert dec_rev.classification == "restricted"

        dec_emb = store.check_ai_egress("EMB-900", strict=False)
        assert dec_emb.allowed is False
        assert dec_emb.classification == "embargoed"

        dec_std = store.check_ai_egress("N32828-201", strict=True)
        assert dec_std.allowed is True
        assert dec_std.classification == "standard"

        # Unclassified product fails closed when strict=True, allowed when strict=False.
        assert store.check_ai_egress("UNKNOWN-1", strict=True).allowed is False
        assert store.check_ai_egress(None, strict=True).allowed is False
        assert store.check_ai_egress("UNKNOWN-1", strict=False).allowed is True

        assert store.delete_entry("EMB-900") is True
        assert store.delete_entry("EMB-900") is False

    def test_corrupt_policy_file_fails_closed(self, tmp_path):
        bad_path = tmp_path / "corrupt_policy.json"
        bad_path.write_text("{not valid json", encoding="utf-8")
        store = DiskProductPolicyStore(str(bad_path))
        dec = store.check_ai_egress("N32828-201", strict=False)
        assert dec.allowed is False
        assert dec.reason == "product_policy_unreadable"


class TestAnalyzerPolicyEnforcement:
    def test_restricted_and_embargoed_products_make_zero_llm_calls(self, tmp_path, audit_capture):
        policy = DiskProductPolicyStore(str(tmp_path / "policy.json"))
        policy.set_classification("RES-100", "restricted", actor="admin")
        policy.set_classification("EMB-200", "embargoed", actor="admin")
        policy.set_classification("STD-300", "standard", actor="admin")

        called_products: list[str] = []

        def fake_analyze(ec, em, snippet):  # noqa: ANN001, ARG001
            called_products.append(ec or "")
            return "live root", "live fix", "llm"

        r_res = _rec("RES-100", "u-res")
        r_emb = _rec("EMB-200", "u-emb")
        r_std = _rec("STD-300", "u-std")
        r_std.error_code = "STD_ERR"
        job = Job(job_id="j1", owner_id="u1", owner_login="alice", records=[r_res, r_emb, r_std])

        analyze_job(job, analyze_failure=fake_analyze, product_policy=policy)

        assert called_products == ["STD_ERR"]
        assert r_res.analysis_source == "stub"
        assert "restricted" in (r_res.suggested_solution or "")
        assert r_emb.analysis_source == "stub"
        assert "embargoed" in (r_emb.suggested_solution or "")
        assert r_std.analysis_source == "llm"

        blocked_ids = {e["resource_id"] for e in audit_capture.events if e["action"] == "ai.egress_blocked"}
        assert {"RES-100", "EMB-200"} <= blocked_ids

        # Reanalyze also refuses outbound LLM call for restricted product.
        reanalyze_unit(job, "u-res", analyze_failure=fake_analyze, product_policy=policy)
        assert called_products == ["STD_ERR"]
        assert r_res.analysis_source == "stub"

    def test_strict_mode_blocks_unclassified_products_with_zero_llm_calls(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "STRICT_PRODUCT_CLASSIFICATION", True)
        policy = DiskProductPolicyStore(str(tmp_path / "policy.json"))
        policy.set_classification("STD-300", "standard", actor="admin")

        calls = 0

        def should_not_call_for_unclassified(*args):  # noqa: ANN002, ARG001
            nonlocal calls
            calls += 1
            return "root", "fix", "llm"

        rec = _rec("UNCLASSIFIED-999", "u-unc")
        job = Job(job_id="j-strict", records=[rec])
        analyze_job(job, analyze_failure=should_not_call_for_unclassified, product_policy=policy)

        assert calls == 0
        assert rec.analysis_source == "stub"
        assert "unclassified" in (rec.suggested_solution or "")

    def test_reviewed_local_playbook_still_works_for_restricted_product(self, tmp_path):
        policy = DiskProductPolicyStore(str(tmp_path / "policy.json"))
        policy.set_classification("RES-100", "restricted", actor="admin")
        playbooks = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
        rec = _rec("RES-100", "u-pb")
        pb = playbooks.create(
            "pb-local",
            PlaybookCreateRequest(
                product_code="RES-100",
                log_signature=signature_for(rec),
                root_cause="Local deterministic root",
                corrective_action="Local deterministic fix",
                review_status="draft",
            ),
            owner="alice",
        )
        playbooks.update(pb.playbook_id, PlaybookUpdateRequest(review_status="reviewed"), actor="bob")

        def boom(*args):  # noqa: ANN002, ARG001
            raise AssertionError("No LLM call allowed for restricted product")

        analyze_job(
            Job(job_id="j-pb", records=[rec]),
            analyze_failure=boom,
            playbook_store=playbooks,
            product_policy=policy,
        )
        assert rec.analysis_source == "playbook"
        assert rec.playbook_id == "pb-local"


class TestKnowledgeIngestionPolicyEnforcement:
    def test_blocks_llm_summarization_for_restricted_or_strict_unclassified_docs(
        self, tmp_path, monkeypatch, audit_capture
    ):
        policy = DiskProductPolicyStore(str(tmp_path / "policy.json"))
        policy.set_classification("RES-100", "restricted", actor="admin")
        policy.set_classification("STD-300", "standard", actor="admin")

        summarized_docs: list[str] = []

        class TrackingSummarizer:
            def summarize(self, section: ExtractedSection, filename: str) -> KnowledgeSection:
                summarized_docs.append(filename)
                return KnowledgeSection(
                    section_id=section.section_id,
                    doc_id=section.doc_id,
                    product_code=section.product_code,
                    category=section.category,
                    summary="ok",
                    source_filename=filename,
                )

        monkeypatch.setattr(
            parsing_mod,
            "parse_document",
            lambda doc: (
                "h",
                [ExtractedSection(section_id=f"{doc.doc_id}-s0", doc_id=doc.doc_id, product_code=doc.product_code, text="x")],
            ),
        )
        store = KnowledgeStore(
            str(tmp_path / "m.json"), str(tmp_path / "i.json"), str(tmp_path / "s.jsonl")
        )
        service = KnowledgeIngestionService(store=store, summarizer=TrackingSummarizer(), product_policy=policy)

        restricted_doc = SourceDocument(doc_id="d1", path=str(tmp_path / "r.pdf"), filename="RES-100_HLD.pdf", product_code="RES-100")
        with pytest.raises(ProductKnowledgeError, match="restricted"):
            service.build([restricted_doc])
        assert summarized_docs == []
        assert any(e["action"] == "ai.egress_blocked" and e["resource_id"] == "RES-100_HLD.pdf" for e in audit_capture.events)

        # Strict mode blocks unclassified document too.
        monkeypatch.setattr(settings, "STRICT_PRODUCT_CLASSIFICATION", True)
        unclassified_doc = SourceDocument(doc_id="d2", path=str(tmp_path / "u.pdf"), filename="UNK-500_HLD.pdf", product_code="UNK-500")
        with pytest.raises(ProductKnowledgeError, match="unclassified"):
            service.build([unclassified_doc])
        assert summarized_docs == []

        # Standard product is allowed even in strict mode.
        std_doc = SourceDocument(doc_id="d3", path=str(tmp_path / "s.pdf"), filename="STD-300_HLD.pdf", product_code="STD-300")
        service.build([std_doc])
        assert summarized_docs == ["STD-300_HLD.pdf"]


class TestProductPolicyApiRoutes:
    def test_policy_routes_enforce_curator_admin_rbac(self, tmp_path):
        from app.dependencies import get_product_policy_store
        from app.main import app as fastapi_app

        policy = DiskProductPolicyStore(str(tmp_path / "policy.json"))
        fastapi_app.dependency_overrides[get_product_policy_store] = lambda: policy
        fastapi_app.dependency_overrides[get_identity_provider] = lambda: EntraOidcIdentityProvider()
        client = TestClient(fastapi_app, raise_server_exceptions=True)
        try:
            eng = sso_auth_headers("eng1", roles=(ROLE_ENGINEER,))
            cur = sso_auth_headers("cur1", roles=(ROLE_CURATOR,))

            assert client.get("/api/policy/products", headers=eng).status_code == 200
            assert client.post(
                "/api/policy/products",
                headers=eng,
                json={"product_code": "RES-100", "classification": "restricted"},
            ).status_code == 403

            created = client.post(
                "/api/policy/products",
                headers=cur,
                json={"product_code": "res-100", "classification": "restricted", "notes": "Export controlled"},
            )
            assert created.status_code == 200
            assert created.json()["product_code"] == "RES-100"
            assert created.json()["updated_by"] == "cur1"

            listed = client.get("/api/policy/products", headers=eng)
            assert [e["product_code"] for e in listed.json()["entries"]] == ["RES-100"]

            deleted = client.delete("/api/policy/products/RES-100", headers=cur)
            assert deleted.status_code == 200
            assert client.delete("/api/policy/products/RES-100", headers=cur).status_code == 404
        finally:
            fastapi_app.dependency_overrides.clear()
