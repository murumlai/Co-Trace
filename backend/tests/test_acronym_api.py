"""API tests for the acronym glossary review/maintenance routes."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.auth import ROLE_CURATOR, get_identity_provider
from app.auth_providers import EntraOidcIdentityProvider
from tests.auth_helpers import admin_auth_headers, auth_headers, sso_auth_headers


@pytest.fixture()
def env(tmp_path):
    import app.config as cfg

    cfg.settings.ANALYSIS_CACHE_FILE = str(tmp_path / "cache.json")

    from app.dependencies import get_acronym_glossary_store
    from app.knowledge.acronym_glossary import AcronymGlossaryStore
    from app.main import app as fastapi_app

    store = AcronymGlossaryStore(path=str(tmp_path / "product_acronyms.json"))
    fastapi_app.dependency_overrides[get_acronym_glossary_store] = lambda: store
    client = TestClient(fastapi_app, raise_server_exceptions=True)
    yield client, store
    fastapi_app.dependency_overrides.clear()


@pytest.fixture()
def sso_env(tmp_path):
    import app.config as cfg

    cfg.settings.ANALYSIS_CACHE_FILE = str(tmp_path / "cache.json")

    from app.dependencies import get_acronym_glossary_store
    from app.knowledge.acronym_glossary import AcronymGlossaryStore
    from app.main import app as fastapi_app

    store = AcronymGlossaryStore(path=str(tmp_path / "product_acronyms.json"))
    fastapi_app.dependency_overrides[get_acronym_glossary_store] = lambda: store
    fastapi_app.dependency_overrides[get_identity_provider] = lambda: EntraOidcIdentityProvider()
    client = TestClient(fastapi_app, raise_server_exceptions=True)
    yield client, store
    fastapi_app.dependency_overrides.clear()


def _auth(client) -> dict:  # noqa: ARG001
    return auth_headers()


def _admin_auth(client, login: str = "admin") -> dict:  # noqa: ARG001
    return admin_auth_headers(login=login)


def _seed_approved(store, *, acronym: str, definition: str, product_code: str | None) -> None:
    store.upsert_entry(
        acronym=acronym,
        definition=definition,
        product_code=product_code,
        status="needs_review",
        actor="maker",
    )
    store.upsert_entry(
        acronym=acronym,
        definition=definition,
        product_code=product_code,
        status="approved",
        actor="checker",
    )


class TestAcronymRoutesAuth:
    def test_shared_list_without_session_200(self, env):
        client, _ = env
        assert client.get("/api/knowledge/acronyms").status_code == 200

    def test_upsert_without_admin_403(self, env):
        client, _ = env
        assert client.post("/api/knowledge/acronyms", json={"acronym": "PAN"}).status_code == 403


class TestAcronymRoutes:
    def test_list_empty(self, env):
        client, _ = env
        resp = client.get("/api/knowledge/acronyms", headers=_auth(client))
        assert resp.status_code == 200
        body = resp.json()
        assert body["entries"] == []
        assert "enabled" in body

    def test_upsert_maker_checker_approval_persists(self, sso_env):
        client, store = sso_env
        # Direct self-approval is rejected with HTTP 403.
        self_approved = client.post(
            "/api/knowledge/acronyms",
            headers=sso_auth_headers("maker", roles=(ROLE_CURATOR,)),
            json={"acronym": "pan", "definition": "Board assembly",
                  "product_code": "M79060-001", "status": "approved"},
        )
        assert self_approved.status_code == 403

        # Maker proposes as needs_review.
        proposed = client.post(
            "/api/knowledge/acronyms",
            headers=sso_auth_headers("maker", roles=(ROLE_CURATOR,)),
            json={"acronym": "pan", "definition": "Board assembly",
                  "product_code": "M79060-001", "status": "needs_review"},
        )
        assert proposed.status_code == 200
        assert proposed.json()["created_by"] == "maker"
        assert proposed.json()["version"] == 1

        # Maker still cannot approve their own proposal.
        maker_approve = client.post(
            "/api/knowledge/acronyms",
            headers=sso_auth_headers("maker", roles=(ROLE_CURATOR,)),
            json={"acronym": "pan", "definition": "Board assembly",
                  "product_code": "M79060-001", "status": "approved"},
        )
        assert maker_approve.status_code == 403

        # Distinct checker approves.
        resp = client.post(
            "/api/knowledge/acronyms",
            headers=sso_auth_headers("checker", roles=(ROLE_CURATOR,)),
            json={"acronym": "pan", "definition": "Board assembly",
                  "product_code": "M79060-001", "status": "approved"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["acronym"] == "PAN"
        assert body["status"] == "approved"
        assert body["source"] == "manual"
        assert body["approved_by"] == "checker"
        assert body["approved_at"] is not None
        assert body["version"] == 2
        assert len(body["history"]) == 1
        assert len(store.list_entries()) == 1

    def test_rollback_endpoint_restores_previous_revision(self, sso_env):
        client, _ = sso_env
        client.post(
            "/api/knowledge/acronyms",
            headers=sso_auth_headers("maker", roles=(ROLE_CURATOR,)),
            json={"acronym": "PAN", "definition": "Original Board",
                  "product_code": "P1", "status": "needs_review"},
        )
        client.post(
            "/api/knowledge/acronyms",
            headers=sso_auth_headers("editor", roles=(ROLE_CURATOR,)),
            json={"acronym": "PAN", "definition": "Bad Board",
                  "product_code": "P1", "status": "needs_review"},
        )
        rolled = client.post(
            "/api/knowledge/acronyms/rollback",
            headers=sso_auth_headers("checker", roles=(ROLE_CURATOR,)),
            json={"acronym": "PAN", "product_code": "P1", "version": 1},
        )
        assert rolled.status_code == 200
        body = rolled.json()
        assert body["definition"] == "Original Board"
        assert body["status"] == "needs_review"
        assert body["version"] == 3
        assert len(body["history"]) == 2

        missing = client.post(
            "/api/knowledge/acronyms/rollback",
            headers=sso_auth_headers("checker", roles=(ROLE_CURATOR,)),
            json={"acronym": "PAN", "product_code": "P1", "version": 42},
        )
        assert missing.status_code == 404

    def test_approve_requires_definition(self, env):
        client, _ = env
        resp = client.post(
            "/api/knowledge/acronyms",
            headers=_admin_auth(client),
            json={"acronym": "PAN", "status": "approved"},
        )
        assert resp.status_code == 400

    def test_reject_needs_no_definition(self, env):
        client, store = env
        resp = client.post(
            "/api/knowledge/acronyms",
            headers=_admin_auth(client),
            json={"acronym": "WW", "status": "rejected"},
        )
        assert resp.status_code == 200
        assert store.list_entries()[0].status == "rejected"

    def test_empty_acronym_rejected(self, env):
        client, _ = env
        resp = client.post(
            "/api/knowledge/acronyms",
            headers=_admin_auth(client),
            json={"acronym": "   ", "status": "needs_review"},
        )
        assert resp.status_code == 400

    def test_non_admin_cannot_upsert(self, env):
        client, store = env
        resp = client.post(
            "/api/knowledge/acronyms",
            headers=_auth(client),
            json={"acronym": "PAN", "status": "needs_review"},
        )
        assert resp.status_code == 403
        assert store.list_entries() == []

    def test_filter_by_status(self, env):
        client, store = env
        _seed_approved(store, acronym="AIC", definition="Add-In Card", product_code=None)
        store.upsert_entry(acronym="XYZ", definition=None, product_code="P1", status="needs_review", actor="maker")
        resp = client.get("/api/knowledge/acronyms?status=needs_review", headers=_auth(client))
        assert resp.status_code == 200
        entries = resp.json()["entries"]
        assert [e["acronym"] for e in entries] == ["XYZ"]

    def test_delete_entry(self, env):
        client, store = env
        _seed_approved(store, acronym="ABC", definition="A B C", product_code="P1")
        resp = client.delete("/api/knowledge/acronyms?acronym=ABC&product=P1", headers=_admin_auth(client))
        assert resp.status_code == 200
        assert resp.json()["deleted"] == "ABC"
        assert store.list_entries() == []

    def test_delete_missing_returns_404(self, env):
        client, _ = env
        resp = client.delete("/api/knowledge/acronyms?acronym=NOPE", headers=_admin_auth(client))
        assert resp.status_code == 404

    def test_non_admin_cannot_delete(self, env):
        client, store = env
        _seed_approved(store, acronym="ABC", definition="A B C", product_code="P1")
        resp = client.delete("/api/knowledge/acronyms?acronym=ABC&product=P1", headers=_auth(client))
        assert resp.status_code == 403
        assert len(store.list_entries()) == 1
