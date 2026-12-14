"""Pluggable enterprise SSO identity providers (IIS Windows Auth, Entra ID OIDC, Dev Local).

Each provider implements the narrow ``IdentityProvider`` contract in
``contracts.py`` so callers depend only on the abstraction and deployment
selects the active adapter via ``AUTH_MODE``.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
import ssl
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import HTTPException, Request, status
from jwt import InvalidTokenError, PyJWKSet

from .ad_group_resolver import AdGroupResolver, WindowsAdGroupResolver
from .auth import (
    AuthenticatedUser,
    GroupRoleMapper,
    PRIVILEGED_ROLES,
    ROLE_ADMIN,
    ROLE_CURATOR,
    ROLE_ENGINEER,
    ROLE_STAKEHOLDER,
    ROLE_PRIORITY,
    ROLE_VIEWER,
    SHARED_WORKSPACE_ID,
    SessionLifecycleStore,
    UserRoleMapper,
    VALID_ROLES,
    effective_session_ttl,
    get_session_store,
    resolve_authorized_products,
)
from .config import settings

log = logging.getLogger("cotrace.auth.providers")

_GROUP_SPLIT_RE = re.compile(r"[;,]+")
_OIDC_ALLOWED_ALGS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512")
_MFA_AMR_VALUES = frozenset({
    "mfa",
    "hwk",
    "fido",
    "otp",
    "rsa",
    "ngcmfa",
    "smartcard",
    "sms",
    "tel",
    "swk",
})
_OIDC_TX_TTL_S = 300
_JWKS_CACHE_TTL_S = 300.0


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _sanitize_return_to(raw: str | None) -> str:
    candidate = (raw or "/").strip()
    if not candidate.startswith("/") or candidate.startswith("//") or "\\" in candidate:
        return "/"
    return candidate


def _oidc_ssl_context() -> ssl.SSLContext:
    """Build TLS context honoring enterprise OS store or certifi plus optional CA bundle."""
    if settings.COPILOT_TLS_TRUST == "certifi":
        import certifi  # noqa: PLC0415

        context = ssl.create_default_context(cafile=certifi.where())
    else:
        # On Windows, stdlib default context loads the OS certificate store (enterprise roots).
        context = ssl.create_default_context()
    if settings.COPILOT_CA_BUNDLE:
        context.load_verify_locations(cafile=settings.COPILOT_CA_BUNDLE)
    return context


def _build_oidc_http_client() -> httpx.Client:
    return httpx.Client(
        proxy=settings.COPILOT_PROXY or None,
        verify=_oidc_ssl_context(),
        trust_env=False,
        follow_redirects=False,
        timeout=15.0,
    )


def _extract_app_roles(raw_roles: Any) -> tuple[str, ...]:
    """Extract canonical RBAC roles from Microsoft Entra ID ``roles`` (App Roles) claim."""
    if not isinstance(raw_roles, list):
        return ()
    matched: set[str] = set()
    for item in raw_roles:
        token = str(item or "").strip().lower()
        for prefix in ("cotrace.", "cotrace_", "cotrace-"):
            if token.startswith(prefix):
                token = token[len(prefix):]
                break
        if token in VALID_ROLES:
            matched.add(token)
    return tuple(role for role in ROLE_PRIORITY if role in matched)


def _extract_login(raw_user: str) -> str:
    cleaned = raw_user.strip()
    if "\\" in cleaned:
        return cleaned.rsplit("\\", 1)[-1].strip() or cleaned
    if "@" in cleaned:
        return cleaned.split("@", 1)[0].strip() or cleaned
    return cleaned


class DevLocalIdentityProvider:
    """Local development provider (strictly forbidden when ENVIRONMENT=production)."""

    def __init__(self, *, session_store: SessionLifecycleStore | None = None) -> None:
        self._session_store = session_store

    @property
    def mode(self) -> str:
        return "dev_local"

    def _store(self) -> SessionLifecycleStore:
        return self._session_store if self._session_store is not None else get_session_store()

    def authenticate(self, request: Request) -> AuthenticatedUser | None:
        session = request.cookies.get(settings.SESSION_COOKIE_NAME)
        if session and settings.ADMIN_PASSWORD and len(settings.JWT_SECRET.encode("utf-8")) >= 32:
            try:
                payload = jwt.decode(
                    session,
                    settings.JWT_SECRET,
                    algorithms=["HS256"],
                    options={"require": ["exp", "sub", "login", "amr", "is_admin"]},
                )
                if (
                    payload.get("amr") == "admin_shared"
                    and payload.get("sub") == SHARED_WORKSPACE_ID
                    and payload.get("login") == (settings.ADMIN_USERNAME or "admin")
                    and payload.get("is_admin") is True
                ):
                    roles = (ROLE_ADMIN, ROLE_CURATOR, ROLE_STAKEHOLDER, ROLE_ENGINEER, ROLE_VIEWER)
                    jti = payload.get("jti")
                    if jti and not self._store().touch_and_validate(
                        str(jti),
                        roles=roles,
                        exp=payload.get("exp"),
                    ):
                        # Revoked or idle-expired admin session drops elevation.
                        pass
                    else:
                        return AuthenticatedUser(
                            login=settings.ADMIN_USERNAME or "admin",
                            github_id=SHARED_WORKSPACE_ID,
                            subject_id=SHARED_WORKSPACE_ID,
                            is_admin=True,
                            roles=roles,
                            auth_method="admin_shared",
                            session_id=str(jti) if jti else None,
                            auth_time=payload.get("auth_time") or payload.get("iat"),
                            name="Administrator",
                        )
            except InvalidTokenError:
                pass
        return AuthenticatedUser(
            login=SHARED_WORKSPACE_ID,
            github_id=SHARED_WORKSPACE_ID,
            subject_id=SHARED_WORKSPACE_ID,
            roles=(ROLE_ENGINEER, ROLE_STAKEHOLDER, ROLE_VIEWER),
            auth_method="dev_local",
            name="Shared workspace",
        )


class IisHeaderIdentityProvider:
    """Trusted reverse-proxy adapter for IIS Windows Integrated Authentication.

    Requires BOTH:
    1. A loopback / explicitly allowlisted reverse-proxy peer IP, AND
    2. A matching shared secret header (constant-time comparison).

    Spoofed identity headers from untrusted peers or without the proxy secret
    are rejected with HTTP 401.
    """

    def __init__(
        self,
        *,
        shared_secret: str | None = None,
        secret_header: str | None = None,
        trusted_proxy_ips: tuple[str, ...] | list[str] | None = None,
        user_header: str | None = None,
        groups_header: str | None = None,
        email_header: str | None = None,
        name_header: str | None = None,
        role_mapper: GroupRoleMapper | None = None,
        user_role_mapper: UserRoleMapper | None = None,
        ad_group_resolver: AdGroupResolver | None = None,
    ) -> None:
        self._shared_secret = shared_secret
        self._secret_header = secret_header
        self._trusted_proxy_ips = tuple(trusted_proxy_ips) if trusted_proxy_ips is not None else None
        self._user_header = user_header
        self._groups_header = groups_header
        self._email_header = email_header
        self._name_header = name_header
        self._role_mapper = role_mapper
        self._user_role_mapper = user_role_mapper
        self._ad_group_resolver = ad_group_resolver or WindowsAdGroupResolver()

    @property
    def mode(self) -> str:
        return "iis_headers"

    def _effective_secret(self) -> str:
        return settings.IIS_PROXY_SHARED_SECRET if self._shared_secret is None else self._shared_secret

    def _effective_secret_header(self) -> str:
        return self._secret_header or settings.IIS_PROXY_SECRET_HEADER

    def _effective_trusted_ips(self) -> set[str]:
        raw = settings.IIS_TRUSTED_PROXY_IPS if self._trusted_proxy_ips is None else self._trusted_proxy_ips
        return {ip.strip() for ip in raw if ip.strip()}

    def _effective_mapper(self) -> GroupRoleMapper:
        return self._role_mapper if self._role_mapper is not None else GroupRoleMapper.from_settings()

    def _effective_user_mapper(self) -> UserRoleMapper:
        return self._user_role_mapper if self._user_role_mapper is not None else UserRoleMapper.from_settings()

    def authenticate(self, request: Request) -> AuthenticatedUser | None:
        expected_secret = self._effective_secret()
        if len(expected_secret.encode("utf-8")) < 16:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "IIS trusted-header authentication is not securely configured",
            )

        peer_ip = (request.client.host if request.client else "").strip()
        if peer_ip not in self._effective_trusted_ips():
            log.warning("Rejected IIS auth headers from untrusted peer IP: %s", peer_ip or "unknown")
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Untrusted reverse-proxy peer")

        supplied_secret = (request.headers.get(self._effective_secret_header()) or "").strip()
        if not supplied_secret or not secrets.compare_digest(supplied_secret, expected_secret):
            log.warning("Rejected IIS auth request with missing or invalid proxy secret from %s", peer_ip)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid reverse-proxy secret")

        user_hdr = self._user_header or settings.IIS_USER_HEADER
        groups_hdr = self._groups_header or settings.IIS_GROUPS_HEADER
        email_hdr = self._email_header or settings.IIS_EMAIL_HEADER
        name_hdr = self._name_header or settings.IIS_NAME_HEADER

        raw_user = (request.headers.get(user_hdr) or "").strip()
        if not raw_user:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing authenticated user header")

        login = _extract_login(raw_user)
        raw_groups = (request.headers.get(groups_hdr) or "").strip()
        groups = tuple(g.strip() for g in _GROUP_SPLIT_RE.split(raw_groups) if g.strip())
        if not groups and settings.IIS_RESOLVE_AD_GROUPS:
            groups = self._ad_group_resolver.resolve_groups(raw_user)

        combined_roles = set(self._effective_mapper().map_groups(groups)) | set(
            self._effective_user_mapper().map_user(raw_user, login)
        )
        roles = tuple(role for role in ROLE_PRIORITY if role in combined_roles)
        if not roles:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Authenticated user is not assigned to any authorized Co-Trace RBAC group",
            )

        email = (request.headers.get(email_hdr) or "").strip() or (raw_user if "@" in raw_user else None)
        display_name = (request.headers.get(name_hdr) or "").strip() or login
        subject_id = f"iis:{raw_user.lower()}"
        raw_products = (request.headers.get(settings.IIS_PRODUCTS_HEADER) or "").strip()
        header_products = [p.strip() for p in _GROUP_SPLIT_RE.split(raw_products) if p.strip()]
        authorized_products = resolve_authorized_products(groups, login, extra_products=header_products)
        now = int(time.time())

        return AuthenticatedUser(
            login=login,
            subject_id=subject_id,
            github_id=subject_id,
            email=email,
            name=display_name,
            roles=roles,
            groups=groups,
            auth_method="iis_headers",
            session_id=None,
            auth_time=now,
            authorized_products=authorized_products,
        )


JwksFetcher = Callable[[str], dict[str, Any]]
TokenExchanger = Callable[[str, dict[str, str]], dict[str, Any]]


class EntraOidcIdentityProvider:
    """Microsoft Entra ID OIDC Authorization Code + PKCE identity provider.

    Validates ID token signatures via JWKS, enforces issuer/audience/nonce,
    checks MFA ``amr`` claims for privileged roles (``admin``, ``curator``),
    and issues signed ``HttpOnly``/``Secure``/``SameSite=Lax`` session cookies.
    """

    def __init__(
        self,
        *,
        role_mapper: GroupRoleMapper | None = None,
        jwks_fetcher: JwksFetcher | None = None,
        token_exchanger: TokenExchanger | None = None,
        session_store: SessionLifecycleStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._role_mapper = role_mapper
        self._jwks_fetcher = jwks_fetcher
        self._token_exchanger = token_exchanger
        self._session_store = session_store
        self._clock = clock
        self._jwks_lock = threading.Lock()
        self._jwks_cache: tuple[str, dict[str, Any], float] | None = None

    def _store(self) -> SessionLifecycleStore:
        return self._session_store if self._session_store is not None else get_session_store()

    @property
    def mode(self) -> str:
        return "entra_oidc"

    def _effective_mapper(self) -> GroupRoleMapper:
        return self._role_mapper if self._role_mapper is not None else GroupRoleMapper.from_settings()

    def _issuer(self) -> str:
        if settings.ENTRA_ISSUER:
            return settings.ENTRA_ISSUER
        if settings.ENTRA_TENANT_ID:
            return f"https://login.microsoftonline.com/{settings.ENTRA_TENANT_ID}/v2.0"
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Entra OIDC issuer is not configured")

    def _authorize_url(self) -> str:
        if settings.ENTRA_AUTHORIZE_URL:
            return settings.ENTRA_AUTHORIZE_URL
        if settings.ENTRA_TENANT_ID:
            return f"https://login.microsoftonline.com/{settings.ENTRA_TENANT_ID}/oauth2/v2.0/authorize"
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Entra OIDC authorize URL is not configured")

    def _token_url(self) -> str:
        if settings.ENTRA_TOKEN_URL:
            return settings.ENTRA_TOKEN_URL
        if settings.ENTRA_TENANT_ID:
            return f"https://login.microsoftonline.com/{settings.ENTRA_TENANT_ID}/oauth2/v2.0/token"
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Entra OIDC token URL is not configured")

    def _jwks_url(self) -> str:
        if settings.ENTRA_JWKS_URL:
            return settings.ENTRA_JWKS_URL
        if settings.ENTRA_TENANT_ID:
            return f"https://login.microsoftonline.com/{settings.ENTRA_TENANT_ID}/discovery/v2.0/keys"
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Entra OIDC JWKS URL is not configured")

    def _require_signing_secret(self) -> str:
        if len((settings.JWT_SECRET or "").encode("utf-8")) < 32:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Session signing key is not securely configured")
        return settings.JWT_SECRET

    def is_configured(self) -> bool:
        """True when Entra OIDC has enough config to start a browser login redirect."""
        if not settings.ENTRA_CLIENT_ID or not settings.ENTRA_REDIRECT_URI:
            return False
        if len((settings.JWT_SECRET or "").encode("utf-8")) < 32:
            return False
        has_explicit = all((
            settings.ENTRA_ISSUER,
            settings.ENTRA_AUTHORIZE_URL,
            settings.ENTRA_TOKEN_URL,
            settings.ENTRA_JWKS_URL,
        ))
        return bool(settings.ENTRA_TENANT_ID or has_explicit)

    def build_login_redirect(self, return_to: str | None = None) -> tuple[str, str]:
        """Create PKCE challenge, signed transaction cookie, and Entra authorize URL."""
        if not settings.ENTRA_CLIENT_ID or not settings.ENTRA_REDIRECT_URI:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Entra OIDC client configuration is incomplete")
        signing_secret = self._require_signing_secret()
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(48)
        code_challenge = _b64url(hashlib.sha256(code_verifier.encode("ascii")).digest())
        safe_return = _sanitize_return_to(return_to)

        now = int(self._clock())
        tx_token = jwt.encode(
            {
                "state": state,
                "nonce": nonce,
                "verifier": code_verifier,
                "return_to": safe_return,
                "purpose": "oidc_tx",
                "iat": now,
                "exp": now + _OIDC_TX_TTL_S,
            },
            signing_secret,
            algorithm="HS256",
        )
        params = urlencode({
            "client_id": settings.ENTRA_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": settings.ENTRA_REDIRECT_URI,
            "response_mode": "query",
            "scope": settings.ENTRA_SCOPES,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        })
        return f"{self._authorize_url()}?{params}", tx_token

    def _fetch_jwks(self, jwks_url: str, *, force_refresh: bool = False) -> dict[str, Any]:
        now = self._clock()
        with self._jwks_lock:
            if (
                not force_refresh
                and self._jwks_cache is not None
                and self._jwks_cache[0] == jwks_url
                and now < self._jwks_cache[2]
            ):
                return self._jwks_cache[1]
        if self._jwks_fetcher is not None:
            data = self._jwks_fetcher(jwks_url)
        else:
            try:
                with _build_oidc_http_client() as client:
                    resp = client.get(jwks_url, headers={"Accept": "application/json"})
                    if resp.status_code != 200:
                        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Failed to fetch OIDC JWKS")
                    data = resp.json()
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Failed to fetch OIDC JWKS") from exc
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Invalid OIDC JWKS document")
        with self._jwks_lock:
            self._jwks_cache = (jwks_url, data, now + _JWKS_CACHE_TTL_S)
        return data

    def _exchange_code(self, token_url: str, form_data: dict[str, str]) -> dict[str, Any]:
        if self._token_exchanger is not None:
            return self._token_exchanger(token_url, form_data)
        try:
            with _build_oidc_http_client() as client:
                resp = client.post(token_url, data=form_data, headers={"Accept": "application/json"})
                if resp.status_code != 200:
                    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "OIDC authorization code exchange failed")
                data = resp.json()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "OIDC token endpoint request failed") from exc
        if not isinstance(data, dict):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid OIDC token response")
        return data

    def _verify_id_token(self, id_token: str, expected_nonce: str) -> dict[str, Any]:
        try:
            unverified_header = jwt.get_unverified_header(id_token)
        except InvalidTokenError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Malformed OIDC ID token") from exc

        alg = unverified_header.get("alg")
        if alg not in _OIDC_ALLOWED_ALGS:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unsupported OIDC ID token algorithm")
        kid = unverified_header.get("kid")

        jwks_url = self._jwks_url()
        signing_key = self._resolve_jwk(jwks_url, kid, force_refresh=False)
        if signing_key is None:
            signing_key = self._resolve_jwk(jwks_url, kid, force_refresh=True)
        if signing_key is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown OIDC signing key")

        try:
            claims = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=list(_OIDC_ALLOWED_ALGS),
                audience=settings.ENTRA_CLIENT_ID,
                issuer=self._issuer(),
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except InvalidTokenError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid OIDC ID token signature or claims") from exc

        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not secrets.compare_digest(token_nonce, expected_nonce):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "OIDC nonce mismatch")
        return claims

    def _resolve_jwk(self, jwks_url: str, kid: str | None, *, force_refresh: bool) -> Any | None:
        jwks_data = self._fetch_jwks(jwks_url, force_refresh=force_refresh)
        jwk_set = PyJWKSet.from_dict(jwks_data)
        for key in jwk_set.keys:
            if kid and key.key_id == kid:
                return key
        if not kid and len(jwk_set.keys) == 1:
            return jwk_set.keys[0]
        return None

    def handle_callback(
        self,
        *,
        code: str,
        state: str,
        tx_cookie: str | None,
    ) -> tuple[AuthenticatedUser, str, str]:
        """Verify state/PKCE, exchange code, validate ID token + MFA, and issue session JWT."""
        if not code or not state or not tx_cookie:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing OIDC callback state or code")
        signing_secret = self._require_signing_secret()
        try:
            tx = jwt.decode(
                tx_cookie,
                signing_secret,
                algorithms=["HS256"],
                options={"require": ["exp", "state", "nonce", "verifier", "purpose"]},
            )
        except InvalidTokenError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired OIDC transaction") from exc

        if tx.get("purpose") != "oidc_tx" or not secrets.compare_digest(str(tx.get("state", "")), state):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "OIDC state mismatch")

        form: dict[str, str] = {
            "grant_type": "authorization_code",
            "client_id": settings.ENTRA_CLIENT_ID,
            "code": code,
            "redirect_uri": settings.ENTRA_REDIRECT_URI,
            "code_verifier": str(tx["verifier"]),
        }
        if settings.ENTRA_CLIENT_SECRET:
            form["client_secret"] = settings.ENTRA_CLIENT_SECRET

        token_response = self._exchange_code(self._token_url(), form)
        id_token = token_response.get("id_token")
        if not isinstance(id_token, str) or not id_token.strip():
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "OIDC response missing id_token")

        claims = self._verify_id_token(id_token, str(tx["nonce"]))
        raw_groups = claims.get("groups") or []
        if not isinstance(raw_groups, list):
            raw_groups = []
        groups = tuple(str(g).strip() for g in raw_groups if str(g).strip())
        group_roles = set(self._effective_mapper().map_groups(groups))
        app_roles = set(_extract_app_roles(claims.get("roles")))
        combined_roles = group_roles | app_roles
        roles = tuple(role for role in ROLE_PRIORITY if role in combined_roles)
        if not roles:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Authenticated user is not assigned to any authorized Co-Trace RBAC role or group",
            )

        raw_amr = claims.get("amr") or []
        amr_values = {str(v).strip().lower() for v in raw_amr} if isinstance(raw_amr, list) else set()
        if (
            settings.ENTRA_REQUIRE_MFA_FOR_PRIVILEGED
            and PRIVILEGED_ROLES.intersection(roles)
            and not _MFA_AMR_VALUES.intersection(amr_values)
        ):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Multi-factor authentication (MFA) is required for privileged roles",
            )

        subject_id = str(claims.get("oid") or claims["sub"]).strip()
        email_raw = claims.get("email") or claims.get("preferred_username") or claims.get("upn")
        email = str(email_raw).strip() if isinstance(email_raw, str) and "@" in email_raw else None
        login_source = str(claims.get("preferred_username") or claims.get("upn") or email or subject_id)
        login = _extract_login(login_source)
        display_name = str(claims.get("name") or login).strip()
        now = int(self._clock())
        raw_auth_time = claims.get("auth_time")
        auth_time = int(raw_auth_time) if isinstance(raw_auth_time, (int, float)) else now
        session_id = uuid.uuid4().hex

        authorized_products = resolve_authorized_products(groups, login)

        user = AuthenticatedUser(
            login=login,
            subject_id=subject_id,
            github_id=subject_id,
            email=email,
            name=display_name,
            roles=roles,
            groups=groups,
            auth_method="entra_oidc",
            session_id=session_id,
            auth_time=auth_time,
            authorized_products=authorized_products,
        )
        session_token = self.issue_session_token(user)
        return user, session_token, _sanitize_return_to(tx.get("return_to"))

    def issue_session_token(self, user: AuthenticatedUser) -> str:
        signing_secret = self._require_signing_secret()
        now = int(self._clock())
        ttl = effective_session_ttl(user.roles)
        jti = user.session_id or uuid.uuid4().hex
        payload = {
            "sub": user.subject_id,
            "login": user.login,
            "email": user.email,
            "name": user.name,
            "roles": list(user.roles),
            "groups": list(user.groups),
            "products": list(user.authorized_products),
            "is_admin": user.is_admin,
            "amr": "entra_oidc",
            "jti": jti,
            "iat": now,
            "auth_time": user.auth_time or now,
            "exp": now + ttl,
        }
        return jwt.encode(payload, signing_secret, algorithm="HS256")

    def authenticate(self, request: Request) -> AuthenticatedUser | None:
        token = request.cookies.get(settings.SESSION_COOKIE_NAME)
        if not token:
            return None
        signing_secret = self._require_signing_secret()
        try:
            payload = jwt.decode(
                token,
                signing_secret,
                algorithms=["HS256"],
                options={"require": ["exp", "sub", "login", "amr", "jti", "roles"]},
            )
        except InvalidTokenError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired session") from exc

        if payload.get("amr") != "entra_oidc":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unsupported session authentication method")

        raw_roles = payload.get("roles")
        roles = tuple(str(r) for r in raw_roles) if isinstance(raw_roles, list) else ()
        raw_groups = payload.get("groups")
        groups = tuple(str(g) for g in raw_groups) if isinstance(raw_groups, list) else ()
        if not roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Session has no authorized roles")

        jti = str(payload["jti"])
        if not self._store().touch_and_validate(jti, roles=roles, exp=payload.get("exp")):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session has been revoked or timed out")

        raw_products = payload.get("products")
        token_products = tuple(str(p) for p in raw_products) if isinstance(raw_products, list) else ()
        authorized_products = resolve_authorized_products(
            groups,
            str(payload["login"]),
            extra_products=token_products,
        )

        return AuthenticatedUser(
            login=str(payload["login"]),
            subject_id=str(payload["sub"]),
            github_id=str(payload["sub"]),
            email=payload.get("email"),
            name=payload.get("name"),
            roles=roles,
            groups=groups,
            auth_method="entra_oidc",
            session_id=jti,
            auth_time=payload.get("auth_time") or payload.get("iat"),
            authorized_products=authorized_products,
        )
