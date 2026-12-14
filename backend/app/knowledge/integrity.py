"""HMAC-SHA256 integrity manifest and fail-closed verification for grounding stores.

Covers the five authoritative grounding artifacts on disk:
  - ``product_knowledge.json``
  - ``product_knowledge_index.json``
  - ``product_knowledge_sections.jsonl``
  - ``admin_playbooks.json``
  - ``product_acronyms.json``

Each artifact entry records its SHA-256 digest, HMAC-SHA256 tag, byte size, and
signing timestamp, and the manifest itself carries a top-level ``manifest_hmac``
so tampering with either an artifact or the manifest is detected and rejected.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from ..audit_log import get_audit_logger
from ..config import settings

log = logging.getLogger("cotrace.knowledge.integrity")

MANIFEST_SCHEMA_VERSION = 1
_KEY_DERIVATION_DOMAIN = b"cotrace:knowledge-integrity:v1"

GROUNDING_ARTIFACT_KEYS: tuple[str, ...] = (
    "product_knowledge.json",
    "product_knowledge_index.json",
    "product_knowledge_sections.jsonl",
    "admin_playbooks.json",
    "product_acronyms.json",
)


class IntegrityVerificationError(RuntimeError):
    """Raised when a grounding artifact or its integrity manifest fails verification."""

    def __init__(self, artifact_key: str, path: str, reason: str) -> None:
        self.artifact_key = artifact_key
        self.path = path
        self.reason = reason
        super().__init__(f"Integrity verification failed for {artifact_key}: {reason}")


class IntegrityKeyProvider(ABC):
    """Supplies the secret HMAC key used to sign and verify grounding manifests."""

    @abstractmethod
    def get_signing_key(self) -> bytes:
        """Return the raw secret key bytes."""


class StaticIntegrityKeyProvider(IntegrityKeyProvider):
    """Fixed key provider for explicit dependency injection and tests."""

    def __init__(self, key: bytes | str) -> None:
        raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
        if not raw:
            raise ValueError("Integrity signing key must not be empty.")
        self._key = raw

    def get_signing_key(self) -> bytes:
        return self._key


class SettingsIntegrityKeyProvider(IntegrityKeyProvider):
    """Reads ``KNOWLEDGE_INTEGRITY_KEY`` or derives a domain-separated key from ``JWT_SECRET``."""

    def get_signing_key(self) -> bytes:
        configured = (settings.KNOWLEDGE_INTEGRITY_KEY or "").strip()
        if configured:
            return configured.encode("utf-8")
        fallback = (settings.JWT_SECRET or "").encode("utf-8")
        return hmac.new(fallback, _KEY_DERIVATION_DOMAIN, hashlib.sha256).digest()


class GroundingIntegrityVerifier(ABC):
    """Narrow interface for signing and verifying disk grounding artifacts."""

    @abstractmethod
    def sign_artifact(self, path: str, *, key: str | None = None) -> str:
        """Compute and record the HMAC-SHA256 digest for ``path``."""

    @abstractmethod
    def verify_artifact(self, path: str, *, key: str | None = None) -> bool:
        """Return ``True`` if ``path`` passes integrity verification; fail closed otherwise."""

    @abstractmethod
    def remove_artifact(self, path: str, *, key: str | None = None) -> None:
        """Remove ``path``'s record from the integrity manifest after intentional deletion."""

    @abstractmethod
    def verify_all(self, artifacts: Mapping[str, str]) -> dict[str, bool]:
        """Verify every ``artifact_key -> path`` pair and return per-artifact results."""


# Per-manifest-path locks prevent concurrent writes across KnowledgeStore,
# AdminPlaybookStore, and AcronymGlossaryStore from racing on the same manifest.
_MANIFEST_LOCKS_GUARD = threading.Lock()
_MANIFEST_LOCKS: dict[str, threading.RLock] = {}


def _lock_for_manifest(manifest_path: str) -> threading.RLock:
    norm = os.path.normcase(os.path.abspath(manifest_path))
    with _MANIFEST_LOCKS_GUARD:
        lock = _MANIFEST_LOCKS.get(norm)
        if lock is None:
            lock = threading.RLock()
            _MANIFEST_LOCKS[norm] = lock
        return lock


def _canonical_json(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _hash_file(path: str, signing_key: bytes) -> tuple[str, str, int]:
    """Return ``(sha256_hex, hmac_sha256_hex, size_bytes)`` for ``path``."""
    sha = hashlib.sha256()
    mac = hmac.new(signing_key, digestmod=hashlib.sha256)
    size = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(65536):
            sha.update(chunk)
            mac.update(chunk)
            size += len(chunk)
    return sha.hexdigest(), mac.hexdigest(), size


def _manifest_hmac(body: Mapping[str, Any], signing_key: bytes) -> str:
    return hmac.new(signing_key, _canonical_json(body), hashlib.sha256).hexdigest()


def _emit_critical_audit(artifact_key: str, path: str, reason: str) -> None:
    log.critical(
        "CRITICAL grounding integrity violation for %s (%s): %s",
        artifact_key,
        path,
        reason,
    )
    try:
        get_audit_logger().record(
            action="knowledge.integrity_violation",
            outcome="denied",
            resource_type="grounding_artifact",
            resource_id=artifact_key,
            actor_id="system",
            actor_login="system",
            roles=(),
            metadata={
                "severity": "critical",
                "artifact_key": artifact_key,
                "filename": os.path.basename(path),
                "reason": reason,
            },
        )
    except Exception:  # noqa: BLE001 - never suppress fail-closed rejection on audit error
        log.exception("Failed to emit critical integrity audit record for %s", artifact_key)


class HmacIntegrityManifestStore(GroundingIntegrityVerifier):
    """HMAC-SHA256 manifest store persisted as ``knowledge_integrity.json``."""

    def __init__(
        self,
        manifest_path: str | None = None,
        *,
        key_provider: IntegrityKeyProvider | None = None,
        require_manifest: bool | None = None,
    ) -> None:
        self.manifest_path = manifest_path or settings.PRODUCT_KNOWLEDGE_INTEGRITY_FILE
        self._key_provider = key_provider or SettingsIntegrityKeyProvider()
        self._require_manifest = require_manifest
        self._lock = _lock_for_manifest(self.manifest_path)

    def _must_require_manifest(self) -> bool:
        if self._require_manifest is not None:
            return self._require_manifest
        return settings.ENVIRONMENT == "production"

    def _artifact_key(self, path: str, explicit_key: str | None) -> str:
        return (explicit_key or os.path.basename(path)).strip()

    def _load_and_verify_manifest_locked(self, signing_key: bytes) -> dict[str, Any] | None:
        """Load ``knowledge_integrity.json`` and verify its top-level HMAC.

        Returns ``None`` if the manifest does not exist yet.
        Raises ``IntegrityVerificationError`` if the manifest is corrupt or tampered.
        """
        if not os.path.exists(self.manifest_path):
            return None
        try:
            with open(self.manifest_path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise IntegrityVerificationError(
                "knowledge_integrity.json",
                self.manifest_path,
                f"unreadable or malformed integrity manifest ({type(exc).__name__})",
            ) from exc
        if not isinstance(raw, dict):
            raise IntegrityVerificationError(
                "knowledge_integrity.json",
                self.manifest_path,
                "integrity manifest root is not a JSON object",
            )
        recorded_hmac = raw.get("manifest_hmac")
        artifacts = raw.get("artifacts")
        if not isinstance(recorded_hmac, str) or not isinstance(artifacts, dict):
            raise IntegrityVerificationError(
                "knowledge_integrity.json",
                self.manifest_path,
                "integrity manifest missing required fields",
            )
        body = {k: v for k, v in raw.items() if k != "manifest_hmac"}
        expected_hmac = _manifest_hmac(body, signing_key)
        if not hmac.compare_digest(recorded_hmac, expected_hmac):
            raise IntegrityVerificationError(
                "knowledge_integrity.json",
                self.manifest_path,
                "manifest HMAC mismatch (possible out-of-band tampering)",
            )
        return raw

    def _write_manifest_locked(self, artifacts: dict[str, Any], signing_key: bytes) -> None:
        now = datetime.now(timezone.utc).isoformat()
        body: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "updated_at": now,
            "artifacts": artifacts,
        }
        payload = {**body, "manifest_hmac": _manifest_hmac(body, signing_key)}
        directory = os.path.dirname(self.manifest_path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="integrity.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, sort_keys=True, indent=2, ensure_ascii=True)
            os.replace(tmp, self.manifest_path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def sign_artifact(self, path: str, *, key: str | None = None) -> str:
        if not settings.KNOWLEDGE_INTEGRITY_ENABLED:
            return ""
        artifact_key = self._artifact_key(path, key)
        if not os.path.exists(path):
            raise FileNotFoundError(f"Cannot sign missing artifact: {path}")
        signing_key = self._key_provider.get_signing_key()
        with self._lock:
            existing = self._load_and_verify_manifest_locked(signing_key)
            artifacts: dict[str, Any] = dict(existing.get("artifacts", {})) if existing else {}
            sha256_hex, hmac_hex, size_bytes = _hash_file(path, signing_key)
            artifacts[artifact_key] = {
                "sha256": sha256_hex,
                "hmac_sha256": hmac_hex,
                "size_bytes": size_bytes,
                "signed_at": datetime.now(timezone.utc).isoformat(),
            }
            self._write_manifest_locked(artifacts, signing_key)
            return hmac_hex

    def remove_artifact(self, path: str, *, key: str | None = None) -> None:
        if not settings.KNOWLEDGE_INTEGRITY_ENABLED:
            return
        artifact_key = self._artifact_key(path, key)
        signing_key = self._key_provider.get_signing_key()
        with self._lock:
            if not os.path.exists(self.manifest_path):
                return
            existing = self._load_and_verify_manifest_locked(signing_key)
            if not existing:
                return
            artifacts = dict(existing.get("artifacts", {}))
            if artifact_key not in artifacts:
                return
            artifacts.pop(artifact_key, None)
            self._write_manifest_locked(artifacts, signing_key)

    def verify_artifact(self, path: str, *, key: str | None = None) -> bool:
        if not settings.KNOWLEDGE_INTEGRITY_ENABLED:
            return True
        artifact_key = self._artifact_key(path, key)
        if not os.path.exists(path):
            return True
        signing_key = self._key_provider.get_signing_key()
        with self._lock:
            try:
                manifest = self._load_and_verify_manifest_locked(signing_key)
            except IntegrityVerificationError as exc:
                _emit_critical_audit(artifact_key, path, exc.reason)
                return False

            if manifest is None:
                if self._must_require_manifest():
                    _emit_critical_audit(
                        artifact_key,
                        path,
                        "integrity manifest is missing while grounding artifact exists on disk",
                    )
                    return False
                log.warning(
                    "Grounding artifact %s loaded without an initialized integrity manifest (development mode).",
                    artifact_key,
                )
                return True

            record = manifest.get("artifacts", {}).get(artifact_key)
            if not isinstance(record, dict):
                _emit_critical_audit(
                    artifact_key,
                    path,
                    "artifact is absent from signed integrity manifest",
                )
                return False

            try:
                actual_sha, actual_hmac, actual_size = _hash_file(path, signing_key)
            except OSError as exc:
                _emit_critical_audit(artifact_key, path, f"could not read artifact ({exc})")
                return False

            expected_sha = str(record.get("sha256") or "")
            expected_hmac = str(record.get("hmac_sha256") or "")
            expected_size = record.get("size_bytes")

            if (
                actual_size != expected_size
                or not hmac.compare_digest(actual_sha, expected_sha)
                or not hmac.compare_digest(actual_hmac, expected_hmac)
            ):
                _emit_critical_audit(
                    artifact_key,
                    path,
                    "artifact checksum/HMAC mismatch (possible out-of-band tampering)",
                )
                return False
            return True

    def verify_all(self, artifacts: Mapping[str, str]) -> dict[str, bool]:
        results: dict[str, bool] = {}
        for artifact_key, artifact_path in artifacts.items():
            results[artifact_key] = self.verify_artifact(artifact_path, key=artifact_key)
        return results


def default_grounding_artifacts() -> dict[str, str]:
    """Return the canonical map of the five managed grounding artifacts."""
    return {
        "product_knowledge.json": settings.PRODUCT_KNOWLEDGE_MANIFEST_FILE,
        "product_knowledge_index.json": settings.PRODUCT_KNOWLEDGE_INDEX_FILE,
        "product_knowledge_sections.jsonl": settings.PRODUCT_KNOWLEDGE_SECTIONS_FILE,
        "admin_playbooks.json": settings.PRODUCT_KNOWLEDGE_PLAYBOOKS_FILE,
        "product_acronyms.json": settings.PRODUCT_ACRONYM_GLOSSARY_FILE,
    }


def resolve_integrity_verifier(
    artifact_path: str,
    explicit: GroundingIntegrityVerifier | None = None,
) -> GroundingIntegrityVerifier:
    """Return ``explicit`` if provided, else an ``HmacIntegrityManifestStore``.

    Default repo-root artifacts share ``settings.PRODUCT_KNOWLEDGE_INTEGRITY_FILE``;
    stores instantiated against custom directories (such as test ``tmp_path``)
    automatically place their manifest alongside the artifact so tests never
    mutate repo-root state.
    """
    if explicit is not None:
        return explicit
    default_dir = os.path.normcase(
        os.path.abspath(os.path.dirname(settings.PRODUCT_KNOWLEDGE_INTEGRITY_FILE) or ".")
    )
    artifact_dir = os.path.normcase(
        os.path.abspath(os.path.dirname(artifact_path) or ".")
    )
    if artifact_dir == default_dir:
        return HmacIntegrityManifestStore(settings.PRODUCT_KNOWLEDGE_INTEGRITY_FILE)
    return HmacIntegrityManifestStore(os.path.join(artifact_dir, "knowledge_integrity.json"))


def verify_all_grounding_artifacts(
    verifier: GroundingIntegrityVerifier | None = None,
    *,
    artifacts: Mapping[str, str] | None = None,
    raise_on_failure: bool = False,
) -> dict[str, bool]:
    """Verify all configured grounding artifacts (used at startup and diagnostics)."""
    active_verifier = verifier or HmacIntegrityManifestStore()
    targets = dict(artifacts) if artifacts is not None else default_grounding_artifacts()
    results = active_verifier.verify_all(targets)
    failed = [key for key, ok in results.items() if not ok]
    if failed and raise_on_failure:
        first_key = failed[0]
        raise IntegrityVerificationError(
            first_key,
            targets[first_key],
            f"startup integrity verification failed for: {', '.join(failed)}",
        )
    return results
