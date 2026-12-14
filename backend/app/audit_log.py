"""Append-only, SHA-256 hash-chained security audit logger with optional SIEM forwarding."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any, Protocol

from .config import settings
from .redaction import redact

log = logging.getLogger("cotrace.audit")

GENESIS_HASH = "0" * 64
_SAFE_AUDIT_META_KEYS: frozenset[str] = frozenset({
    "prompt_sha256",
    "input_tokens",
    "output_tokens",
})
_SENSITIVE_META_KEYS = (
    "token",
    "password",
    "passwd",
    "secret",
    "authorization",
    "cookie",
    "apikey",
    "api_key",
    "raw_log",
    "payload",
    "excerpt",
    "snippet",
    "prompt",
)


class AuditSink(Protocol):
    """Pluggable downstream audit receiver (e.g., syslog/Splunk SIEM or test sink)."""

    def emit(self, entry: dict[str, Any]) -> None: ...


class SyslogJsonSink:
    """Best-effort RFC 5424 / Splunk-compatible JSON syslog forwarder over UDP."""

    def __init__(self, host: str, port: int = 514) -> None:
        self._host = host
        self._port = int(port)

    def emit(self, entry: dict[str, Any]) -> None:
        if not self._host:
            return
        payload = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        # Facility local0 (16) * 8 + severity info (6) = 134
        message = f"<134>1 {entry['timestamp_utc']} cotrace audit - - - {payload}".encode("utf-8")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.sendto(message[:60000], (self._host, self._port))
        except OSError:
            log.warning("Failed to forward audit record to SIEM %s:%s", self._host, self._port)


def _scrub_metadata(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "[MAX_DEPTH]"
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)[:80]
            key_lower = key.lower()
            if key_lower not in _SAFE_AUDIT_META_KEYS and any(tok in key_lower for tok in _SENSITIVE_META_KEYS):
                cleaned[key] = "[REDACTED]"
            else:
                cleaned[key] = _scrub_metadata(v, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_scrub_metadata(item, depth + 1) for item in list(value)[:30]]
    if isinstance(value, str):
        text = redact(value).replace("\r", " ").replace("\n", " ").strip()
        return text[:256]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:256]


def _compute_entry_hash(entry_without_hash: dict[str, Any]) -> str:
    canonical = json.dumps(
        entry_without_hash,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class HashChainedAuditLogger:
    """Append-only JSONL audit writer with SHA-256 hash chaining across restarts."""

    def __init__(
        self,
        path: str | None = None,
        *,
        sinks: Iterable[AuditSink] = (),
    ) -> None:
        self._explicit_path = path
        self._sinks: list[AuditSink] = list(sinks)
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._last_hash: str = GENESIS_HASH

    def _path(self) -> str:
        return self._explicit_path or settings.AUDIT_LOG_FILE

    def add_sink(self, sink: AuditSink) -> None:
        with self._lock:
            self._sinks.append(sink)

    def _sync_tail_hash_locked(self, target: str) -> None:
        if self._loaded_path == target:
            return
        self._loaded_path = target
        self._last_hash = GENESIS_HASH
        if not target or not os.path.isfile(target):
            return
        try:
            with open(target, encoding="utf-8") as fh:
                last_non_empty = ""
                for line in fh:
                    stripped = line.strip()
                    if stripped:
                        last_non_empty = stripped
            if last_non_empty:
                parsed = json.loads(last_non_empty)
                if isinstance(parsed, dict) and isinstance(parsed.get("entry_hash"), str):
                    self._last_hash = parsed["entry_hash"]
        except (OSError, ValueError):
            log.exception("Failed to read audit log tail from %s", target)

    def record(
        self,
        *,
        action: str,
        outcome: str,
        resource_type: str,
        resource_id: str | None = None,
        actor_id: str = "anonymous",
        actor_login: str = "anonymous",
        roles: Iterable[str] = (),
        source_ip: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        target = self._path()
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        with self._lock:
            self._sync_tail_hash_locked(target)
            body: dict[str, Any] = {
                "timestamp_utc": now,
                "actor_id": str(actor_id or "anonymous")[:160],
                "actor_login": str(actor_login or "anonymous")[:120],
                "roles": [str(r) for r in roles],
                "source_ip": str(source_ip or "")[:80],
                "action": str(action)[:120],
                "resource_type": str(resource_type)[:80],
                "resource_id": str(resource_id)[:200] if resource_id is not None else None,
                "outcome": str(outcome)[:40],
                "metadata": _scrub_metadata(metadata or {}),
                "prev_hash": self._last_hash,
            }
            entry_hash = _compute_entry_hash(body)
            entry = {**body, "entry_hash": entry_hash}
            line = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            self._last_hash = entry_hash
            sinks = list(self._sinks)

        for sink in sinks:
            try:
                sink.emit(dict(entry))
            except Exception:  # noqa: BLE001 - SIEM failure must not break requests
                log.warning("Audit sink %s failed", type(sink).__name__)
        return entry


def verify_audit_chain(path: str) -> tuple[bool, int, str | None]:
    """Verify hash-chain integrity of an ``audit.jsonl`` file.

    Returns ``(is_valid, entry_count, error_detail)``.
    """
    if not os.path.isfile(path):
        return True, 0, None
    expected_prev = GENESIS_HASH
    count = 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(stripped)
                except ValueError as exc:
                    return False, count, f"Line {line_no}: invalid JSON ({exc})"
                if not isinstance(entry, dict):
                    return False, count, f"Line {line_no}: entry is not a JSON object"
                prev_hash = entry.get("prev_hash")
                entry_hash = entry.get("entry_hash")
                if prev_hash != expected_prev:
                    return False, count, f"Line {line_no}: prev_hash mismatch (expected {expected_prev[:12]}...)"
                body = {k: v for k, v in entry.items() if k != "entry_hash"}
                computed = _compute_entry_hash(body)
                if entry_hash != computed:
                    return False, count, f"Line {line_no}: entry_hash tamper detected"
                expected_prev = computed
                count += 1
    except OSError as exc:
        return False, count, f"Could not read audit file: {exc}"
    return True, count, None


_default_sinks: list[AuditSink] = []
if settings.AUDIT_SYSLOG_HOST:
    _default_sinks.append(SyslogJsonSink(settings.AUDIT_SYSLOG_HOST, settings.AUDIT_SYSLOG_PORT))
_audit_logger = HashChainedAuditLogger(sinks=_default_sinks)


def get_audit_logger() -> HashChainedAuditLogger:
    return _audit_logger


def set_audit_logger(logger: HashChainedAuditLogger) -> None:
    global _audit_logger
    _audit_logger = logger
