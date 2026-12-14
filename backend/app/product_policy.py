"""Per-product sensitivity classification policy and AI egress gate.

Ensures products classified as ``restricted`` or ``embargoed`` (and any
unclassified product when ``STRICT_PRODUCT_CLASSIFICATION=1``) never transmit
log excerpts or document sections to any outbound AI endpoint.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field

from .config import settings

log = logging.getLogger("cotrace.product_policy")

ProductClassification = Literal["standard", "restricted", "embargoed"]
BLOCKED_CLASSIFICATIONS: frozenset[str] = frozenset({"restricted", "embargoed"})


class ProductPolicyEntry(BaseModel):
    product_code: str
    classification: ProductClassification = "standard"
    notes: Optional[str] = None
    updated_by: Optional[str] = None
    updated_at: Optional[str] = None


class ProductPolicyUpsertRequest(BaseModel):
    product_code: str = Field(min_length=1, max_length=120)
    classification: ProductClassification
    notes: Optional[str] = Field(default=None, max_length=400)


@dataclass(frozen=True)
class ProductEgressDecision:
    allowed: bool
    product_code: str
    classification: str
    reason: str


def _normalize_code(product_code: str | None) -> str:
    return (product_code or "").strip().upper()


def _family_prefix(product_code: str) -> str | None:
    if "-" in product_code:
        prefix = product_code.split("-", 1)[0].strip()
        return prefix or None
    return None


class ProductPolicyStore(ABC):
    """Narrow interface for managing and evaluating per-product AI egress policies."""

    @abstractmethod
    def list_entries(self) -> list[ProductPolicyEntry]:
        """Return all configured product policy entries."""

    @abstractmethod
    def get_classification(self, product_code: str | None) -> ProductClassification | None:
        """Return the effective classification for ``product_code``, or ``None`` if unclassified."""

    @abstractmethod
    def set_classification(
        self,
        product_code: str,
        classification: ProductClassification,
        *,
        actor: str | None = None,
        notes: str | None = None,
    ) -> ProductPolicyEntry:
        """Create or update a product's classification."""

    @abstractmethod
    def delete_entry(self, product_code: str) -> bool:
        """Delete a product classification entry; return ``True`` if it existed."""

    @abstractmethod
    def check_ai_egress(
        self,
        product_code: str | None,
        *,
        strict: bool | None = None,
    ) -> ProductEgressDecision:
        """Determine whether AI egress is permitted for ``product_code``."""


class DiskProductPolicyStore(ProductPolicyStore):
    """Atomic JSON-backed store for per-product sensitivity classifications."""

    def __init__(self, path: str | None = None) -> None:
        self._explicit_path = path
        self._lock = threading.RLock()

    def _path(self) -> str:
        return self._explicit_path or settings.PRODUCT_POLICY_FILE

    def _load_locked(self) -> dict[str, ProductPolicyEntry]:
        path = self._path()
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        entries_raw = raw.get("entries", []) if isinstance(raw, dict) else []
        out: dict[str, ProductPolicyEntry] = {}
        for item in entries_raw:
            entry = ProductPolicyEntry.model_validate(item)
            code = _normalize_code(entry.product_code)
            if code:
                out[code] = entry.model_copy(update={"product_code": code})
        return out

    def _save_locked(self, entries: dict[str, ProductPolicyEntry]) -> None:
        path = self._path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        payload = {
            "schema_version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "entries": [entries[k].model_dump() for k in sorted(entries)],
        }
        fd, tmp = tempfile.mkstemp(prefix="product_policy.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=True)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def list_entries(self) -> list[ProductPolicyEntry]:
        with self._lock:
            try:
                entries = self._load_locked()
            except (OSError, ValueError):
                log.exception("Could not read product policy store %s", self._path())
                return []
        return [entries[k].model_copy(deep=True) for k in sorted(entries)]

    def get_classification(self, product_code: str | None) -> ProductClassification | None:
        code = _normalize_code(product_code)
        if not code:
            return None
        with self._lock:
            entries = self._load_locked()
        exact = entries.get(code)
        if exact is not None:
            return exact.classification
        family = _family_prefix(code)
        if family and family in entries:
            return entries[family].classification
        return None

    def set_classification(
        self,
        product_code: str,
        classification: ProductClassification,
        *,
        actor: str | None = None,
        notes: str | None = None,
    ) -> ProductPolicyEntry:
        code = _normalize_code(product_code)
        if not code:
            raise ValueError("product_code is required")
        now = datetime.now(timezone.utc).isoformat()
        entry = ProductPolicyEntry(
            product_code=code,
            classification=classification,
            notes=(notes or "").strip() or None,
            updated_by=(actor or "").strip() or None,
            updated_at=now,
        )
        with self._lock:
            entries = self._load_locked() if os.path.exists(self._path()) else {}
            entries[code] = entry
            self._save_locked(entries)
        return entry.model_copy(deep=True)

    def delete_entry(self, product_code: str) -> bool:
        code = _normalize_code(product_code)
        if not code:
            return False
        with self._lock:
            entries = self._load_locked()
            if code not in entries:
                return False
            del entries[code]
            self._save_locked(entries)
        return True

    def check_ai_egress(
        self,
        product_code: str | None,
        *,
        strict: bool | None = None,
    ) -> ProductEgressDecision:
        code = _normalize_code(product_code)
        strict_mode = settings.STRICT_PRODUCT_CLASSIFICATION if strict is None else strict
        try:
            classification = self.get_classification(code) if code else None
        except (OSError, ValueError):
            log.critical("Product policy file %s is unreadable/corrupt; failing closed.", self._path())
            return ProductEgressDecision(
                allowed=False,
                product_code=code or "UNKNOWN",
                classification="unclassified",
                reason="product_policy_unreadable",
            )

        if classification in BLOCKED_CLASSIFICATIONS:
            return ProductEgressDecision(
                allowed=False,
                product_code=code,
                classification=classification,
                reason=f"product_classification_{classification}",
            )
        if classification == "standard":
            return ProductEgressDecision(
                allowed=True,
                product_code=code,
                classification="standard",
                reason="product_classification_standard",
            )
        if strict_mode:
            return ProductEgressDecision(
                allowed=False,
                product_code=code or "UNKNOWN",
                classification="unclassified",
                reason="strict_unclassified_product_blocked",
            )
        return ProductEgressDecision(
            allowed=True,
            product_code=code or "UNKNOWN",
            classification="unclassified",
            reason="unclassified_allowed_non_strict",
        )


_default_policy_store: ProductPolicyStore = DiskProductPolicyStore()


def get_default_product_policy_store() -> ProductPolicyStore:
    return _default_policy_store


def set_default_product_policy_store(store: ProductPolicyStore) -> None:
    global _default_policy_store
    _default_policy_store = store
