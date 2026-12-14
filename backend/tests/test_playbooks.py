from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.analyzer import analyze_job, reanalyze_unit
from app.job_registry import Job
from app.knowledge.models import (
    MakerCheckerViolationError,
    PlaybookCreateRequest,
    PlaybookUpdateRequest,
    RevisionNotFoundError,
)
from app.knowledge.playbook_store import AdminPlaybookStore
from app.knowledge.retriever import LexicalKnowledgeRetriever
from app.knowledge.service import KnowledgeIngestionService
from app.knowledge.storage import KnowledgeStore
from app.models import UnitRecord
from app.auth import ROLE_ADMIN, ROLE_CURATOR, ROLE_ENGINEER, get_identity_provider
from app.auth_providers import EntraOidcIdentityProvider
from app.record_views import signature_for
from tests.auth_helpers import sso_auth_headers


class CountingCache:
    def __init__(self) -> None:
        self.get_calls = 0
        self.put_calls = 0

    def make_key(self, **kwargs: Any) -> str:  # noqa: ARG002
        return "cache-key"

    def get(self, cache_key: str) -> dict[str, Any] | None:  # noqa: ARG002
        self.get_calls += 1
        return {"root_cause": "stale cache", "suggested_solution": "stale action"}

    def put(self, cache_key: str, **kwargs: Any) -> None:  # noqa: ARG002
        self.put_calls += 1


def _record(unit_id: str = "u1") -> UnitRecord:
    return UnitRecord(
        unit_id=unit_id,
        serial_number=unit_id,
        product_code="P1",
        result="FAIL",
        error_code="E1",
        error_message="Voltage fault 17",
        run_folder=unit_id,
    )


def _create_playbook(
    store: AdminPlaybookStore,
    record: UnitRecord,
    *,
    status: str = "reviewed",
    author: str = "author",
    reviewer: str = "reviewer",
):
    entry = store.create(
        "playbook-1",
        PlaybookCreateRequest(
            product_code="P1",
            log_signature=signature_for(record),
            root_cause="Known fixture contact",
            corrective_action="Replace the worn pogo pin",
            review_status="draft",
        ),
        owner=author,
    )
    if status == "reviewed":
        reviewed = store.update(
            entry.playbook_id,
            PlaybookUpdateRequest(review_status="reviewed"),
            actor=reviewer,
        )
        assert reviewed is not None
        return reviewed
    return entry


def test_reviewed_playbook_precedes_cache_and_llm(tmp_path) -> None:
    record = _record()
    store = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
    playbook = _create_playbook(store, record)
    cache = CountingCache()
    calls = 0
    progress: list[tuple[int, int, str, str]] = []

    def should_not_call(*args: Any):  # noqa: ANN202, ARG001
        nonlocal calls
        calls += 1
        raise AssertionError("LLM should not run for a reviewed playbook")

    job = Job(job_id="job", records=[record])
    analyze_job(
        job,
        analyze_failure=should_not_call,
        cache=cache,
        playbook_store=store,
        progress_callback=lambda processed, total, message, stage: progress.append(
            (processed, total, message, stage)
        ),
    )

    assert calls == 0
    assert cache.get_calls == 0
    assert cache.put_calls == 0
    assert record.analysis_source == "playbook"
    assert record.playbook_id == playbook.playbook_id
    assert record.playbook_approved_by == "reviewer"
    assert record.analysis_cache_key is None
    assert job.llm_metrics.playbook_hits == 1
    assert job.llm_metrics.calls_skipped_by_cache == 1
    assert job.llm_metrics.disk_cache_hits == 0
    assert job.llm_metrics.local_cache_hits == 0
    assert progress[-1][2] == "Matched known failure for signature 1/1"
    assert progress[-1][3] == "playbook"


def test_duplicate_signature_keeps_playbook_provenance(tmp_path) -> None:
    first = _record("u1")
    second = _record("u2")
    store = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
    _create_playbook(store, first)
    job = Job(job_id="job", records=[first, second])

    analyze_job(job, cache=CountingCache(), playbook_store=store)

    assert first.analysis_source == second.analysis_source == "playbook"
    assert first.playbook_id == second.playbook_id == "playbook-1"
    assert first.playbook_approved_by == second.playbook_approved_by == "reviewer"
    assert job.llm_metrics.playbook_hits == 2
    assert job.llm_metrics.cache_hits == 0


def test_draft_playbook_does_not_override_analysis(tmp_path) -> None:
    record = _record()
    store = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
    _create_playbook(store, record, status="draft")

    analyze_job(
        Job(job_id="job", records=[record]),
        analyze_failure=lambda *args: ("live root", "live action", "stub"),
        cache=CountingCache(),
        playbook_store=store,
    )

    assert record.analysis_source == "local-cache"
    assert record.root_cause == "stale cache"


def test_retired_playbook_falls_through_on_reanalysis(tmp_path) -> None:
    record = _record()
    store = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
    _create_playbook(store, record)
    job = Job(job_id="job", records=[record])
    analyze_job(job, cache=CountingCache(), playbook_store=store)
    store.retire("playbook-1")

    reanalyze_unit(
        job,
        record.unit_id,
        analyze_failure=lambda *args: ("fresh root", "fresh action", "stub"),
        playbook_store=store,
    )

    assert record.analysis_source == "stub"
    assert record.playbook_id is None
    assert record.root_cause == "fresh root"


def test_playbook_survives_knowledge_rebuild(tmp_path) -> None:
    record = _record()
    playbook_path = str(tmp_path / "playbooks.json")
    playbooks = AdminPlaybookStore(playbook_path)
    _create_playbook(playbooks, record)
    knowledge = KnowledgeStore(
        str(tmp_path / "manifest.json"),
        str(tmp_path / "index.json"),
        str(tmp_path / "sections.jsonl"),
    )

    KnowledgeIngestionService(knowledge).build([])

    assert AdminPlaybookStore(playbook_path).find_reviewed(
        signature=signature_for(record), product_code="P1"
    ) is not None


def test_retrieval_exposes_reviewed_playbooks_without_generated_pack(tmp_path) -> None:
    record = _record()
    playbooks = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
    _create_playbook(playbooks, record)
    knowledge = KnowledgeStore(
        str(tmp_path / "missing-manifest.json"),
        str(tmp_path / "missing-index.json"),
        str(tmp_path / "missing-sections.jsonl"),
    )

    context = LexicalKnowledgeRetriever(knowledge, playbooks).retrieve(record)

    assert [entry.playbook_id for entry in context.admin_playbooks] == ["playbook-1"]


@pytest.fixture()
def playbook_client(tmp_path):
    from app.dependencies import get_playbook_store
    from app.main import app

    store = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
    app.dependency_overrides[get_playbook_store] = lambda: store
    app.dependency_overrides[get_identity_provider] = lambda: EntraOidcIdentityProvider()
    client = TestClient(app, raise_server_exceptions=True)
    try:
        yield client
    finally:
        app.dependency_overrides.clear()


def test_playbook_routes_enforce_admin_mutation_and_support_retirement(playbook_client) -> None:
    payload = {
        "product_code": "P1",
        "log_signature": "0123456789abcdef",
        "root_cause": "Known root",
        "corrective_action": "Known action",
        "review_status": "draft",
    }
    forbidden = playbook_client.post(
        "/api/knowledge/playbooks",
        headers=sso_auth_headers("eng1", roles=(ROLE_ENGINEER,)),
        json=payload,
    )
    assert forbidden.status_code == 403

    created = playbook_client.post(
        "/api/knowledge/playbooks",
        headers=sso_auth_headers("maker", roles=(ROLE_CURATOR,)),
        json=payload,
    )
    assert created.status_code == 200
    body = created.json()
    playbook_id = body["playbook_id"]
    assert body["created_by"] == "maker"
    assert body["updated_by"] == "maker"
    assert body["approved_by"] is None
    assert body["version"] == 1
    assert body["history"] == []

    listed = playbook_client.get(
        "/api/knowledge/playbooks",
        headers=sso_auth_headers("eng1", roles=(ROLE_ENGINEER,)),
    )
    assert [entry["playbook_id"] for entry in listed.json()["entries"]] == [playbook_id]

    # Self-approval by creator must be denied (HTTP 403).
    self_approved = playbook_client.patch(
        f"/api/knowledge/playbooks/{playbook_id}",
        headers=sso_auth_headers("maker", roles=(ROLE_CURATOR,)),
        json={"review_status": "reviewed"},
    )
    assert self_approved.status_code == 403

    # Distinct reviewer can approve.
    reviewed = playbook_client.patch(
        f"/api/knowledge/playbooks/{playbook_id}",
        headers=sso_auth_headers("checker", roles=(ROLE_ADMIN,)),
        json={"review_status": "reviewed"},
    )
    assert reviewed.status_code == 200
    reviewed_body = reviewed.json()
    assert reviewed_body["review_status"] == "reviewed"
    assert reviewed_body["approved_by"] == "checker"
    assert reviewed_body["approved_at"] is not None
    assert reviewed_body["version"] == 2
    assert len(reviewed_body["history"]) == 1

    retired = playbook_client.delete(
        f"/api/knowledge/playbooks/{playbook_id}",
        headers=sso_auth_headers("checker", roles=(ROLE_ADMIN,)),
    )
    assert retired.status_code == 200
    assert retired.json()["review_status"] == "retired"


def test_playbook_maker_checker_blocks_direct_reviewed_and_editor_self_approval(playbook_client) -> None:
    # Cannot create directly as reviewed.
    direct_reviewed = playbook_client.post(
        "/api/knowledge/playbooks",
        headers=sso_auth_headers("alice", roles=(ROLE_CURATOR,)),
        json={
            "product_code": "P1",
            "log_signature": "0123456789abcdef",
            "root_cause": "Root",
            "corrective_action": "Action",
            "review_status": "reviewed",
        },
    )
    assert direct_reviewed.status_code == 403

    # Alice creates draft -> Bob edits content -> Bob cannot approve his own edit (403) -> Charlie approves.
    created = playbook_client.post(
        "/api/knowledge/playbooks",
        headers=sso_auth_headers("alice", roles=(ROLE_CURATOR,)),
        json={
            "product_code": "P1",
            "log_signature": "0123456789abcdef",
            "root_cause": "Initial root",
            "corrective_action": "Initial action",
            "review_status": "draft",
        },
    )
    assert created.status_code == 200
    pid = created.json()["playbook_id"]

    # Bob edits and tries to approve in one request -> 403.
    edit_and_approve = playbook_client.patch(
        f"/api/knowledge/playbooks/{pid}",
        headers=sso_auth_headers("bob", roles=(ROLE_CURATOR,)),
        json={"root_cause": "Updated root", "review_status": "reviewed"},
    )
    assert edit_and_approve.status_code == 403

    # Bob edits draft normally -> updated_by becomes bob.
    edited = playbook_client.patch(
        f"/api/knowledge/playbooks/{pid}",
        headers=sso_auth_headers("bob", roles=(ROLE_CURATOR,)),
        json={"root_cause": "Updated root"},
    )
    assert edited.status_code == 200
    assert edited.json()["updated_by"] == "bob"

    # Neither creator (Alice, case-insensitive) nor last editor (Bob) may approve.
    assert playbook_client.patch(
        f"/api/knowledge/playbooks/{pid}",
        headers=sso_auth_headers("ALICE", roles=(ROLE_CURATOR,)),
        json={"review_status": "reviewed"},
    ).status_code == 403
    assert playbook_client.patch(
        f"/api/knowledge/playbooks/{pid}",
        headers=sso_auth_headers("bob", roles=(ROLE_CURATOR,)),
        json={"review_status": "reviewed"},
    ).status_code == 403

    # Third reviewer Charlie succeeds.
    approved = playbook_client.patch(
        f"/api/knowledge/playbooks/{pid}",
        headers=sso_auth_headers("charlie", roles=(ROLE_ADMIN,)),
        json={"review_status": "reviewed"},
    )
    assert approved.status_code == 200
    assert approved.json()["approved_by"] == "charlie"
    assert approved.json()["updated_by"] == "bob"
    assert approved.json()["created_by"] == "alice"


def test_playbook_revision_history_and_rollback(playbook_client) -> None:
    created = playbook_client.post(
        "/api/knowledge/playbooks",
        headers=sso_auth_headers("alice", roles=(ROLE_CURATOR,)),
        json={
            "product_code": "P1",
            "log_signature": "0123456789abcdef",
            "root_cause": "Root v1",
            "corrective_action": "Action v1",
            "review_status": "draft",
        },
    )
    pid = created.json()["playbook_id"]

    # Approve v1 -> v2 (reviewed).
    approved = playbook_client.patch(
        f"/api/knowledge/playbooks/{pid}",
        headers=sso_auth_headers("bob", roles=(ROLE_CURATOR,)),
        json={"review_status": "reviewed"},
    )
    assert approved.status_code == 200
    assert approved.json()["version"] == 2

    # Content edit on reviewed playbook demotes back to draft -> v3.
    edited = playbook_client.patch(
        f"/api/knowledge/playbooks/{pid}",
        headers=sso_auth_headers("charlie", roles=(ROLE_CURATOR,)),
        json={"root_cause": "Bad root v3"},
    )
    assert edited.status_code == 200
    assert edited.json()["review_status"] == "draft"
    assert edited.json()["approved_by"] is None
    assert edited.json()["version"] == 3

    # Rollback to version 1 restores original root_cause and records v3 in history.
    rolled = playbook_client.post(
        f"/api/knowledge/playbooks/{pid}/rollback",
        headers=sso_auth_headers("dana", roles=(ROLE_ADMIN,)),
        json={"version": 1},
    )
    assert rolled.status_code == 200
    body = rolled.json()
    assert body["root_cause"] == "Root v1"
    assert body["corrective_action"] == "Action v1"
    assert body["review_status"] == "draft"
    assert body["approved_by"] is None
    assert body["updated_by"] == "dana"
    assert body["version"] == 4
    assert [rev["version"] for rev in body["history"]] == [1, 2, 3]

    # Nonexistent revision returns 404.
    missing = playbook_client.post(
        f"/api/knowledge/playbooks/{pid}/rollback",
        headers=sso_auth_headers("dana", roles=(ROLE_ADMIN,)),
        json={"version": 99},
    )
    assert missing.status_code == 404


def test_playbook_store_direct_maker_checker_and_rollback_errors(tmp_path) -> None:
    store = AdminPlaybookStore(str(tmp_path / "playbooks.json"))
    with pytest.raises(MakerCheckerViolationError):
        store.create(
            "pb-bad",
            PlaybookCreateRequest(
                product_code="P1",
                log_signature="0123456789abcdef",
                root_cause="R",
                corrective_action="A",
                review_status="reviewed",
            ),
            owner="alice",
        )
    created = store.create(
        "pb-1",
        PlaybookCreateRequest(
            product_code="P1",
            log_signature="0123456789abcdef",
            root_cause="R",
            corrective_action="A",
            review_status="draft",
        ),
        owner="alice",
    )
    with pytest.raises(RevisionNotFoundError):
        store.rollback(created.playbook_id, 5, actor="bob")