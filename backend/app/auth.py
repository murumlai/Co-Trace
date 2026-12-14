"""Authentication, identity model, and 5-role RBAC authorization."""
from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import Cookie, Depends, HTTPException, status
from jwt import InvalidTokenError

from .config import settings

SHARED_WORKSPACE_ID = "shared-workspace"

ROLE_VIEWER = "viewer"
ROLE_ENGINEER = "engineer"
ROLE_MANAGER = "manager"
ROLE_CURATOR = "curator"
ROLE_ADMIN = "admin"

VALID_ROLES: frozenset[str] = frozenset({
    ROLE_VIEWER,
    ROLE_ENGINEER,
    ROLE_MANAGER,
    ROLE_CURATOR,
    ROLE_ADMIN,
})
PRIVILEGED_ROLES: frozenset[str] = frozenset({ROLE_CURATOR, ROLE_ADMIN})
ROLE_PRIORITY: tuple[str, ...] = (
    ROLE_ADMIN,
    ROLE_CURATOR,
    ROLE_MANAGER,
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
            ROLE_MANAGER: cfg.RBAC_GROUP_MANAGER,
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


class WorkspaceAuth:
    def create_session_token(self, user: AuthenticatedUser, auth_method: str = "admin_shared") -> str:
        now = int(time.time())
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
            "iat": now,
            "auth_time": user.auth_time or now,
            "exp": now + settings.SESSION_TTL_S,
        }
        if user.session_id:
            payload["jti"] = user.session_id
        return jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")

    def authenticate_admin(self, username: str, password: str) -> AuthenticatedUser:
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
            roles=(ROLE_ADMIN, ROLE_CURATOR, ROLE_MANAGER, ROLE_ENGINEER, ROLE_VIEWER),
            auth_method="admin_shared",
            name="Administrator",
            auth_time=int(time.time()),
        )


_auth = WorkspaceAuth()


def get_auth() -> WorkspaceAuth:
    return _auth


def require_user(session: str | None = Cookie(default=None, alias=settings.SESSION_COOKIE_NAME)) -> AuthenticatedUser:
    if session and settings.ADMIN_PASSWORD and len(settings.JWT_SECRET.encode("utf-8")) >= 32:
        try:
            payload = jwt.decode(
                session, settings.JWT_SECRET, algorithms=["HS256"],
                options={"require": ["exp", "sub", "login", "amr", "is_admin"]},
            )
            if (
                payload.get("amr") == "admin_shared"
                and payload.get("sub") == SHARED_WORKSPACE_ID
                and payload.get("login") == (settings.ADMIN_USERNAME or "admin")
                and payload.get("is_admin") is True
            ):
                return AuthenticatedUser(
                    login=settings.ADMIN_USERNAME or "admin",
                    github_id=SHARED_WORKSPACE_ID,
                    subject_id=SHARED_WORKSPACE_ID,
                    is_admin=True,
                    roles=(ROLE_ADMIN, ROLE_CURATOR, ROLE_MANAGER, ROLE_ENGINEER, ROLE_VIEWER),
                    auth_method="admin_shared",
                    session_id=payload.get("jti"),
                    auth_time=payload.get("auth_time") or payload.get("iat"),
                    name="Administrator",
                )
        except InvalidTokenError:
            pass
    return AuthenticatedUser(
        login=SHARED_WORKSPACE_ID,
        github_id=SHARED_WORKSPACE_ID,
        subject_id=SHARED_WORKSPACE_ID,
        roles=(ROLE_ENGINEER, ROLE_MANAGER, ROLE_VIEWER),
        auth_method="dev_local",
        name="Shared workspace",
    )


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
