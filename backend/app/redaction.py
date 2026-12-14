"""Pattern-based redaction and fail-closed pre-send DLP gate.

Runs on any text before it can leave the process (e.g. sent to an AI endpoint).
Scrubs serials, lot/wafer IDs, fab/site codes, emails, internal URLs, UNC
paths, IPs, MACs, hostnames, credentials, PEM keys, JWTs, API tokens, and
optional custom deny-patterns loaded from ``REDACTION_EXTRA_PATTERNS_FILE``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass

from .config import settings

log = logging.getLogger("cotrace.redaction")


class RedactionPolicyError(RuntimeError):
    """Raised when configured DLP/redaction rules cannot be loaded safely."""


@dataclass(frozen=True)
class RedactionRule:
    name: str
    pattern: re.Pattern[str]
    replacement: str


@dataclass(frozen=True)
class RedactionOutcome:
    text: str
    hits: int
    matched_rules: tuple[str, ...]


@dataclass(frozen=True)
class EgressCheckResult:
    """Result of the fail-closed pre-send DLP check."""

    allowed: bool
    reasons: tuple[str, ...] = ()
    matched_rules: tuple[str, ...] = ()
    hit_count: int = 0
    error: str | None = None


# Negative lookahead ensures already-scrubbed [REDACTED...] markers are not
# flagged as live sensitive values during pre-send egress verification.
_NOT_REDACTED = r"(?!\[REDACTED)"

_BUILTIN_RULES: tuple[RedactionRule, ...] = (
    # PEM private key blocks (multiline and standalone headers)
    RedactionRule(
        "pem_private_key_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PEM_KEY]",
    ),
    RedactionRule(
        "pem_private_key_header",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PEM_KEY]",
    ),
    # JWT tokens (3 dot-separated base64url segments starting with eyJ)
    RedactionRule(
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        "[REDACTED_JWT]",
    ),
    # VCS / Cloud / AI API tokens & Authorization Bearer headers
    RedactionRule(
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{8,}\b"),
        "[REDACTED_TOKEN]",
    ),
    RedactionRule(
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "[REDACTED_TOKEN]",
    ),
    RedactionRule(
        "api_secret_token",
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,})\b"
        ),
        "[REDACTED_TOKEN]",
    ),
    RedactionRule(
        "bearer_header",
        re.compile(rf"(?i)\b(Authorization\s*:\s*Bearer\s+){_NOT_REDACTED}[A-Za-z0-9._~+/=-]{{8,}}"),
        r"\1[REDACTED_TOKEN]",
    ),
    # URLs with embedded credentials
    RedactionRule(
        "url_with_credentials",
        re.compile(r"\b(?:https?|ftp|smb)://[^/\s@]+:[^/\s@]+@[^\s\"'<>)]+"),
        "[REDACTED_URL_CRED]",
    ),
    # Internal / corporate / private-network URLs
    RedactionRule(
        "internal_url",
        re.compile(
            r"\b(?:https?|ftp|smb)://(?:"
            r"[A-Za-z0-9._-]+\.(?:intel\.com|corp|internal|local|lan|ghe\.com|intra|mfg)"
            r"|(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|192\.168\.\d{1,3}\.\d{1,3}"
            r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r"|localhost"
            r")(?::\d+)?(?:/[^\s\"'<>)]*)?",
            re.IGNORECASE,
        ),
        "[REDACTED_INTERNAL_URL]",
    ),
    # Email addresses
    RedactionRule(
        "email_address",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    # Credential pairs in psexec / command lines: -u user -p pass
    RedactionRule(
        "cli_user_flag",
        re.compile(rf"(-u\s+){_NOT_REDACTED}\S+", re.IGNORECASE),
        r"\1[REDACTED_USER]",
    ),
    RedactionRule(
        "cli_password_flag",
        re.compile(rf"(-p\s+){_NOT_REDACTED}\S+", re.IGNORECASE),
        r"\1[REDACTED_PW]",
    ),
    # key=value credential-like fields
    RedactionRule(
        "kv_secret",
        re.compile(
            rf"(?i)\b(password|passwd|pwd|secret|token|apikey|api_key)\s*[=:]\s*{_NOT_REDACTED}\S+"
        ),
        r"\1=[REDACTED]",
    ),
    RedactionRule(
        "kv_user",
        re.compile(rf"(?i)\b(user|username|userid|uid)\s*[=:]\s*{_NOT_REDACTED}\S+"),
        r"\1=[REDACTED_USER]",
    ),
    # Hostnames & UNC paths (match full \\server\share\path when present)
    RedactionRule(
        "kv_host",
        re.compile(rf"(?i)\b(host|hostname|testserver)\s*[=:]\s*{_NOT_REDACTED}\S+"),
        r"\1=[REDACTED_HOST]",
    ),
    RedactionRule(
        "unc_path",
        re.compile(rf"\\\\{_NOT_REDACTED}[A-Za-z0-9._-]+(?:\\[^\s\"';<>|]+)*"),
        r"\\\\[REDACTED_HOST]",
    ),
    # Manufacturing lot & wafer identifiers
    RedactionRule(
        "kv_lot_id",
        re.compile(rf"(?i)\b(lot|lot_id|lotid|lot_number|lot_num)\s*[=:]\s*{_NOT_REDACTED}[A-Za-z0-9._-]+"),
        r"\1=[REDACTED_LOT_ID]",
    ),
    RedactionRule(
        "kv_wafer_id",
        re.compile(rf"(?i)\b(wafer|wafer_id|waferid|die_id|dieid)\s*[=:]\s*{_NOT_REDACTED}[A-Za-z0-9._-]+"),
        r"\1=[REDACTED_WAFER_ID]",
    ),
    RedactionRule(
        "inline_lot_id",
        re.compile(r"\bLOT[-_]?[A-Z0-9]{5,14}\b"),
        "[REDACTED_LOT_ID]",
    ),
    RedactionRule(
        "inline_wafer_id",
        re.compile(r"\bW(?:AFER)?[-_][A-Z0-9]{2,8}[-_#]W?\d{1,2}\b"),
        "[REDACTED_WAFER_ID]",
    ),
    # Fab / manufacturing site codes
    RedactionRule(
        "kv_site_code",
        re.compile(
            rf"(?i)\b(fab|fab_id|site|site_code|facility|plant|factory)\s*[=:]\s*{_NOT_REDACTED}[A-Za-z0-9._-]+"
        ),
        r"\1=[REDACTED_SITE]",
    ),
    RedactionRule(
        "inline_fab_site_code",
        re.compile(
            r"(?i)\b(?:FAB[-_]?\d{1,2}[A-Z]?|SITE[-_](?:OR|AZ|NM|PG|KM|CD|CR|VN|IL|IE|MY)[A-Z0-9]*)\b"
        ),
        "[REDACTED_SITE]",
    ),
    # MAC addresses
    RedactionRule(
        "mac_address",
        re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b"),
        "[REDACTED_MAC]",
    ),
    # IPv4 addresses
    RedactionRule(
        "ipv4_address",
        re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
        "[REDACTED_IP]",
    ),
)

# Serial numbers (scan block + common inline forms). Kept separate from
# _BUILTIN_RULES so callers can opt to retain the serial (needed for yield/FPY
# math in the at-rest JSON) while still scrubbing every other secret.
_SERIAL_RULES: tuple[RedactionRule, ...] = (
    RedactionRule(
        "kv_serial_number",
        re.compile(rf"(?i)\b(serialnumber|child_sn|serial)\s*[=:]\s*{_NOT_REDACTED}\S+"),
        r"\1=[REDACTED_SN]",
    ),
    RedactionRule(
        "inline_serial_number",
        re.compile(r"\bRM[A-Z]{1,2}\d{6,}\b"),
        "[REDACTED_SN]",
    ),
)

# Preserve legacy tuple views for any callers referencing internal lists.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [(r.pattern, r.replacement) for r in _BUILTIN_RULES]
_SERIAL_PATTERNS: list[tuple[re.Pattern[str], str]] = [(r.pattern, r.replacement) for r in _SERIAL_RULES]


class CustomPatternLoader(ABC):
    """Abstraction for loading deployment-specific custom deny-patterns."""

    @abstractmethod
    def load_rules(self) -> tuple[RedactionRule, ...]:
        """Return custom redaction/DLP rules, or raise ``RedactionPolicyError``."""


class FileCustomPatternLoader(CustomPatternLoader):
    """Loads custom regex deny-patterns from ``REDACTION_EXTRA_PATTERNS_FILE``.

    Supports either:
    * JSON array of strings (regexes) or objects ``{"name", "pattern", "replacement"}``
    * Plain-text file with one regex per line (blank lines and ``#`` comments ignored)
    """

    def __init__(self, path: str | None = None) -> None:
        self._explicit_path = path
        self._lock = threading.Lock()
        self._cached_path: str = ""
        self._cached_mtime: float | None = None
        self._cached_rules: tuple[RedactionRule, ...] = ()

    def _target_path(self) -> str:
        if self._explicit_path is not None:
            return self._explicit_path.strip()
        return (settings.REDACTION_EXTRA_PATTERNS_FILE or "").strip()

    def load_rules(self) -> tuple[RedactionRule, ...]:
        target = self._target_path()
        if not target:
            return ()
        with self._lock:
            try:
                mtime = os.path.getmtime(target)
            except OSError as exc:
                raise RedactionPolicyError(
                    f"Custom redaction pattern file is unreadable: {target}"
                ) from exc
            if self._cached_path == target and self._cached_mtime == mtime:
                return self._cached_rules
            rules = self._parse_file(target)
            self._cached_path = target
            self._cached_mtime = mtime
            self._cached_rules = rules
            return rules

    @staticmethod
    def _parse_file(path: str) -> tuple[RedactionRule, ...]:
        try:
            with open(path, encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as exc:
            raise RedactionPolicyError(f"Could not read custom redaction patterns: {exc}") from exc

        stripped = raw.strip()
        if not stripped:
            return ()

        rules: list[RedactionRule] = []
        if stripped.startswith("[") or stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise RedactionPolicyError(f"Invalid JSON in custom redaction patterns: {exc}") from exc
            items = parsed.get("patterns", []) if isinstance(parsed, dict) else parsed
            if not isinstance(items, list):
                raise RedactionPolicyError("Custom redaction patterns JSON must be a list or {'patterns': [...]}")
            for idx, item in enumerate(items, start=1):
                if isinstance(item, str):
                    name = f"custom_{idx}"
                    pattern_str = item
                    replacement = "[REDACTED_CUSTOM]"
                elif isinstance(item, dict) and isinstance(item.get("pattern"), str):
                    name = str(item.get("name") or f"custom_{idx}").strip() or f"custom_{idx}"
                    pattern_str = item["pattern"]
                    replacement = str(item.get("replacement") or "[REDACTED_CUSTOM]")
                else:
                    raise RedactionPolicyError(f"Malformed custom redaction rule at index {idx - 1}")
                try:
                    compiled = re.compile(pattern_str)
                except re.error as exc:
                    raise RedactionPolicyError(f"Invalid regex in custom rule '{name}': {exc}") from exc
                rules.append(RedactionRule(name=name, pattern=compiled, replacement=replacement))
            return tuple(rules)

        for line_no, raw_line in enumerate(raw.splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                compiled = re.compile(line)
            except re.error as exc:
                raise RedactionPolicyError(
                    f"Invalid regex on line {line_no} of custom redaction patterns: {exc}"
                ) from exc
            rules.append(
                RedactionRule(name=f"custom_line_{line_no}", pattern=compiled, replacement="[REDACTED_CUSTOM]")
            )
        return tuple(rules)


_default_pattern_loader: CustomPatternLoader = FileCustomPatternLoader()


def _active_rules(
    *,
    keep_serial: bool = False,
    extra_loader: CustomPatternLoader | None = None,
) -> tuple[RedactionRule, ...]:
    loader = extra_loader if extra_loader is not None else _default_pattern_loader
    custom_rules = loader.load_rules()
    if keep_serial:
        return (*_BUILTIN_RULES, *custom_rules)
    return (*_BUILTIN_RULES, *_SERIAL_RULES, *custom_rules)


def redact_with_stats(
    text: str | None,
    keep_serial: bool = False,
    *,
    extra_loader: CustomPatternLoader | None = None,
) -> RedactionOutcome:
    """Scrub sensitive indicators from ``text`` and return hit counts/rule names."""
    if not text:
        return RedactionOutcome(text="", hits=0, matched_rules=())
    out = text
    total_hits = 0
    matched: list[str] = []
    for rule in _active_rules(keep_serial=keep_serial, extra_loader=extra_loader):
        out, count = rule.pattern.subn(rule.replacement, out)
        if count > 0:
            total_hits += count
            matched.append(rule.name)
    return RedactionOutcome(text=out, hits=total_hits, matched_rules=tuple(matched))


def redact(text: str | None, keep_serial: bool = False) -> str:
    """Scrub creds/IPs/hosts/MACs/lot/wafer/site/emails/URLs/tokens from `text`.

    By default also scrubs serial numbers (existing behavior for LLM-bound
    text in analyzer.py). Pass keep_serial=True for at-rest JSON artifacts
    that need the serial retained for yield/FPY aggregation.
    """
    return redact_with_stats(text, keep_serial=keep_serial).text


def check_egress_safe(
    text: str | None,
    *,
    extra_loader: CustomPatternLoader | None = None,
) -> EgressCheckResult:
    """Fail-closed pre-send DLP check invoked immediately before outbound AI calls.

    Returns ``EgressCheckResult(allowed=True)`` only when no unredacted
    sensitive indicators or custom deny-patterns remain and all DLP rules load
    cleanly. Any rule match or policy-loading error returns ``allowed=False``.
    """
    if not settings.DLP_EGRESS_GATE_ENABLED:
        return EgressCheckResult(allowed=True)
    if not text:
        try:
            _active_rules(keep_serial=False, extra_loader=extra_loader)
        except RedactionPolicyError as exc:
            return EgressCheckResult(
                allowed=False,
                reasons=("custom_dlp_patterns_unavailable",),
                error=str(exc),
            )
        return EgressCheckResult(allowed=True)
    try:
        rules = _active_rules(keep_serial=False, extra_loader=extra_loader)
    except RedactionPolicyError as exc:
        log.error("Pre-send DLP gate failing closed: %s", exc)
        return EgressCheckResult(
            allowed=False,
            reasons=("custom_dlp_patterns_unavailable",),
            error=str(exc),
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on any DLP loader error
        log.exception("Unexpected error loading DLP rules; failing closed.")
        return EgressCheckResult(
            allowed=False,
            reasons=("dlp_engine_error",),
            error=type(exc).__name__,
        )

    matched_rules: list[str] = []
    hit_count = 0
    try:
        for rule in rules:
            matches = rule.pattern.findall(text)
            if matches:
                matched_rules.append(rule.name)
                hit_count += len(matches)
    except Exception as exc:  # noqa: BLE001 - fail closed on any regex failure
        log.exception("Unexpected error evaluating DLP rules; failing closed.")
        return EgressCheckResult(
            allowed=False,
            reasons=("dlp_engine_error",),
            error=type(exc).__name__,
        )

    if matched_rules:
        return EgressCheckResult(
            allowed=False,
            reasons=tuple(f"unredacted_{name}" for name in matched_rules),
            matched_rules=tuple(matched_rules),
            hit_count=hit_count,
        )
    return EgressCheckResult(allowed=True)


def redact_record_fields(**fields: str | None) -> dict[str, str]:
    """Redact a set of named structured fields."""
    return {k: redact(v) for k, v in fields.items()}
