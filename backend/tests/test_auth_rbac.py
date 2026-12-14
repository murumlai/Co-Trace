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
    MAX_PRIVILEGED_SESSION_TTL_S,
    ROLE_ADMIN,
    ROLE_CURATOR,
    ROLE_ENGINEER,
    ROLE_STAKEHOLDER,
    ROLE_VIEWER,
    SessionLifecycleStore,
    effective_session_ttl,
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
            ROLE_STAKEHOLDER: ["guid-stakeholder-001"],
            ROLE_CURATOR: ["CoTrace-Curators"],
            ROLE_ADMIN: ["AMR\\CoTrace-Admins"],
        })
        roles = mapper.map_groups([
            "amr\\ags_cotrace_eng",
            "GUID-STAKEHOLDER-001",
            "AMR\\CoTrace-Admins",
        ])
        assert roles == (ROLE_ADMIN, ROLE_STAKEHOLDER, ROLE_ENGINEER)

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
        monkeypatch.setattr(settings, "RBAC_GROUP_STAKEHOLDER", [])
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

    def test_default_auth_mode_fails_closed_to_entra_oidc(self, monkeypatch):
        monkeypatch.delenv("AUTH_MODE", raising=False)
        from app.config import Settings as _Settings

        assert _Settings.AUTH_MODE == "entra_oidc"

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

    def test_resolves_ad_groups_when_iis_sends_only_logon_user(self, monkeypatch):
        from app.ad_group_resolver import WindowsAdGroupResolver, parse_windows_user
        from app.config import settings

        assert parse_windows_user("AMR\\alice") == ("AMR", "alice")
        assert parse_windows_user("GAR\\bob") == ("GAR", "bob")
        assert parse_windows_user("carol@ger.corp.intel.com") == ("ger.corp.intel.com", "carol")
        assert parse_windows_user("dave") == (None, "dave")

        monkeypatch.setattr(settings, "IIS_RESOLVE_AD_GROUPS", True)
        calls: list[tuple[str | None, str]] = []
        now = [100.0]

        def fake_lookup(domain: str | None, username: str) -> tuple[str, ...]:
            calls.append((domain, username))
            if domain == "GAR" and username == "bob":
                return ("AGS-Engineers", "Domain Users")
            raise OSError("DC unreachable")

        resolver = WindowsAdGroupResolver(ttl_s=300, lookup_fn=fake_lookup, clock=lambda: now[0])
        provider = IisHeaderIdentityProvider(
            shared_secret="trusted-proxy-secret-value-1234",
            trusted_proxy_ips=("127.0.0.1",),
            role_mapper=GroupRoleMapper({ROLE_ENGINEER: ["AGS-Engineers"]}),
            ad_group_resolver=resolver,
        )
        client = TestClient(self._build_app(provider), client=("127.0.0.1", 50000))

        # First request queries AD for GAR\bob
        r1 = client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "GAR\\bob",
            },
        )
        assert r1.status_code == 200
        assert r1.json()["roles"] == [ROLE_ENGINEER]
        assert r1.json()["subject_id"] == "iis:gar\\bob"
        assert len(calls) == 1

        # Second request within TTL hits cache without re-querying AD
        now[0] += 60
        assert client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "GAR\\bob",
            },
        ).status_code == 200
        assert len(calls) == 1

        # After TTL expires, resolver queries AD again
        now[0] += 300
        assert client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "GAR\\bob",
            },
        ).status_code == 200
        assert len(calls) == 2

        # AD lookup error fails closed with 403
        r_err = client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "AMR\\unknown",
            },
        )
        assert r_err.status_code == 403

    def test_explicit_pilot_user_role_mapping_works_and_fails_closed(self, monkeypatch):
        from app.auth import UserRoleMapper
        from app.config import settings

        monkeypatch.setattr(settings, "IIS_RESOLVE_AD_GROUPS", False)
        provider = IisHeaderIdentityProvider(
            shared_secret="trusted-proxy-secret-value-1234",
            trusted_proxy_ips=("127.0.0.1",),
            role_mapper=GroupRoleMapper({}),
            user_role_mapper=UserRoleMapper({
                ROLE_ENGINEER: ["AMR\\alice"],
                ROLE_ADMIN: ["gar\\adm1"],
            }),
        )
        client = TestClient(self._build_app(provider), client=("127.0.0.1", 50000))

        ok = client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "AMR\\alice",
            },
        )
        assert ok.status_code == 200
        assert ok.json()["roles"] == [ROLE_ENGINEER]

        denied = client.get(
            "/whoami",
            headers={
                "X-CoTrace-Proxy-Secret": "trusted-proxy-secret-value-1234",
                "X-Authenticated-User": "AMR\\unlisted",
            },
        )
        assert denied.status_code == 403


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
        cfg = client.get("/api/auth/config").json()
        assert cfg == {"auth_mode": "dev_local", "sso_auto_redirect": False, "sso_login_url": None}

    def test_auth_config_enables_auto_redirect_only_when_entra_is_configured(self, oidc_env, monkeypatch):
        from app.config import settings
        from app.main import app as fastapi_app

        client = TestClient(fastapi_app)
        ready = client.get("/api/auth/config").json()
        assert ready == {
            "auth_mode": "entra_oidc",
            "sso_auto_redirect": True,
            "sso_login_url": "/api/auth/login",
        }

        monkeypatch.setattr(settings, "ENTRA_CLIENT_ID", "")
        unready = client.get("/api/auth/config").json()
        assert unready == {
            "auth_mode": "entra_oidc",
            "sso_auto_redirect": False,
            "sso_login_url": "/api/auth/login",
        }

    def test_accepts_entra_app_roles_claim_without_groups_and_enforces_mfa(self, oidc_env):
        private_key, jwks = oidc_env
        nonce_holder: dict[str, str] = {}

        def sign_with_app_roles(app_roles: list[str], amr: list[str]) -> str:
            now = int(time.time())
            return jwt.encode(
                {
                    "iss": "https://login.microsoftonline.com/tenant-abc/v2.0",
                    "aud": "cotrace-client",
                    "sub": "sub-app-role",
                    "oid": "oid-app-role",
                    "preferred_username": "eng@intel.com",
                    "name": "Intel Engineer",
                    "roles": app_roles,
                    "amr": amr,
                    "nonce": nonce_holder["nonce"],
                    "iat": now,
                    "auth_time": now,
                    "exp": now + 600,
                },
                private_key,
                algorithm="RS256",
                headers={"kid": "entra-kid-1"},
            )

        # 1. Engineer + prefixed Stakeholder App Roles succeed with no groups claim at all (no 200-group overage).
        provider = EntraOidcIdentityProvider(
            role_mapper=GroupRoleMapper({}),
            jwks_fetcher=lambda _url: jwks,
            token_exchanger=lambda _u, _f: {
                "id_token": sign_with_app_roles(["engineer", "CoTrace.Stakeholder", "UnknownRole"], ["pwd"])
            },
        )
        url, tx_cookie = provider.build_login_redirect("/")
        qs = parse_qs(urlsplit(url).query)
        nonce_holder["nonce"] = qs["nonce"][0]
        user, _token, _ret = provider.handle_callback(code="c1", state=qs["state"][0], tx_cookie=tx_cookie)
        assert user.roles == (ROLE_STAKEHOLDER, ROLE_ENGINEER)

        # 2. Privileged App Role (CoTrace.Admin) without MFA still fails closed with 403.
        priv_provider = EntraOidcIdentityProvider(
            role_mapper=GroupRoleMapper({}),
            jwks_fetcher=lambda _url: jwks,
            token_exchanger=lambda _u, _f: {
                "id_token": sign_with_app_roles(["CoTrace.Admin"], ["pwd"])
            },
        )
        url2, tx_cookie2 = priv_provider.build_login_redirect("/")
        qs2 = parse_qs(urlsplit(url2).query)
        nonce_holder["nonce"] = qs2["nonce"][0]
        with pytest.raises(Exception) as exc_info:
            priv_provider.handle_callback(code="c2", state=qs2["state"][0], tx_cookie=tx_cookie2)
        assert getattr(exc_info.value, "status_code", None) == 403

    def test_oidc_ssl_context_enforces_verification_and_trust_mode(self, monkeypatch):
        import ssl
        from app.auth_providers import _oidc_ssl_context
        from app.config import settings

        monkeypatch.setattr(settings, "COPILOT_CA_BUNDLE", "")
        monkeypatch.setattr(settings, "COPILOT_TLS_TRUST", "system")
        ctx_sys = _oidc_ssl_context()
        assert isinstance(ctx_sys, ssl.SSLContext)
        assert ctx_sys.verify_mode == ssl.CERT_REQUIRED

        monkeypatch.setattr(settings, "COPILOT_TLS_TRUST", "certifi")
        ctx_certifi = _oidc_ssl_context()
        assert isinstance(ctx_certifi, ssl.SSLContext)
        assert ctx_certifi.verify_mode == ssl.CERT_REQUIRED


class TestSessionLifecycleAndAdminHardening:
    def test_production_rejects_admin_password_and_excessive_admin_ttl(self):
        cfg = Settings()
        cfg.ENVIRONMENT = "production"
        cfg.AUTH_MODE = "iis_headers"
        cfg.IIS_PROXY_SHARED_SECRET = "p" * 32
        cfg.IIS_TRUSTED_PROXY_IPS = ["127.0.0.1"]
        cfg.LLM_PROVIDER = "offline_stub"
        cfg.JWT_SECRET = "s" * 48
        cfg.COOKIE_SECURE = True
        cfg.ADMIN_PASSWORD = "legacy-password"
        with pytest.raises(RuntimeError, match="ADMIN_PASSWORD is retired"):
            cfg.validate_security_posture()

        cfg.ADMIN_PASSWORD = ""
        cfg.ADMIN_SESSION_TTL_S = 28801
        with pytest.raises(RuntimeError, match="ADMIN_SESSION_TTL_S must be between"):
            cfg.validate_security_posture()

    def test_privileged_session_ttl_is_capped_at_8_hours(self, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "SESSION_TTL_S", 60 * 60 * 24 * 30)
        monkeypatch.setattr(settings, "ADMIN_SESSION_TTL_S", 60 * 60 * 8)
        assert effective_session_ttl((ROLE_ADMIN,)) == MAX_PRIVILEGED_SESSION_TTL_S
        assert effective_session_ttl((ROLE_CURATOR,)) == MAX_PRIVILEGED_SESSION_TTL_S
        assert effective_session_ttl((ROLE_ENGINEER,)) == 60 * 60 * 24 * 30

    def test_revocation_persists_across_store_reloads(self, tmp_path):
        rev_file = str(tmp_path / "revoked.json")
        now = [10_000.0]
        store1 = SessionLifecycleStore(rev_file, clock=lambda: now[0])
        store1.revoke("jti-abc", exp=now[0] + 3600)
        assert store1.is_revoked("jti-abc") is True

        # Fresh instance simulates process restart reading from disk.
        store2 = SessionLifecycleStore(rev_file, clock=lambda: now[0] + 10)
        assert store2.is_revoked("jti-abc") is True
        assert store2.touch_and_validate("jti-abc", roles=(ROLE_ADMIN,)) is False

    def test_idle_timeout_and_role_downgrade_revoke_session(self, tmp_path):
        rev_file = str(tmp_path / "revoked_idle.json")
        now = [20_000.0]
        store = SessionLifecycleStore(rev_file, clock=lambda: now[0])

        assert store.touch_and_validate("jti-1", roles=(ROLE_ENGINEER,), idle_timeout_s=1800) is True
        now[0] += 1000
        assert store.touch_and_validate("jti-1", roles=(ROLE_ENGINEER,), idle_timeout_s=1800) is True
        now[0] += 1801
        assert store.touch_and_validate("jti-1", roles=(ROLE_ENGINEER,), idle_timeout_s=1800) is False
        assert store.is_revoked("jti-1") is True

        assert store.touch_and_validate("jti-2", roles=(ROLE_ADMIN, ROLE_ENGINEER), idle_timeout_s=1800) is True
        assert store.revoke_on_role_downgrade("jti-2", (ROLE_ENGINEER,)) is True
        assert store.is_revoked("jti-2") is True

    def test_admin_login_returns_410_gone_in_production_and_sso_modes(self, monkeypatch):
        from app.config import settings
        from app.main import app as fastapi_app, get_rate_limiter

        get_rate_limiter().reset()
        client = TestClient(fastapi_app)
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        resp = client.post("/api/auth/admin/login", json={"username": "admin", "password": "pw"})
        assert resp.status_code == 410

        monkeypatch.setattr(settings, "ENVIRONMENT", "development")
        monkeypatch.setattr(settings, "AUTH_MODE", "iis_headers")
        resp2 = client.post("/api/auth/admin/login", json={"username": "admin", "password": "pw"})
        assert resp2.status_code == 410

    def test_logout_revokes_session_preventing_cookie_replay(self, tmp_path, monkeypatch):
        from app.auth import set_session_store
        from app.config import settings
        from app.main import app as fastapi_app, get_rate_limiter

        get_rate_limiter().reset()
        rev_store = SessionLifecycleStore(str(tmp_path / "logout_revoked.json"))
        set_session_store(rev_store)
        monkeypatch.setattr(settings, "ENVIRONMENT", "development")
        monkeypatch.setattr(settings, "AUTH_MODE", "entra_oidc")
        monkeypatch.setattr(settings, "JWT_SECRET", "k" * 48)

        provider = EntraOidcIdentityProvider(session_store=rev_store)
        user = AuthenticatedUser(
            login="alice",
            subject_id="sub-alice",
            roles=(ROLE_ADMIN,),
            auth_method="entra_oidc",
            session_id="jti-replay-test",
            auth_time=int(time.time()),
        )
        token = provider.issue_session_token(user)
        fastapi_app.dependency_overrides[get_identity_provider] = lambda: provider
        client = TestClient(fastapi_app)
        try:
            headers = {"Cookie": f"{settings.SESSION_COOKIE_NAME}={token}"}
            assert client.get("/api/me", headers=headers).status_code == 200
            assert client.post("/api/logout", headers=headers).status_code == 200
            # Replaying the exact same cookie after logout must fail with 401.
            assert client.get("/api/me", headers=headers).status_code == 401
        finally:
            fastapi_app.dependency_overrides.pop(get_identity_provider, None)

    def test_destructive_delete_requires_recent_step_up_auth(self, monkeypatch):
        from app.config import settings
        from app.main import app as fastapi_app, get_rate_limiter

        get_rate_limiter().reset()
        monkeypatch.setattr(settings, "STEP_UP_MAX_AGE_S", 300)

        stale_admin = AuthenticatedUser(
            login="admin",
            subject_id="sub-admin",
            roles=(ROLE_ADMIN,),
            auth_method="entra_oidc",
            auth_time=int(time.time()) - 600,
        )
        fresh_admin = AuthenticatedUser(
            login="admin",
            subject_id="sub-admin",
            roles=(ROLE_ADMIN,),
            auth_method="entra_oidc",
            auth_time=int(time.time()),
        )
        client = TestClient(fastapi_app)
        try:
            fastapi_app.dependency_overrides[require_user] = lambda: stale_admin
            resp = client.delete("/api/cache/analysis/some-key")
            assert resp.status_code == 401
            assert "step-up" in resp.json()["detail"].lower()

            fastapi_app.dependency_overrides[require_user] = lambda: fresh_admin
            resp2 = client.delete("/api/cache/analysis/some-key")
            assert resp2.status_code == 200
        finally:
            fastapi_app.dependency_overrides.pop(require_user, None)

    def test_rate_limit_middleware_returns_429_with_retry_after(self, monkeypatch):
        from app.config import settings
        from app.main import app as fastapi_app, get_rate_limiter

        get_rate_limiter().reset()
        monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
        monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_S", 60)
        monkeypatch.setattr(settings, "RATE_LIMIT_MAX_REQUESTS", 3)

        client = TestClient(fastapi_app)
        try:
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/health").status_code == 200
            limited = client.get("/api/health")
            assert limited.status_code == 429
            assert "retry-after" in limited.headers
        finally:
            get_rate_limiter().reset()


class TestCrossUserIsolationAndRoleMatrix:
    """Commit 1.4: per-user ownership, Stakeholder product scoping, and 5-role route matrix."""

    def test_cross_user_isolation_and_stakeholder_product_scope(self, tmp_path):
        from app.dependencies import get_registry
        from app.job_registry import JobRegistry
        from app.main import app as fastapi_app, get_rate_limiter
        from app.models import BatchMetadata, UnitRecord

        get_rate_limiter().reset()
        reg = JobRegistry()
        job_a_dir = tmp_path / "job-a"
        job_a_dir.mkdir()
        job_a = reg.create(
            "job-user-a",
            str(job_a_dir),
            owner_id="sub-alice",
            owner_login="alice",
            owner_role=ROLE_ENGINEER,
            batch=BatchMetadata(display_name="Alice Batch", product_codes=["PROD_A", "PROD_SECRET"]),
        )
        job_a.status = "done"
        job_a.records = [
            UnitRecord(unit_id="u1", serial_number="SN1", result="FAIL", product_code="PROD_A", error_code="E1", signature="sig1"),
            UnitRecord(unit_id="u2", serial_number="SN2", result="FAIL", product_code="PROD_SECRET", error_code="E2", signature="sig2"),
        ]

        alice = AuthenticatedUser(login="alice", subject_id="sub-alice", roles=(ROLE_ENGINEER,), auth_method="iis_headers", auth_time=int(time.time()))
        bob = AuthenticatedUser(login="bob", subject_id="sub-bob", roles=(ROLE_ENGINEER,), auth_method="iis_headers", auth_time=int(time.time()))
        stk_scoped = AuthenticatedUser(
            login="stk1",
            subject_id="sub-stk1",
            roles=(ROLE_STAKEHOLDER,),
            auth_method="iis_headers",
            auth_time=int(time.time()),
            authorized_products=("PROD_A",),
        )
        stk_unscoped = AuthenticatedUser(
            login="stk2",
            subject_id="sub-stk2",
            roles=(ROLE_STAKEHOLDER,),
            auth_method="iis_headers",
            auth_time=int(time.time()),
            authorized_products=("PROD_OTHER",),
        )

        fastapi_app.dependency_overrides[get_registry] = lambda: reg
        client = TestClient(fastapi_app)
        try:
            # Alice sees her own job
            fastapi_app.dependency_overrides[require_user] = lambda: alice
            assert [j["job_id"] for j in client.get("/api/jobs").json()["items"]] == ["job-user-a"]
            assert client.get("/api/jobs/job-user-a/status").status_code == 200
            assert client.get("/api/jobs/job-user-a/units").json()["run_count"] == 2

            # Bob cannot see or mutate Alice's job anywhere
            fastapi_app.dependency_overrides[require_user] = lambda: bob
            assert client.get("/api/jobs").json()["items"] == []
            for method, path in (
                ("GET", "/api/jobs/job-user-a/status"),
                ("GET", "/api/jobs/job-user-a/units"),
                ("GET", "/api/jobs/job-user-a/clusters"),
                ("GET", "/api/jobs/job-user-a/debug-packet?unit_id=u1"),
                ("POST", "/api/jobs/job-user-a/stop"),
                ("POST", "/api/jobs/job-user-a/units/u1/reanalyze"),
                ("GET", "/api/jobs/job-user-a/stakeholders"),
                ("GET", "/api/jobs/job-user-a/feedback"),
                ("GET", "/api/jobs/job-user-a/actions"),
            ):
                assert client.request(method, path).status_code == 404, f"Bob unexpectedly accessed {method} {path}"

            # Unscoped Stakeholder cannot see Alice's job
            fastapi_app.dependency_overrides[require_user] = lambda: stk_unscoped
            assert client.get("/api/jobs").json()["items"] == []
            assert client.get("/api/jobs/job-user-a/stakeholders").status_code == 404

            # Scoped Stakeholder sees ONLY PROD_A records, never PROD_SECRET
            fastapi_app.dependency_overrides[require_user] = lambda: stk_scoped
            assert [j["job_id"] for j in client.get("/api/jobs").json()["items"]] == ["job-user-a"]
            units_resp = client.get("/api/jobs/job-user-a/units")
            assert units_resp.status_code == 200
            assert units_resp.json()["run_count"] == 1
            stk_resp = client.get("/api/jobs/job-user-a/stakeholders")
            assert stk_resp.status_code == 200
            assert stk_resp.json()["scope"]["attempt_ids"] == ["u1"]
            # Even explicit query for PROD_SECRET is stripped by stakeholder scope
            stk_secret = client.get("/api/jobs/job-user-a/stakeholders?product=PROD_SECRET")
            assert stk_secret.status_code == 200
            assert stk_secret.json()["scope"]["attempt_ids"] == []
            # Stakeholder cannot export debug-packet or stop Alice's job
            assert client.get("/api/jobs/job-user-a/debug-packet?unit_id=u1").status_code == 403
            assert client.post("/api/jobs/job-user-a/stop").status_code == 403
        finally:
            fastapi_app.dependency_overrides.pop(require_user, None)
            fastapi_app.dependency_overrides.pop(get_registry, None)

    def test_five_role_authorization_matrix(self, tmp_path):
        from app.dependencies import get_analysis_cache, get_knowledge_store, get_playbook_store, get_registry
        from app.job_registry import JobRegistry
        from app.main import app as fastapi_app, get_rate_limiter
        from app.models import UnitRecord

        get_rate_limiter().reset()
        reg = JobRegistry()
        now = int(time.time())

        def make_user(role: str) -> AuthenticatedUser:
            sub = f"sub-{role}"
            jdir = tmp_path / f"job-{role}"
            jdir.mkdir()
            job = reg.create(f"job-{role}", str(jdir), owner_id=sub, owner_login=role, owner_role=role)
            job.records = [UnitRecord(unit_id="u1", serial_number="SN1", result="FAIL", product_code="P1", error_code="E1", signature="0123456789abcdef")]
            return AuthenticatedUser(login=role, subject_id=sub, roles=(role,), auth_method="entra_oidc", auth_time=now)

        users = {r: make_user(r) for r in (ROLE_VIEWER, ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_CURATOR, ROLE_ADMIN)}
        playbook_body = {
            "product_code": "P1",
            "log_signature": "0123456789abcdef",
            "root_cause": "Fixture pin bent",
            "corrective_action": "Replace socket pin",
        }

        class StubPlaybookStore:
            def list_entries(self, **_kw):
                return []

            def create(self, pid, req, owner):
                class _E:
                    def model_dump(self):
                        return {"playbook_id": pid, "owner": owner, "product_code": req.product_code}
                return _E()

        class StubCache:
            def list_entries(self, **_kw):
                return []

            def delete_entry(self, key, **_kw):
                return True

        class StubKnowledgeStore:
            def load_manifest(self):
                return None

            def iter_sections(self):
                return []

            def delete_pack(self):
                return None

        fastapi_app.dependency_overrides[get_registry] = lambda: reg
        fastapi_app.dependency_overrides[get_playbook_store] = lambda: StubPlaybookStore()
        fastapi_app.dependency_overrides[get_analysis_cache] = lambda: StubCache()
        fastapi_app.dependency_overrides[get_knowledge_store] = lambda: StubKnowledgeStore()
        client = TestClient(fastapi_app)
        try:
            # Viewer: read-only jobs & knowledge; NO upload, NO debug-packet, NO stop, NO mutations
            fastapi_app.dependency_overrides[require_user] = lambda: users[ROLE_VIEWER]
            assert client.get("/api/jobs/job-viewer/status").status_code == 200
            assert client.get("/api/jobs/job-viewer/units").status_code == 200
            assert client.get("/api/knowledge").status_code == 200
            assert client.get("/api/jobs/job-viewer/debug-packet?unit_id=u1").status_code == 403
            assert client.post("/api/upload").status_code == 403
            assert client.post("/api/jobs/job-viewer/stop").status_code == 403
            assert client.post("/api/jobs/job-viewer/feedback", json={"unit_id": "u1", "action": "confirm"}).status_code == 403
            assert client.post("/api/knowledge/playbooks", json=playbook_body).status_code == 403
            assert client.delete("/api/knowledge").status_code == 403

            # Engineer: debug-packet & stop allowed; playbook/knowledge curation & pack delete denied
            fastapi_app.dependency_overrides[require_user] = lambda: users[ROLE_ENGINEER]
            assert client.get("/api/jobs/job-engineer/debug-packet?unit_id=u1").status_code == 200
            assert client.post("/api/jobs/job-engineer/stop").status_code == 200
            assert client.get("/api/cache/analysis").status_code == 200
            assert client.delete("/api/cache/analysis/k1").status_code == 403
            assert client.post("/api/knowledge/playbooks", json=playbook_body).status_code == 403
            assert client.delete("/api/knowledge").status_code == 403

            # Curator: playbook curation & cache purge allowed; full knowledge pack delete denied (admin-only)
            fastapi_app.dependency_overrides[require_user] = lambda: users[ROLE_CURATOR]
            assert client.post("/api/knowledge/playbooks", json=playbook_body).status_code == 200
            assert client.delete("/api/cache/analysis/k1").status_code == 200
            assert client.delete("/api/knowledge").status_code == 403

            # Admin: full knowledge pack delete allowed with fresh auth
            fastapi_app.dependency_overrides[require_user] = lambda: users[ROLE_ADMIN]
            assert client.delete("/api/knowledge").status_code == 200
        finally:
            for dep in (require_user, get_registry, get_playbook_store, get_analysis_cache, get_knowledge_store):
                fastapi_app.dependency_overrides.pop(dep, None)

    def test_health_and_frontend_logs_require_auth_while_health_live_is_public(self, monkeypatch):
        from app.config import settings
        from app.main import app as fastapi_app, get_rate_limiter

        get_rate_limiter().reset()
        monkeypatch.setattr(settings, "AUTH_MODE", "entra_oidc")
        provider = EntraOidcIdentityProvider()
        fastapi_app.dependency_overrides[get_identity_provider] = lambda: provider
        client = TestClient(fastapi_app)
        try:
            live = client.get("/api/health/live")
            assert live.status_code == 200
            assert live.json() == {"status": "ok"}

            assert client.get("/api/health").status_code == 401
            assert client.post("/api/logs/frontend", json={"level": "info", "message": "hi"}).status_code == 401
        finally:
            fastapi_app.dependency_overrides.pop(get_identity_provider, None)
