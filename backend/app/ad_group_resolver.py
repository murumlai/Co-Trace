"""Read-only Windows Active Directory / AGS group resolver for IIS Windows Auth.

Uses the native Win32 ``netapi32.dll`` API (``DsGetDcNameW``,
``NetUserGetGroups``, and ``NetUserGetLocalGroups``) via ``ctypes`` with zero
external dependencies and zero shell/subprocess execution. Results are cached
in memory with a bounded TTL so multi-domain Intel users (e.g. ``AMR\\idsid``,
``GAR\\idsid``, ``GER\\idsid``, ``CCR\\idsid``) resolve quickly without
overloading domain controllers.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from .config import settings

log = logging.getLogger("cotrace.auth.ad")

_MAX_PREFERRED_LENGTH = 0xFFFFFFFF
_LG_INCLUDE_INDIRECT = 0x0001
_DS_RETURN_DNS_NAME = 0x40000000
_MAX_CACHE_ENTRIES = 2048


class AdGroupResolver(Protocol):
    """Narrow protocol for resolving enterprise AD/AGS groups from a Windows user identity."""

    def resolve_groups(self, raw_user: str) -> tuple[str, ...]: ...


LookupFn = Callable[[str | None, str], tuple[str, ...]]


def parse_windows_user(raw_user: str) -> tuple[str | None, str]:
    """Split ``DOMAIN\\user`` or ``user@domain`` into ``(domain, sam_account_name)``."""
    cleaned = (raw_user or "").strip()
    if not cleaned:
        return None, ""
    if "\\" in cleaned:
        domain, user = cleaned.split("\\", 1)
        return domain.strip() or None, user.strip()
    if "@" in cleaned:
        user, domain = cleaned.split("@", 1)
        return domain.strip() or None, user.strip()
    return None, cleaned


# ---------------------------------------------------------------------------
# Native Win32 netapi32.dll ctypes structures (Windows-only at call time)
# ---------------------------------------------------------------------------

class _DOMAIN_CONTROLLER_INFOW(ctypes.Structure):
    _fields_ = [
        ("DomainControllerName", wintypes.LPWSTR),
        ("DomainControllerAddress", wintypes.LPWSTR),
        ("DomainControllerAddressType", wintypes.ULONG),
        ("DomainGuid", ctypes.c_byte * 16),
        ("DomainName", wintypes.LPWSTR),
        ("DnsForestName", wintypes.LPWSTR),
        ("Flags", wintypes.ULONG),
        ("DcSiteName", wintypes.LPWSTR),
        ("ClientSiteName", wintypes.LPWSTR),
    ]


class _GROUP_USERS_INFO_0(ctypes.Structure):
    _fields_ = [("grui0_name", wintypes.LPWSTR)]


class _LOCALGROUP_USERS_INFO_0(ctypes.Structure):
    _fields_ = [("lgrui0_name", wintypes.LPWSTR)]


def _win32_resolve_dc(netapi32: Any, domain: str | None) -> str | None:
    """Resolve a domain controller UNC name (e.g. ``\\\\dc01.amr.corp.intel.com``) for ``domain``."""
    if not domain:
        return None
    dc_info_ptr = ctypes.POINTER(_DOMAIN_CONTROLLER_INFOW)()
    try:
        rc = netapi32.DsGetDcNameW(
            None,
            domain,
            None,
            None,
            _DS_RETURN_DNS_NAME,
            ctypes.byref(dc_info_ptr),
        )
        if rc == 0 and dc_info_ptr:
            dc_name = dc_info_ptr.contents.DomainControllerName
            return str(dc_name) if dc_name else None
    finally:
        if dc_info_ptr:
            netapi32.NetApiBufferFree(dc_info_ptr)
    return None


def _win32_lookup_user_groups(domain: str | None, username: str) -> tuple[str, ...]:
    """Query global and indirect local AD groups for ``(domain, username)`` via netapi32."""
    if os.name != "nt" or not username:
        return ()

    netapi32 = ctypes.WinDLL("netapi32", use_last_error=True)
    netapi32.NetApiBufferFree.argtypes = [ctypes.c_void_p]
    netapi32.NetApiBufferFree.restype = wintypes.DWORD
    netapi32.DsGetDcNameW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        wintypes.ULONG,
        ctypes.POINTER(ctypes.POINTER(_DOMAIN_CONTROLLER_INFOW)),
    ]
    netapi32.DsGetDcNameW.restype = wintypes.DWORD
    netapi32.NetUserGetGroups.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    netapi32.NetUserGetGroups.restype = wintypes.DWORD
    netapi32.NetUserGetLocalGroups.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    netapi32.NetUserGetLocalGroups.restype = wintypes.DWORD

    dc_name = _win32_resolve_dc(netapi32, domain)
    groups: list[str] = []
    seen_lower: set[str] = set()

    def _add(name: str | None) -> None:
        clean = (name or "").strip()
        if not clean:
            return
        key = clean.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            groups.append(clean)

    # 1. Global AD / AGS security groups
    buf = ctypes.c_void_p()
    entries_read = wintypes.DWORD(0)
    total_entries = wintypes.DWORD(0)
    try:
        rc = netapi32.NetUserGetGroups(
            dc_name,
            username,
            0,
            ctypes.byref(buf),
            _MAX_PREFERRED_LENGTH,
            ctypes.byref(entries_read),
            ctypes.byref(total_entries),
        )
        if rc == 0 and buf.value:
            arr = ctypes.cast(buf, ctypes.POINTER(_GROUP_USERS_INFO_0))
            for idx in range(entries_read.value):
                _add(arr[idx].grui0_name)
    finally:
        if buf.value:
            netapi32.NetApiBufferFree(buf)

    # 2. Domain-local & indirect/nested groups
    local_buf = ctypes.c_void_p()
    local_read = wintypes.DWORD(0)
    local_total = wintypes.DWORD(0)
    try:
        rc = netapi32.NetUserGetLocalGroups(
            dc_name,
            username,
            0,
            _LG_INCLUDE_INDIRECT,
            ctypes.byref(local_buf),
            _MAX_PREFERRED_LENGTH,
            ctypes.byref(local_read),
            ctypes.byref(local_total),
        )
        if rc == 0 and local_buf.value:
            arr = ctypes.cast(local_buf, ctypes.POINTER(_LOCALGROUP_USERS_INFO_0))
            for idx in range(local_read.value):
                _add(arr[idx].lgrui0_name)
    finally:
        if local_buf.value:
            netapi32.NetApiBufferFree(local_buf)

    return tuple(groups)


class WindowsAdGroupResolver:
    """Thread-safe, TTL-cached AD/AGS group resolver with fail-closed error handling."""

    def __init__(
        self,
        *,
        ttl_s: float | None = None,
        lookup_fn: LookupFn | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._explicit_ttl_s = ttl_s
        self._lookup_fn: LookupFn = lookup_fn or _win32_lookup_user_groups
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[tuple[str, ...], float]] = {}

    def _ttl(self) -> float:
        raw = settings.IIS_AD_GROUP_CACHE_TTL_S if self._explicit_ttl_s is None else self._explicit_ttl_s
        return max(0.0, float(raw))

    def resolve_groups(self, raw_user: str) -> tuple[str, ...]:
        domain, username = parse_windows_user(raw_user)
        if not username:
            return ()
        cache_key = f"{(domain or '').lower()}\\{username.lower()}"
        now = self._clock()
        ttl = self._ttl()

        if ttl > 0:
            with self._lock:
                cached = self._cache.get(cache_key)
                if cached is not None and now < cached[1]:
                    return cached[0]

        try:
            resolved = tuple(g.strip() for g in self._lookup_fn(domain, username) if str(g).strip())
        except Exception as exc:  # noqa: BLE001 - fail closed without crashing auth pipeline
            log.warning("AD group lookup failed for user %s: %s", username, type(exc).__name__)
            return ()

        if ttl > 0:
            with self._lock:
                if len(self._cache) >= _MAX_CACHE_ENTRIES:
                    # Evict expired entries first, then oldest entries if still full.
                    expired = [k for k, (_g, exp) in self._cache.items() if exp <= now]
                    for k in expired:
                        self._cache.pop(k, None)
                    while len(self._cache) >= _MAX_CACHE_ENTRIES:
                        self._cache.pop(next(iter(self._cache)), None)
                self._cache[cache_key] = (resolved, now + ttl)
        return resolved

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
