"""Unit tests for RBAC role model, AGS/Entra group mapping, and fail-closed startup checks."""
from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.auth import (
    AuthenticatedUser,
    GroupRoleMapper,
    ROLE_ADMIN,
    ROLE_CURATOR,
    ROLE_ENGINEER,
    ROLE_MANAGER,
    ROLE_VIEWER,
    map_groups_to_roles,
    require_roles,
    require_user,
)
from app.config import Settings
from app.contracts import IdentityProvider


class _StubIdentityProvider:
    @property
    def mode(self) -> str:
        return "dev_local"

    def authenticate(self, request):  # noqa: ARG002
        return AuthenticatedUser(
            login="alice",
            subject_id="sub-alice",
            email="alice@intel.com",
            roles=(ROLE_ENGINEER,),
            groups=("AGS-CoTrace-Engineers",),
            auth_method="iis_headers",
            session_id="sess-1",
        )


class TestAuthenticatedUserModel:
    def test_expands_identity_fields_and_normalizes_roles(self):
        user = AuthenticatedUser(
            login="alice",
            subject_id="oid-123",
            email="alice@intel.com",
            roles=("ENGINEER", "viewer", "unknown_role", "engineer"),
            groups=("AMR\\CoTrace-Eng", "amr\\cotrace-eng", "  "),
            auth_method="iis_headers",
            session_id="jti-1",
        )
        assert user.subject_id == "oid-123"
        assert user.github_id == "oid-123"
        assert user.username == "alice"
        assert user.email == "alice@intel.com"
        assert user.roles == (ROLE_ENGINEER, ROLE_VIEWER)
        assert user.groups == ("AMR\\CoTrace-Eng",)
        assert user.is_admin is False
        assert user.primary_role == ROLE_ENGINEER
        assert user.has_role("engineer") is True
        assert user.has_role("admin") is False
        assert user.has_any_role("curator", "engineer") is True

    def test_admin_role_and_is_admin_stay_synchronized(self):
        by_role = AuthenticatedUser(login="bob", subject_id="sub-bob", roles=(ROLE_ADMIN,))
        assert by_role.is_admin is True
        assert ROLE_ADMIN in by_role.roles

        by_flag = AuthenticatedUser(login="carol", github_id="sub-carol", is_admin=True)
        assert by_flag.subject_id == "sub-carol"
        assert by_flag.is_admin is True
        assert by_flag.roles == (ROLE_ADMIN,)

    def test_identity_provider_protocol_structural_compatibility(self):
        provider: IdentityProvider = _StubIdentityProvider()
        assert provider.mode == "dev_local"
        user = provider.authenticate(object())
        assert user is not None
        assert user.subject_id == "sub-alice"


class TestGroupRoleMapper:
    def test_maps_ags_domain_and_entra_group_ids_case_insensitively(self):
        mapper = GroupRoleMapper({
            ROLE_VIEWER: ["CoTrace-Viewers"],
            ROLE_ENGINEER: ["AGS_COTRACE_ENG"],
            ROLE_MANAGER: ["guid-manager-001"],
            ROLE_CURATOR: ["CoTrace-Curators"],
            ROLE_ADMIN: ["AMR\\CoTrace-Admins"],
        })
        roles = mapper.map_groups([
            "amr\\ags_cotrace_eng",
            "GUID-MANAGER-001",
            "AMR\\CoTrace-Admins",
        ])
        assert roles == (ROLE_ADMIN, ROLE_MANAGER, ROLE_ENGINEER)

    def test_unmapped_groups_fail_closed_with_no_roles(self):
        mapper = GroupRoleMapper({
            ROLE_ENGINEER: ["CoTrace-Eng"],
            ROLE_ADMIN: ["CoTrace-Admin"],
        })
        assert mapper.map_groups(["Random-Group", "Domain\\Other"]) == ()
        assert mapper.map_groups([]) == ()

    def test_map_groups_to_roles_reads_settings(self, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "RBAC_GROUP_CURATOR", ["AGS-Curators"])
        monkeypatch.setattr(settings, "RBAC_GROUP_VIEWER", ["AGS-Viewers"])
        monkeypatch.setattr(settings, "RBAC_GROUP_ENGINEER", [])
        monkeypatch.setattr(settings, "RBAC_GROUP_MANAGER", [])
        monkeypatch.setattr(settings, "RBAC_GROUP_ADMIN", [])
        assert map_groups_to_roles(["INTEL\\AGS-Curators"]) == (ROLE_CURATOR,)


class TestRequireRolesDependency:
    def test_rejects_invalid_or_empty_role_definitions(self):
        with pytest.raises(ValueError, match="at least one"):
            require_roles()
        with pytest.raises(ValueError, match="Unknown RBAC role"):
            require_roles("superuser")

    def test_allows_matching_role_and_denies_non_matching_role(self):
        app = FastAPI()

        @app.get("/curator-only")
        def curator_only(user: AuthenticatedUser = Depends(require_roles(ROLE_CURATOR, ROLE_ADMIN))):
            return {"login": user.login, "roles": list(user.roles)}

        client = TestClient(app)

        app.dependency_overrides[require_user] = lambda: AuthenticatedUser(
            login="eng1", subject_id="u1", roles=(ROLE_ENGINEER,)
        )
        assert client.get("/curator-only").status_code == 403

        app.dependency_overrides[require_user] = lambda: AuthenticatedUser(
            login="cur1", subject_id="u2", roles=(ROLE_CURATOR,)
        )
        resp = client.get("/curator-only")
        assert resp.status_code == 200
        assert resp.json() == {"login": "cur1", "roles": [ROLE_CURATOR]}


class TestProductionFailClosedStartup:
    def _prod_settings(self) -> Settings:
        cfg = Settings()
        cfg.ENVIRONMENT = "production"
        cfg.AUTH_MODE = "iis_headers"
        cfg.LLM_PROVIDER = "offline_stub"
        cfg.JWT_SECRET = "s" * 48
        cfg.COOKIE_SECURE = True
        return cfg

    def test_valid_production_posture_passes(self):
        cfg = self._prod_settings()
        cfg.validate_enterprise_only()

    def test_production_rejects_dev_local_auth_mode(self):
        cfg = self._prod_settings()
        cfg.AUTH_MODE = "dev_local"
        with pytest.raises(RuntimeError, match="AUTH_MODE='dev_local' is forbidden"):
            cfg.validate_enterprise_only()

    def test_production_rejects_copilot_cli_provider(self):
        cfg = self._prod_settings()
        cfg.LLM_PROVIDER = "copilot_cli"
        with pytest.raises(RuntimeError, match="LLM_PROVIDER='copilot_cli' is forbidden"):
            cfg.validate_enterprise_only()

    def test_production_rejects_weak_jwt_secret(self):
        cfg = self._prod_settings()
        cfg.JWT_SECRET = "too-short"
        with pytest.raises(RuntimeError, match="JWT_SECRET must be at least 32 bytes"):
            cfg.validate_enterprise_only()

    def test_production_rejects_insecure_cookies(self):
        cfg = self._prod_settings()
        cfg.COOKIE_SECURE = False
        with pytest.raises(RuntimeError, match="COOKIE_SECURE must be enabled"):
            cfg.validate_enterprise_only()

    @pytest.mark.parametrize("bad_env", ["staging", ""])
    def test_invalid_environment_rejected(self, bad_env):
        cfg = self._prod_settings()
        cfg.ENVIRONMENT = bad_env
        with pytest.raises(RuntimeError, match="ENVIRONMENT="):
            cfg.validate_security_posture()

    @pytest.mark.parametrize("bad_mode", ["anonymous", "basic", ""])
    def test_invalid_auth_mode_rejected(self, bad_mode):
        cfg = self._prod_settings()
        cfg.AUTH_MODE = bad_mode
        with pytest.raises(RuntimeError, match="AUTH_MODE="):
            cfg.validate_security_posture()
