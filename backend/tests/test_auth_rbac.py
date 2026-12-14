"""Unit tests for RBAC role model, AGS/Entra group mapping, and fail-closed startup checks."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from app.auth import (
    AuthenticatedUser,
    GroupRoleMapper,
    ROLE_ADMIN,
    ROLE_CURATOR,
    ROLE_ENGINEER,
    ROLE_MANAGER,
    ROLE_VIEWER,
    get_identity_provider,
    map_groups_to_roles,
    require_roles,
    require_user,
)
from app.auth_providers import EntraOidcIdentityProvider, IisHeaderIdentityProvider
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
        cfg.IIS_PROXY_SHARED_SECRET = "p" * 32
        cfg.IIS_TRUSTED_PROXY_IPS = ["127.0.0.1", "::1"]
        cfg.LLM_PROVIDER = "offline_stub"
        cfg.JWT_SECRET = "s" * 48
        cfg.COOKIE_SECURE = True
        return cfg

    def test_valid_production_posture_passes(self):
        cfg = self._prod_settings()
        cfg.validate_enterprise_only()

    def test_production_iis_requires_proxy_shared_secret(self):
        cfg = self._prod_settings()
        cfg.IIS_PROXY_SHARED_SECRET = "short"
        with pytest.raises(RuntimeError, match="IIS_PROXY_SHARED_SECRET"):
            cfg.validate_enterprise_only()

    def test_production_entra_requires_https_redirect_and_tenant(self):
        cfg = self._prod_settings()
        cfg.AUTH_MODE = "entra_oidc"
        cfg.ENTRA_CLIENT_ID = "client-123"
        cfg.ENTRA_REDIRECT_URI = "http://insecure.local/api/auth/callback"
        cfg.ENTRA_TENANT_ID = "tenant-123"
        with pytest.raises(RuntimeError, match="ENTRA_REDIRECT_URI must use https://"):
            cfg.validate_enterprise_only()

        cfg.ENTRA_REDIRECT_URI = "https://cotrace.intel.com/api/auth/callback"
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


def _make_rsa_keypair(kid: str = "key-1"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["kid"] = kid
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, {"keys": [jwk_dict]}


class TestIisHeaderIdentityProvider:
    def _build_app(self, provider: IisHeaderIdentityProvider) -> FastAPI:
        app = FastAPI()
        app.dependency_overrides[get_identity_provider] = lambda: provider

        @app.get("/whoami")
        def whoami(user: AuthenticatedUser = Depends(require_user)):
            return {
                "subject_id": user.subject_id,
                "login": user.login,
                "email": user.email,
                "roles": list(user.roles),
                "groups": list(user.groups),
                "auth_method": user.auth_method,
            }

        return app

    def test_rejects_spoofed_headers_from_untrusted_peer(self):
        provider = IisHeaderIdentityProvider(
            shared_secret="trusted-proxy-secret-value-1234",
            trusted_proxy_ips=("127.0.0.1",),
            role_mapper=GroupRoleMapper({ROLE_ADMIN: ["CoTrace-Admins"]}),
        )
        client = TestClient(self._build_app(provider), client=("10.20.30.40", 50000))
        resp = client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "AMR\\attacker",
                "X-Authenticated-Groups": "AMR\\CoTrace-Admins",
            },
        )
        assert resp.status_code == 401

    def test_rejects_missing_or_wrong_proxy_secret_even_from_loopback(self):
        provider = IisHeaderIdentityProvider(
            shared_secret="trusted-proxy-secret-value-1234",
            trusted_proxy_ips=("127.0.0.1",),
            role_mapper=GroupRoleMapper({ROLE_ENGINEER: ["CoTrace-Eng"]}),
        )
        client = TestClient(self._build_app(provider), client=("127.0.0.1", 50000))
        for secret in (None, "wrong-secret"):
            headers = {
                "X-Authenticated-User": "AMR\\alice",
                "X-Authenticated-Groups": "AMR\\CoTrace-Eng",
            }
            if secret is not None:
                headers["X-CoTrace-Proxy-Secret"] = secret
            assert client.get("/whoami", headers=headers).status_code == 401

    def test_extracts_valid_iis_identity_and_mapped_roles(self):
        provider = IisHeaderIdentityProvider(
            shared_secret="trusted-proxy-secret-value-1234",
            trusted_proxy_ips=("127.0.0.1",),
            role_mapper=GroupRoleMapper({
                ROLE_ENGINEER: ["CoTrace-Eng"],
                ROLE_CURATOR: ["CoTrace-Curators"],
            }),
        )
        client = TestClient(self._build_app(provider), client=("127.0.0.1", 50000))
        resp = client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "AMR\\jdoe",
                "X-Authenticated-Email": "jdoe@intel.com",
                "X-Authenticated-Groups": "AMR\\CoTrace-Eng; AMR\\CoTrace-Curators",
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "subject_id": "iis:amr\\jdoe",
            "login": "jdoe",
            "email": "jdoe@intel.com",
            "roles": [ROLE_CURATOR, ROLE_ENGINEER],
            "groups": ["AMR\\CoTrace-Eng", "AMR\\CoTrace-Curators"],
            "auth_method": "iis_headers",
        }

    def test_rejects_authenticated_iis_user_with_no_mapped_roles(self):
        provider = IisHeaderIdentityProvider(
            shared_secret="trusted-proxy-secret-value-1234",
            trusted_proxy_ips=("127.0.0.1",),
            role_mapper=GroupRoleMapper({ROLE_ENGINEER: ["CoTrace-Eng"]}),
        )
        client = TestClient(self._build_app(provider), client=("127.0.0.1", 50000))
        resp = client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "AMR\\guest",
                "X-Authenticated-Groups": "AMR\\Unrelated-Group",
            },
        )
        assert resp.status_code == 403


class TestEntraOidcIdentityProvider:
    @pytest.fixture()
    def oidc_env(self, monkeypatch):
        from app.config import settings

        private_key, jwks = _make_rsa_keypair("entra-kid-1")
        monkeypatch.setattr(settings, "AUTH_MODE", "entra_oidc")
        monkeypatch.setattr(settings, "ENTRA_TENANT_ID", "tenant-abc")
        monkeypatch.setattr(settings, "ENTRA_CLIENT_ID", "cotrace-client")
        monkeypatch.setattr(settings, "ENTRA_CLIENT_SECRET", "client-secret")
        monkeypatch.setattr(settings, "ENTRA_REDIRECT_URI", "https://cotrace.intel.com/api/auth/callback")
        monkeypatch.setattr(settings, "ENTRA_ISSUER", "https://login.microsoftonline.com/tenant-abc/v2.0")
        monkeypatch.setattr(settings, "ENTRA_AUTHORIZE_URL", "https://login.microsoftonline.com/tenant-abc/oauth2/v2.0/authorize")
        monkeypatch.setattr(settings, "ENTRA_TOKEN_URL", "https://login.microsoftonline.com/tenant-abc/oauth2/v2.0/token")
        monkeypatch.setattr(settings, "ENTRA_JWKS_URL", "https://login.microsoftonline.com/tenant-abc/discovery/v2.0/keys")
        monkeypatch.setattr(settings, "ENTRA_REQUIRE_MFA_FOR_PRIVILEGED", True)
        monkeypatch.setattr(settings, "JWT_SECRET", "j" * 48)
        monkeypatch.setattr(settings, "COOKIE_SECURE", False)
        return private_key, jwks

    def _sign_id_token(self, private_key, *, nonce: str, groups: list[str], amr: list[str], kid: str = "entra-kid-1", aud: str = "cotrace-client", iss: str = "https://login.microsoftonline.com/tenant-abc/v2.0") -> str:
        now = int(time.time())
        return jwt.encode(
            {
                "iss": iss,
                "aud": aud,
                "sub": "sub-entra-1",
                "oid": "oid-entra-1",
                "preferred_username": "alice@intel.com",
                "name": "Alice Engineer",
                "groups": groups,
                "amr": amr,
                "nonce": nonce,
                "iat": now,
                "auth_time": now,
                "exp": now + 600,
            },
            private_key,
            algorithm="RS256",
            headers={"kid": kid},
        )

    def test_full_oidc_pkce_jwks_flow_via_fastapi_routes(self, oidc_env):
        from app.main import app as fastapi_app

        private_key, jwks = oidc_env
        captured_token_forms: list[dict[str, str]] = []
        expected_nonce_holder: dict[str, str] = {}

        def fake_exchange(url: str, form: dict[str, str]) -> dict:
            captured_token_forms.append({"url": url, **form})
            id_token = self._sign_id_token(
                private_key,
                nonce=expected_nonce_holder["nonce"],
                groups=["guid-admin"],
                amr=["pwd", "mfa"],
            )
            return {"id_token": id_token}

        provider = EntraOidcIdentityProvider(
            role_mapper=GroupRoleMapper({ROLE_ADMIN: ["guid-admin"]}),
            jwks_fetcher=lambda _url: jwks,
            token_exchanger=fake_exchange,
        )
        fastapi_app.dependency_overrides[get_identity_provider] = lambda: provider
        client = TestClient(fastapi_app)
        try:
            # 1. Start login (also verify open-redirect attempt is sanitized to '/')
            login_resp = client.get("/api/auth/login?return_to=https://evil.example", follow_redirects=False)
            assert login_resp.status_code == 302
            location = login_resp.headers["location"]
            parsed = urlsplit(location)
            qs = parse_qs(parsed.query)
            assert qs["code_challenge_method"] == ["S256"]
            assert qs["client_id"] == ["cotrace-client"]
            state = qs["state"][0]
            nonce = qs["nonce"][0]
            challenge = qs["code_challenge"][0]
            expected_nonce_holder["nonce"] = nonce

            # 2. Complete callback
            cb_resp = client.get(
                f"/api/auth/callback?code=auth-code-xyz&state={state}",
                follow_redirects=False,
            )
            assert cb_resp.status_code == 302
            assert cb_resp.headers["location"].endswith("/")
            assert "evil.example" not in cb_resp.headers["location"]

            # Verify PKCE verifier matches S256 challenge
            assert len(captured_token_forms) == 1
            verifier = captured_token_forms[0]["code_verifier"]
            computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
            assert computed == challenge

            # 3. Authenticated /api/me uses signed session cookie
            me_resp = client.get("/api/me")
            assert me_resp.status_code == 200
            body = me_resp.json()
            assert body["subject_id"] == "oid-entra-1"
            assert body["login"] == "alice"
            assert body["email"] == "alice@intel.com"
            assert body["roles"] == [ROLE_ADMIN]
            assert body["auth_method"] == "entra_oidc"
        finally:
            fastapi_app.dependency_overrides.pop(get_identity_provider, None)

    def test_rejects_oidc_state_mismatch(self, oidc_env):
        private_key, jwks = oidc_env
        provider = EntraOidcIdentityProvider(
            role_mapper=GroupRoleMapper({ROLE_ENGINEER: ["guid-eng"]}),
            jwks_fetcher=lambda _url: jwks,
            token_exchanger=lambda _u, _f: {"id_token": ""},
        )
        _url, tx_cookie = provider.build_login_redirect("/engineer")
        with pytest.raises(Exception) as exc_info:
            provider.handle_callback(code="abc", state="tampered-state", tx_cookie=tx_cookie)
        assert getattr(exc_info.value, "status_code", None) == 401

    def test_rejects_forged_jwks_signature(self, oidc_env):
        _good_key, jwks = oidc_env
        attacker_key, _ = _make_rsa_keypair("entra-kid-1")
        nonce_holder: dict[str, str] = {}

        provider = EntraOidcIdentityProvider(
            role_mapper=GroupRoleMapper({ROLE_ENGINEER: ["guid-eng"]}),
            jwks_fetcher=lambda _url: jwks,
            token_exchanger=lambda _u, _f: {
                "id_token": self._sign_id_token(
                    attacker_key,
                    nonce=nonce_holder["nonce"],
                    groups=["guid-eng"],
                    amr=["pwd"],
                )
            },
        )
        url, tx_cookie = provider.build_login_redirect("/")
        qs = parse_qs(urlsplit(url).query)
        nonce_holder["nonce"] = qs["nonce"][0]

        with pytest.raises(Exception) as exc_info:
            provider.handle_callback(code="abc", state=qs["state"][0], tx_cookie=tx_cookie)
        assert getattr(exc_info.value, "status_code", None) == 401

    def test_enforces_mfa_amr_claim_for_privileged_roles(self, oidc_env):
        private_key, jwks = oidc_env
        nonce_holder: dict[str, str] = {}

        provider = EntraOidcIdentityProvider(
            role_mapper=GroupRoleMapper({ROLE_CURATOR: ["guid-curator"]}),
            jwks_fetcher=lambda _url: jwks,
            token_exchanger=lambda _u, _f: {
                "id_token": self._sign_id_token(
                    private_key,
                    nonce=nonce_holder["nonce"],
                    groups=["guid-curator"],
                    amr=["pwd"],  # No MFA!
                )
            },
        )
        url, tx_cookie = provider.build_login_redirect("/")
        qs = parse_qs(urlsplit(url).query)
        nonce_holder["nonce"] = qs["nonce"][0]

        with pytest.raises(Exception) as exc_info:
            provider.handle_callback(code="abc", state=qs["state"][0], tx_cookie=tx_cookie)
        assert getattr(exc_info.value, "status_code", None) == 403

    def test_oidc_routes_disabled_when_auth_mode_is_not_entra(self, monkeypatch):
        from app.config import settings
        from app.main import app as fastapi_app

        monkeypatch.setattr(settings, "AUTH_MODE", "dev_local")
        client = TestClient(fastapi_app)
        assert client.get("/api/auth/login", follow_redirects=False).status_code == 404
        assert client.get("/api/auth/callback?code=a&state=b", follow_redirects=False).status_code == 404
