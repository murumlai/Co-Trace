"""Tests for persisted analysis cache visibility and deletion policy."""
from __future__ import annotations

import json

from app import analysis_cache


def _save_entry(cache_key: str, *, created_by: str, role: str = "user", protected: bool = False) -> None:
    analysis_cache.set_entry(
        cache_key,
        root_cause="root",
        suggested_solution="solution",
        source="llm",
        metadata={
            "created_by": created_by,
            "created_by_login": f"{created_by}-login",
            "created_by_role": role,
            "protected": protected,
            "unit_id": "private-unit-id",
            "product_code": "M79060-001",
            "signature": "sig",
        },
    )


def test_user_can_delete_own_non_protected_entry(isolated_settings):
    _save_entry("own-key", created_by="42")

    assert analysis_cache.delete_entry("own-key", actor_id="42", actor_is_admin=False) is True
    assert analysis_cache.get_entry("own-key") is None


def test_user_cannot_delete_other_user_entry(isolated_settings):
    _save_entry("other-key", created_by="42")

    assert analysis_cache.delete_entry("other-key", actor_id="99", actor_is_admin=False) is False
    assert analysis_cache.get_entry("other-key") is not None


def test_user_cannot_delete_admin_protected_entry(isolated_settings):
    _save_entry("admin-key", created_by="1", role="admin")

    assert analysis_cache.delete_entry("admin-key", actor_id="1", actor_is_admin=False) is False
    assert analysis_cache.get_entry("admin-key") is not None


def test_admin_can_delete_any_entry(isolated_settings):
    _save_entry("admin-delete-key", created_by="42")

    assert analysis_cache.delete_entry("admin-delete-key", actor_id="1", actor_is_admin=True) is True
    assert analysis_cache.get_entry("admin-delete-key") is None


def test_normal_listing_hides_creator_and_private_unit_id(isolated_settings):
    _save_entry("visible-key", created_by="42")

    entry = analysis_cache.list_entries(actor_is_admin=False)[0]

    assert "created_by" not in entry
    assert "created_by_login" not in entry
    assert "unit_id" not in entry["metadata"]
    assert entry["metadata"]["product_code"] == "M79060-001"


def test_admin_listing_includes_creator_metadata(isolated_settings):
    _save_entry("admin-visible-key", created_by="42")

    entry = analysis_cache.list_entries(actor_is_admin=True)[0]

    assert entry["created_by"] == "42"
    assert entry["created_by_login"] == "42-login"
    assert entry["metadata"]["unit_id"] == "private-unit-id"


def test_user_save_does_not_overwrite_admin_protected_entry(isolated_settings):
    _save_entry("shared-key", created_by="1", role="admin")

    analysis_cache.set_entry(
        "shared-key",
        root_cause="user root",
        suggested_solution="user solution",
        source="llm",
        metadata={
            "created_by": "42",
            "created_by_login": "octocat",
            "created_by_role": "user",
            "product_code": "M79060-001",
            "signature": "sig",
        },
    )

    entries = analysis_cache.list_entries(actor_is_admin=True)
    protected = next(entry for entry in entries if entry["cache_key"] == "shared-key")
    revision = next(entry for entry in entries if entry.get("canonical_cache_key") == "shared-key")
    assert protected["root_cause"] == "root"
    assert protected["created_by_role"] == "admin"
    assert revision["root_cause"] == "user root"
    assert revision["created_by"] == "42"


def test_analysis_v4_entry_remains_listable_but_v5_lookup_misses(
    isolated_settings, monkeypatch
):
    key_args = {
        "error_code": "E1",
        "error_message": "failure",
        "context": "context",
        "context_source": "error_message",
        "signature": "sig",
    }
    monkeypatch.setattr(analysis_cache, "_CACHE_PROMPT_VERSION", "analysis-v4")
    old_key = analysis_cache.make_key(**key_args)
    monkeypatch.setattr(analysis_cache, "_CACHE_PROMPT_VERSION", "analysis-v5")
    current_key = analysis_cache.make_key(**key_args)
    with open(analysis_cache.settings.ANALYSIS_CACHE_FILE, "w", encoding="utf-8") as handle:
        json.dump({
            "schema_version": 1,
            "entries": {
                old_key: {
                    "cache_key": old_key,
                    "root_cause": "v4 root",
                    "suggested_solution": "v4 solution",
                    "source": "llm",
                    "prompt_version": "analysis-v4",
                }
            },
        }, handle)

    assert old_key != current_key
    assert analysis_cache.get_entry(current_key) is None
    assert analysis_cache.list_entries(actor_is_admin=True)[0]["prompt_version"] == "analysis-v4"


def test_cross_user_shared_cache_requires_reviewed_or_high_confidence(isolated_settings):
    analysis_cache.set_entry(
        "low-conf-key",
        root_cause="uncertain root",
        suggested_solution="verify",
        source="llm",
        confidence=0.45,
        metadata={
            "created_by": "user-a",
            "created_by_login": "alice",
            "created_by_role": "user",
            "product_code": "P1",
            "knowledge_hash": "kh-1",
        },
    )
    # Same user can reuse their own low-confidence entry.
    assert analysis_cache.get_entry("low-conf-key", requester_id="user-a") is not None
    # Different user is blocked from reusing unreviewed low-confidence entry.
    assert analysis_cache.get_entry("low-conf-key", requester_id="user-b") is None

    # High-confidence entry (with needs_more_evidence=False) IS eligible for cross-user reuse.
    analysis_cache.set_entry(
        "high-conf-key",
        root_cause="clear root",
        suggested_solution="replace pin",
        source="llm",
        confidence=0.9,
        needs_more_evidence=False,
        metadata={
            "created_by": "user-a",
            "created_by_login": "alice",
            "created_by_role": "user",
            "product_code": "P1",
            "knowledge_hash": "kh-1",
        },
    )
    assert analysis_cache.get_entry("high-conf-key", requester_id="user-b") is not None

    # Entry flagged needs_more_evidence=True is NOT shared across users even with high confidence.
    analysis_cache.set_entry(
        "needs-evidence-key",
        root_cause="ambiguous root",
        suggested_solution="gather more logs",
        source="llm",
        confidence=0.95,
        needs_more_evidence=True,
        metadata={
            "created_by": "user-a",
            "created_by_login": "alice",
            "created_by_role": "user",
            "product_code": "P1",
            "knowledge_hash": "kh-1",
        },
    )
    assert analysis_cache.get_entry("needs-evidence-key", requester_id="user-b") is None

    # Explicitly reviewed entry IS eligible for cross-user reuse regardless of confidence.
    analysis_cache.set_entry(
        "reviewed-key",
        root_cause="reviewed root",
        suggested_solution="reviewed fix",
        source="llm",
        confidence=0.3,
        metadata={
            "created_by": "user-a",
            "created_by_login": "alice",
            "created_by_role": "user",
            "reviewed": True,
            "product_code": "P1",
            "knowledge_hash": "kh-1",
        },
    )
    assert analysis_cache.get_entry("reviewed-key", requester_id="user-b") is not None

    # Knowledge hash mismatch invalidates cache lookup.
    assert (
        analysis_cache.get_entry(
            "high-conf-key",
            requester_id="user-b",
            expected_knowledge_hash="kh-2",
        )
        is None
    )


def test_curator_bulk_purge_by_product_endpoint(isolated_settings):
    from fastapi.testclient import TestClient

    from app.auth import ROLE_CURATOR, ROLE_ENGINEER, get_identity_provider
    from app.auth_providers import EntraOidcIdentityProvider
    from app.main import app as fastapi_app
    from tests.auth_helpers import sso_auth_headers

    analysis_cache.set_entry(
        "p1-a",
        root_cause="r1",
        suggested_solution="s1",
        source="llm",
        confidence=0.9,
        metadata={"created_by": "u1", "product_code": "PROD-A"},
    )
    analysis_cache.set_entry(
        "p1-b",
        root_cause="r2",
        suggested_solution="s2",
        source="llm",
        confidence=0.9,
        metadata={"created_by": "u2", "created_by_role": "admin", "product_code": "PROD-A"},
    )
    analysis_cache.set_entry(
        "p2-a",
        root_cause="r3",
        suggested_solution="s3",
        source="llm",
        confidence=0.9,
        metadata={"created_by": "u1", "product_code": "PROD-B"},
    )

    fastapi_app.dependency_overrides[get_identity_provider] = lambda: EntraOidcIdentityProvider()
    client = TestClient(fastapi_app, raise_server_exceptions=True)
    try:
        # Engineer cannot bulk-purge product cache.
        denied = client.delete(
            "/api/cache/analysis?product=PROD-A",
            headers=sso_auth_headers("eng1", roles=(ROLE_ENGINEER,)),
        )
        assert denied.status_code == 403

        # Curator can bulk-purge all entries for PROD-A, leaving PROD-B intact.
        resp = client.delete(
            "/api/cache/analysis?product=PROD-A",
            headers=sso_auth_headers("cur1", roles=(ROLE_CURATOR,)),
        )
        assert resp.status_code == 200
        assert resp.json() == {"product": "PROD-A", "purged": 2}
        remaining = [e["cache_key"] for e in analysis_cache.list_entries(actor_is_admin=True)]
        assert remaining == ["p2-a"]
    finally:
        fastapi_app.dependency_overrides.clear()
