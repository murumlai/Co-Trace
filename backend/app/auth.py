"""Authentication, identity model, and 5-role RBAC authorization."""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import Depends, HTTPException, Request, status

from .config import settings
from .contracts import IdentityProvider

SHARED_WORKSPACE_ID = "shared-workspace"

ROLE_VIEWER = "viewer"
ROLE_ENGINEER = "engineer"
ROLE_STAKEHOLDER = "stakeholder"
ROLE_CURATOR = "curator"
ROLE_ADMIN = "admin"

VALID_ROLES: frozenset[str] = frozenset({
    ROLE_VIEWER,
    ROLE_ENGINEER,
    ROLE_STAKEHOLDER,
    ROLE_CURATOR,
    ROLE_ADMIN,
})
PRIVILEGED_ROLES: frozenset[str] = frozenset({ROLE_CURATOR, ROLE_ADMIN})
ROLE_PRIORITY: tuple[str, ...] = (
    ROLE_ADMIN,
    ROLE_CURATOR,
    ROLE_STAKEHOLDER,
    ROLE_ENGINEER,
    ROLE_VIEWER,
)


def _normalize_roles(roles: Iterable[str], *, is_admin: bool = False) -> tuple[str, ...]:
    cleaned = {
        str(role).strip().lower()
        for role in roles
        if str(role).strip().lower() in VALID_ROLES
    }
    if is_admin:
        cleaned.add(ROLE_ADMIN)
    return tuple(role for role in ROLE_PRIORITY if role in cleaned)


def _normalize_groups(groups: Iterable[str]) -> tuple[str, ...]:
    seen: list[str] = []
    seen_lower: set[str] = set()
    for raw in groups:
        cleaned = str(raw).strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            seen.append(cleaned)
    return tuple(seen)


@dataclass(frozen=True)
class AuthenticatedUser:
    login: str
    github_id: str = ""
    is_admin: bool = False
    name: str | None = None
    avatar_url: str | None = None
    subject_id: str = ""
    email: str | None = None
    roles: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    auth_method: str = "dev_local"
    session_id: str | None = None
    auth_time: int | None = None
    authorized_products: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        resolved_subject = (self.subject_id or self.github_id or self.login).strip()
        object.__setattr__(self, "subject_id", resolved_subject)
        object.__setattr__(self, "github_id", self.github_id or resolved_subject)
        normalized_roles = _normalize_roles(self.roles, is_admin=self.is_admin)
        object.__setattr__(self, "roles", normalized_roles)
        object.__setattr__(self, "is_admin", ROLE_ADMIN in normalized_roles)
        object.__setattr__(self, "groups", _normalize_groups(self.groups))
        object.__setattr__(
            self,
            "authorized_products",
            tuple(dict.fromkeys(str(p).strip().upper() for p in self.authorized_products if str(p).strip())),
        )

    @property
    def username(self) -> str:
        return self.login

    @property
    def primary_role(self) -> str:
        for role in ROLE_PRIORITY:
            if role in self.roles:
                return role
        return ROLE_VIEWER

    def has_role(self, role: str) -> bool:
        return role.strip().lower() in self.roles

    def has_any_role(self, *allowed_roles: str) -> bool:
        allowed = {r.strip().lower() for r in allowed_roles}
        return bool(allowed.intersection(self.roles))


class GroupRoleMapper:
    """Maps enterprise AGS/Entra group names or object IDs to canonical RBAC roles.

    Fails closed: groups not present in any configured mapping grant zero roles.
    """

    def __init__(self, role_groups: Mapping[str, Iterable[str]]) -> None:
        normalized: dict[str, frozenset[str]] = {}
        for role in ROLE_PRIORITY:
            entries = role_groups.get(role, ())
            normalized[role] = frozenset(
                self._canonical_group_key(item)
                for item in entries
                if str(item).strip()
            )
        self._role_groups = normalized

    @classmethod
    def from_settings(cls, cfg: Any = settings) -> GroupRoleMapper:
        return cls({
            ROLE_VIEWER: cfg.RBAC_GROUP_VIEWER,
            ROLE_ENGINEER: cfg.RBAC_GROUP_ENGINEER,
            ROLE_STAKEHOLDER: cfg.RBAC_GROUP_STAKEHOLDER,
            ROLE_CURATOR: cfg.RBAC_GROUP_CURATOR,
            ROLE_ADMIN: cfg.RBAC_GROUP_ADMIN,
        })

    @staticmethod
    def _canonical_group_key(group: str) -> str:
        return str(group).strip().lower()

    @classmethod
    def _candidate_keys(cls, group: str) -> tuple[str, ...]:
        full = cls._canonical_group_key(group)
        if "\\" in full:
            short = full.rsplit("\\", 1)[-1].strip()
            if short and short != full:
                return (full, short)
        return (full,) if full else ()

    def map_groups(self, groups: Iterable[str]) -> tuple[str, ...]:
        group_keys: set[str] = set()
        for raw in groups:
            group_keys.update(self._candidate_keys(raw))
        if not group_keys:
            return ()
        matched = [
            role
            for role in ROLE_PRIORITY
            if self._role_groups.get(role) and group_keys.intersection(self._role_groups[role])
        ]
        return tuple(matched)


def map_groups_to_roles(
    groups: Iterable[str],
    *,
    role_groups: Mapping[str, Iterable[str]] | None = None,
) -> tuple[str, ...]:
    """Map enterprise AGS/Entra groups to canonical RBAC roles."""
    mapper = GroupRoleMapper(role_groups) if role_groups is not None else GroupRoleMapper.from_settings()
    return mapper.map_groups(groups)


class UserRoleMapper:
    """Maps explicit user identities (``DOMAIN\\user`` or bare login) to canonical RBAC roles.

    Intended for initial pilot rollouts before AGS groups are provisioned;
    fails closed when no user matches.
    """

    def __init__(self, role_users: Mapping[str, Iterable[str]]) -> None:
        normalized: dict[str, frozenset[str]] = {}
        for role in ROLE_PRIORITY:
            entries = role_users.get(role, ())
            normalized[role] = frozenset(
                str(item).strip().lower()
                for item in entries
                if str(item).strip()
            )
        self._role_users = normalized

    @classmethod
    def from_settings(cls, cfg: Any = settings) -> UserRoleMapper:
        return cls({
            ROLE_VIEWER: cfg.RBAC_USER_VIEWER,
            ROLE_ENGINEER: cfg.RBAC_USER_ENGINEER,
            ROLE_STAKEHOLDER: cfg.RBAC_USER_STAKEHOLDER,
            ROLE_CURATOR: cfg.RBAC_USER_CURATOR,
            ROLE_ADMIN: cfg.RBAC_USER_ADMIN,
        })

    def map_user(self, raw_user: str, login: str = "") -> tuple[str, ...]:
        candidates: set[str] = set()
        if raw_user.strip():
            candidates.add(raw_user.strip().lower())
        if login.strip():
            candidates.add(login.strip().lower())
        if not candidates:
            return ()
        return tuple(
            role
            for role in ROLE_PRIORITY
            if self._role_users.get(role) and candidates.intersection(self._role_users[role])
        )


def resolve_authorized_products(
    groups: Iterable[str],
    login: str = "",
    *,
    scope_spec: str | None = None,
    extra_products: Iterable[str] = (),
) -> tuple[str, ...]:
    """Resolve authorized product codes for Stakeholder cross-user scoping."""
    raw = settings.RBAC_STAKEHOLDER_PRODUCT_SCOPES if scope_spec is None else scope_spec
    identities: set[str] = set()
    if login.strip():
        identities.add(login.strip().lower())
    for grp in groups:
        identities.update(GroupRoleMapper._candidate_keys(grp))

    products: list[str] = []
    seen: set[str] = set()
    for item in extra_products:
        code = str(item).strip().upper()
        if code and code not in seen:
            seen.add(code)
            products.append(code)

    for clause in (raw or "").split(";"):
        clause = clause.strip()
        if "=" not in clause:
            continue
        key, vals = clause.split("=", 1)
        if key.strip().lower() not in identities:
            continue
        for prod in vals.split(","):
            code = prod.strip().upper()
            if code and code not in seen:
                seen.add(code)
                products.append(code)
    return tuple(products)


MAX_PRIVILEGED_SESSION_TTL_S = 28800  # 8 hours


def effective_session_ttl(roles: Iterable[str]) -> int:
    """Return session TTL in seconds, capping privileged sessions at <= 8 hours."""
    role_set = {str(r).strip().lower() for r in roles}
    if PRIVILEGED_ROLES.intersection(role_set):
        return max(1, min(settings.SESSION_TTL_S, settings.ADMIN_SESSION_TTL_S, MAX_PRIVILEGED_SESSION_TTL_S))
    return max(1, settings.SESSION_TTL_S)


class SessionLifecycleStore:
    """Persistent server-side session revocation denylist, idle tracker, and role-downgrade guard."""

    def __init__(
        self,
        path: str | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._explicit_path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._revoked: dict[str, float] = {}
        self._last_seen: dict[str, float] = {}
        self._role_fingerprints: dict[str, tuple[str, ...]] = {}

    def _path(self) -> str:
        return self._explicit_path or settings.SESSION_REVOCATION_FILE

    def _ensure_loaded_locked(self) -> None:
        target = self._path()
        if self._loaded_path == target:
            return
        self._loaded_path = target
        self._revoked = {}
        self._last_seen = {}
        self._role_fingerprints = {}
        if not target or not os.path.isfile(target):
            return
        try:
            with open(target, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            raw_revoked = data.get("revoked")
            if isinstance(raw_revoked, dict):
                for jti, exp in raw_revoked.items():
                    if isinstance(jti, str) and isinstance(exp, (int, float)):
                        self._revoked[jti] = float(exp)

    def _prune_locked(self, now: float) -> None:
        expired = [jti for jti, exp in self._revoked.items() if exp <= now]
        for jti in expired:
            self._revoked.pop(jti, None)
        stale_idle = [
            jti for jti, seen in self._last_seen.items()
            if now - seen > max(settings.SESSION_IDLE_TIMEOUT_S * 4, MAX_PRIVILEGED_SESSION_TTL_S)
        ]
        for jti in stale_idle:
            self._last_seen.pop(jti, None)
            self._role_fingerprints.pop(jti, None)

    def _persist_locked(self) -> None:
        target = self._path()
        if not target:
            return
        parent = os.path.dirname(target) or "."
        os.makedirs(parent, exist_ok=True)
        payload = {"revoked": self._revoked}
        fd, tmp_path = tempfile.mkstemp(prefix=".revoked_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"))
            os.replace(tmp_path, target)
        except OSError:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def revoke(self, jti: str, *, exp: float | None = None) -> None:
        clean = (jti or "").strip()
        if not clean:
            return
        now = self._clock()
        until = float(exp) if exp is not None and exp > now else now + MAX_PRIVILEGED_SESSION_TTL_S
        with self._lock:
            self._ensure_loaded_locked()
            self._prune_locked(now)
            self._revoked[clean] = until
            self._last_seen.pop(clean, None)
            self._role_fingerprints.pop(clean, None)
            self._persist_locked()

    def is_revoked(self, jti: str) -> bool:
        clean = (jti or "").strip()
        if not clean:
            return False
        now = self._clock()
        with self._lock:
            self._ensure_loaded_locked()
            exp = self._revoked.get(clean)
            if exp is None:
                return False
            if exp <= now:
                self._revoked.pop(clean, None)
                return False
            return True

    def touch_and_validate(
        self,
        jti: str,
        *,
        roles: Iterable[str] = (),
        exp: float | None = None,
        idle_timeout_s: float | None = None,
    ) -> bool:
        """Validate revocation, idle timeout, and role stability; update last-seen time.

        Returns ``False`` (and revokes the ``jti``) on idle expiry or role downgrade.
        """
        clean = (jti or "").strip()
        if not clean:
            return True
        now = self._clock()
        timeout = float(settings.SESSION_IDLE_TIMEOUT_S if idle_timeout_s is None else idle_timeout_s)
        role_tuple = tuple(sorted({str(r).strip().lower() for r in roles if str(r).strip()}))
        with self._lock:
            self._ensure_loaded_locked()
            existing_revoked = self._revoked.get(clean)
            if existing_revoked is not None and existing_revoked > now:
                return False

            last_seen = self._last_seen.get(clean)
            if last_seen is not None and timeout > 0 and (now - last_seen) > timeout:
                self._revoked[clean] = float(exp) if exp and exp > now else now + MAX_PRIVILEGED_SESSION_TTL_S
                self._last_seen.pop(clean, None)
                self._role_fingerprints.pop(clean, None)
                self._persist_locked()
                return False

            prev_roles = self._role_fingerprints.get(clean)
            if prev_roles is not None and role_tuple and set(role_tuple) != set(prev_roles):
                self._revoked[clean] = float(exp) if exp and exp > now else now + MAX_PRIVILEGED_SESSION_TTL_S
                self._last_seen.pop(clean, None)
                self._role_fingerprints.pop(clean, None)
                self._persist_locked()
                return False

            self._last_seen[clean] = now
            if role_tuple:
                self._role_fingerprints[clean] = role_tuple
            return True

    def revoke_on_role_downgrade(
        self,
        jti: str,
        current_roles: Iterable[str],
        *,
        exp: float | None = None,
    ) -> bool:
        """Revoke ``jti`` if any previously granted role is no longer present in ``current_roles``."""
        clean = (jti or "").strip()
        if not clean:
            return False
        new_set = {str(r).strip().lower() for r in current_roles if str(r).strip()}
        with self._lock:
            self._ensure_loaded_locked()
            prev = self._role_fingerprints.get(clean)
            if prev is None:
                return False
            if not set(prev).issubset(new_set):
                now = self._clock()
                self._revoked[clean] = float(exp) if exp and exp > now else now + MAX_PRIVILEGED_SESSION_TTL_S
                self._last_seen.pop(clean, None)
                self._role_fingerprints.pop(clean, None)
                self._persist_locked()
                return True
            return False

    def reset(self) -> None:
        with self._lock:
            self._loaded_path = None
            self._revoked.clear()
            self._last_seen.clear()
            self._role_fingerprints.clear()


_session_store = SessionLifecycleStore()


def get_session_store() -> SessionLifecycleStore:
    return _session_store


def set_session_store(store: SessionLifecycleStore) -> None:
    global _session_store
    _session_store = store


class WorkspaceAuth:
    def create_session_token(self, user: AuthenticatedUser, auth_method: str = "admin_shared") -> str:
        now = int(time.time())
        ttl = effective_session_ttl(user.roles)
        jti = user.session_id or uuid.uuid4().hex
        payload = {
            "sub": user.subject_id,
            "login": user.login,
            "email": user.email,
            "name": user.name,
            "avatar_url": user.avatar_url,
            "is_admin": user.is_admin,
            "roles": list(user.roles),
            "groups": list(user.groups),
            "amr": auth_method,
            "jti": jti,
            "iat": now,
            "auth_time": user.auth_time or now,
            "exp": now + ttl,
        }
        return jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")

    def authenticate_admin(self, username: str, password: str) -> AuthenticatedUser:
        if settings.ENVIRONMENT == "production" or settings.AUTH_MODE != "dev_local":
            raise HTTPException(
                status.HTTP_410_GONE,
                "Local shared-password admin login is retired. Sign in with enterprise SSO.",
            )
        if not settings.ADMIN_PASSWORD:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Local admin login is not configured")
        if len(settings.JWT_SECRET.encode("utf-8")) < 32:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Admin session signing is not securely configured")
        expected_user = settings.ADMIN_USERNAME or "admin"
        user_ok = secrets.compare_digest(username or "", expected_user)
        pass_ok = secrets.compare_digest(password or "", settings.ADMIN_PASSWORD)
        if not (user_ok and pass_ok):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid admin credentials")
        return AuthenticatedUser(
            login=expected_user,
            github_id=SHARED_WORKSPACE_ID,
            subject_id=SHARED_WORKSPACE_ID,
            is_admin=True,
            roles=(ROLE_ADMIN, ROLE_CURATOR, ROLE_STAKEHOLDER, ROLE_ENGINEER, ROLE_VIEWER),
            auth_method="admin_shared",
            session_id=uuid.uuid4().hex,
            name="Administrator",
            auth_time=int(time.time()),
        )


_auth = WorkspaceAuth()
_provider_override: IdentityProvider | None = None
_providers_by_mode: dict[str, IdentityProvider] = {}


def get_auth() -> WorkspaceAuth:
    return _auth


def set_identity_provider(provider: IdentityProvider | None) -> None:
    """Override the active identity provider (useful for testing or custom composition)."""
    global _provider_override
    _provider_override = provider


def get_identity_provider() -> IdentityProvider:
    """Return the active ``IdentityProvider`` for ``settings.AUTH_MODE``."""
    if _provider_override is not None:
        return _provider_override
    mode = (settings.AUTH_MODE or "entra_oidc").strip().lower()
    cached = _providers_by_mode.get(mode)
    if cached is not None:
        return cached
    from .auth_providers import (  # noqa: PLC0415
        DevLocalIdentityProvider,
        EntraOidcIdentityProvider,
        IisHeaderIdentityProvider,
    )

    if mode == "iis_headers":
        provider: IdentityProvider = IisHeaderIdentityProvider()
    elif mode == "entra_oidc":
        provider = EntraOidcIdentityProvider()
    elif mode == "dev_local":
        provider = DevLocalIdentityProvider()
    else:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Unsupported AUTH_MODE: {mode!r}",
        )
    _providers_by_mode[mode] = provider
    return provider


def require_user(
    request: Request,
    provider: IdentityProvider = Depends(get_identity_provider),
) -> AuthenticatedUser:
    user = provider.authenticate(request)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    return user


def require_roles(*allowed_roles: str) -> Callable[..., AuthenticatedUser]:
    """Return a FastAPI dependency that enforces membership in at least one canonical role."""
    normalized = tuple(r.strip().lower() for r in allowed_roles if r.strip())
    if not normalized:
        raise ValueError("require_roles() requires at least one canonical role")
    invalid = set(normalized) - VALID_ROLES
    if invalid:
        raise ValueError(f"Unknown RBAC role(s): {', '.join(sorted(invalid))}")

    def _dependency(user: AuthenticatedUser = Depends(require_user)) -> AuthenticatedUser:
        if not user.has_any_role(*normalized):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Insufficient permissions; required role: {', '.join(normalized)}",
            )
        return user

    return _dependency


def require_admin(user: AuthenticatedUser = Depends(require_roles(ROLE_ADMIN))) -> AuthenticatedUser:
    return user


def require_recent_auth(
    *allowed_roles: str,
    max_age_s: int | None = None,
) -> Callable[..., AuthenticatedUser]:
    """Step-up dependency requiring allowed role(s) AND recent authentication."""
    role_dep = require_roles(*allowed_roles) if allowed_roles else require_user

    def _dependency(user: AuthenticatedUser = Depends(role_dep)) -> AuthenticatedUser:
        limit = settings.STEP_UP_MAX_AGE_S if max_age_s is None else max_age_s
        now = int(time.time())
        if user.auth_time is None or (now - int(user.auth_time)) > limit:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "Recent authentication (step-up) is required for this destructive action",
            )
        return user

    return _dependency
