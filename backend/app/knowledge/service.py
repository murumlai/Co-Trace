"""Knowledge-pack ingestion: scan -> parse -> summarize -> write artifacts.

The service is deliberately thin over the parsing/summarizer/storage modules so
it can be driven from either the build script or the Knowledge UI routes.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from ..audit_log import get_audit_logger
from ..config import settings
from ..product_policy import ProductPolicyStore, get_default_product_policy_store
from ..redaction import check_egress_safe
from . import parsing, summarizer as summarizer_mod
from .models import (
    CATEGORY_PRIORITY,
    KnowledgeIndex,
    KnowledgeManifest,
    KnowledgeSection,
    ProductManifestEntry,
    SectionIndexEntry,
    SourceDocument,
    SourceDocumentMeta,
    StagedDocumentRecord,
    StagedSectionPreview,
)
from .storage import KnowledgeStore
from .summarizer import LlmSectionSummarizer, ProductKnowledgeError, redact_extracted_section

log = logging.getLogger("cotrace.knowledge")

IngestionProgress = Callable[[int, int, str], None]

_SCHEMA_VERSION = 2


class KnowledgeIngestionService:
    """Builds the repo-root knowledge pack from supporting product documents."""

    def __init__(
        self,
        store: KnowledgeStore | None = None,
        summarizer: LlmSectionSummarizer | None = None,
        product_policy: ProductPolicyStore | None = None,
    ) -> None:
        self._store = store or KnowledgeStore()
        self._summarizer = summarizer or LlmSectionSummarizer()
        self._product_policy = product_policy

    @property
    def store(self) -> KnowledgeStore:
        return self._store

    def rebuild(
        self,
        progress: IngestionProgress | None = None,
        *,
        triggered_by: str | None = None,
    ) -> KnowledgeManifest:
        """Rebuild the pack from the configured source directories."""
        docs = parsing.scan_source_documents()
        return self.build(
            docs,
            progress=progress,
            uploaded_by=triggered_by,
            source_origin="rebuild",
        )

    def build(
        self,
        docs: list[SourceDocument],
        progress: IngestionProgress | None = None,
        *,
        uploaded_by: str | None = None,
        uploaded_at: str | None = None,
        source_origin: str | None = None,
        target_filename: str | None = None,
    ) -> KnowledgeManifest:
        existing_manifest = self._store.load_manifest()
        existing_by_id: dict[str, SourceDocumentMeta] = {
            m.doc_id: m for m in (existing_manifest.documents if existing_manifest else [])
        }
        now = uploaded_at or _now()
        sections: list[KnowledgeSection] = []
        doc_metas: list[SourceDocumentMeta] = []
        warnings: list[str] = []
        total = len(docs)
        if progress:
            progress(0, total, f"Ingesting {total} document(s)")

        for i, doc in enumerate(docs, start=1):
            prior = existing_by_id.get(doc.doc_id)
            is_target = bool(
                target_filename
                and doc.filename.casefold() == target_filename.casefold()
            )
            if is_target:
                doc_uploaded_by = doc.uploaded_by or uploaded_by
                doc_uploaded_at = doc.uploaded_at or now
                doc_source_origin = doc.source_origin or source_origin or "ui_upload"
            elif prior is not None and (prior.uploaded_by or prior.uploaded_at or prior.source_origin):
                doc_uploaded_by = doc.uploaded_by or prior.uploaded_by or uploaded_by
                doc_uploaded_at = doc.uploaded_at or prior.uploaded_at or now
                doc_source_origin = doc.source_origin or prior.source_origin or source_origin or "directory_scan"
            else:
                doc_uploaded_by = doc.uploaded_by or uploaded_by or "system"
                doc_uploaded_at = doc.uploaded_at or now
                doc_source_origin = doc.source_origin or source_origin or "directory_scan"

            meta = SourceDocumentMeta(
                doc_id=doc.doc_id,
                filename=doc.filename,
                product_code=doc.product_code,
                product_family_code=doc.product_family_code,
                category=doc.category,
                size_bytes=doc.size_bytes,
                source_root=doc.source_root,
                uploaded_by=doc_uploaded_by,
                uploaded_at=doc_uploaded_at,
                source_origin=doc_source_origin,
                warnings=list(doc.warnings),
            )
            try:
                content_hash, parsed_sections = parsing.parse_document(doc)
            except ProductKnowledgeError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad doc must not kill the build
                msg = f"{doc.filename}: parse failed ({type(exc).__name__}: {exc})."
                log.warning(msg)
                if total == 1:
                    raise ProductKnowledgeError(msg) from exc
                meta.warnings.append(msg)
                warnings.append(msg)
                doc_metas.append(meta)
                if progress:
                    progress(i, total, f"Skipped {doc.filename}")
                continue

            meta.content_hash = content_hash
            if progress:
                progress(i - 1, total, f"Summarizing {doc.filename} ({len(parsed_sections)} sections)")
            doc_sections = self._summarize_sections(doc, parsed_sections, warnings, meta, progress)
            meta.section_count = len(doc_sections)
            sections.extend(doc_sections)
            doc_metas.append(meta)
            if progress:
                progress(i, total, f"Ingested {doc.filename}")

        manifest = self._build_manifest(doc_metas, sections, warnings)
        index = self._build_index(sections)
        self._store.write_pack(manifest, index, sections)
        if progress:
            progress(total, total, f"Wrote knowledge pack ({len(sections)} sections)")
        log.info(
            "Knowledge ingestion complete: %s docs, %s sections, %s products.",
            len(doc_metas), len(sections), len(manifest.products),
        )
        return manifest

    def remove_document(self, doc_id: str) -> tuple[KnowledgeManifest | None, bool]:
        """Prune one document and its sections from the existing pack.

        Remaining sections are already curated, so this needs no LLM and works
        even when no summarization backend is available. Returns the rewritten
        manifest and whether anything was removed.
        """
        manifest = self._store.load_manifest()
        if manifest is None:
            return None, False
        remaining_metas = [m for m in manifest.documents if m.doc_id != doc_id]
        if len(remaining_metas) == len(manifest.documents):
            return manifest, False
        remaining_sections = [s for s in self._store.iter_sections() if s.doc_id != doc_id]
        warnings = [w for meta in remaining_metas for w in meta.warnings]
        new_manifest = self._build_manifest(remaining_metas, remaining_sections, warnings)
        index = self._build_index(remaining_sections)
        self._store.write_pack(new_manifest, index, remaining_sections)
        log.info("Pruned document %s from knowledge pack.", doc_id)
        return new_manifest, True

    # --- internals -----------------------------------------------------------

    def _summarize_sections(
        self,
        doc: SourceDocument,
        parsed_sections: list,
        warnings: list[str],
        meta: SourceDocumentMeta,
        progress: IngestionProgress | None = None,
    ) -> list[KnowledgeSection]:
        policy = self._product_policy if self._product_policy is not None else get_default_product_policy_store()
        decision = policy.check_ai_egress(doc.product_code)
        if not decision.allowed:
            log.warning(
                "Blocked LLM summarization for document %s (product=%s, classification=%s, reason=%s).",
                doc.filename,
                decision.product_code,
                decision.classification,
                decision.reason,
            )
            try:
                get_audit_logger().record(
                    action="ai.egress_blocked",
                    outcome="denied",
                    resource_type="knowledge_document",
                    resource_id=doc.filename,
                    actor_id=meta.uploaded_by or "system",
                    actor_login=meta.uploaded_by or "system",
                    metadata={
                        "product_code": decision.product_code,
                        "classification": decision.classification,
                        "reason": decision.reason,
                    },
                )
            except Exception:  # noqa: BLE001
                log.exception("Failed to emit knowledge ai.egress_blocked audit record for %s", doc.filename)
            raise ProductKnowledgeError(
                f"LLM summarization is blocked for product '{decision.product_code}' "
                f"(classification: {decision.classification})."
            )
        out: list[KnowledgeSection] = []
        total = len(parsed_sections)
        for i, section in enumerate(parsed_sections, start=1):
            try:
                curated = self._summarizer.summarize(section, doc.filename)
            except ProductKnowledgeError:
                raise
            except Exception as exc:  # noqa: BLE001 - skip a bad section, keep going
                msg = f"{doc.filename} [{section.section_id}]: summarize failed ({type(exc).__name__})."
                log.warning(msg)
                warnings.append(msg)
                meta.warnings.append(msg)
                continue
            curated.keywords = summarizer_mod.derive_keywords(curated)
            curated.product_family_code = doc.product_family_code
            out.append(curated)
            if progress:
                progress(i, total, f"Summarized {doc.filename} section {i}/{total}")
        return out

    def _build_manifest(
        self,
        doc_metas: list[SourceDocumentMeta],
        sections: list[KnowledgeSection],
        warnings: list[str],
    ) -> KnowledgeManifest:
        by_product: dict[str, list[KnowledgeSection]] = {}
        for section in sections:
            by_product.setdefault(section.product_code or "UNKNOWN", []).append(section)

        docs_by_product: dict[str, set[str]] = {}
        for meta in doc_metas:
            docs_by_product.setdefault(meta.product_code or "UNKNOWN", set()).add(meta.doc_id)

        products: list[ProductManifestEntry] = []
        for product_code in sorted(set(by_product) | set(docs_by_product)):
            prod_sections = by_product.get(product_code, [])
            category_counts: dict[str, int] = {}
            for section in prod_sections:
                category_counts[section.category] = category_counts.get(section.category, 0) + 1
            products.append(
                ProductManifestEntry(
                    product_code=product_code,
                    document_count=len(docs_by_product.get(product_code, set())),
                    section_count=len(prod_sections),
                    category_counts=category_counts,
                    knowledge_hash=_product_hash(prod_sections),
                )
            )

        category_counts_global: dict[str, int] = {}
        for section in sections:
            category_counts_global[section.category] = (
                category_counts_global.get(section.category, 0) + 1
            )

        return KnowledgeManifest(
            schema_version=_SCHEMA_VERSION,
            generated_at=_now(),
            summary_model=settings.PRODUCT_KNOWLEDGE_SUMMARY_MODEL,
            global_hash=_global_hash(products),
            products=products,
            documents=doc_metas,
            category_counts=category_counts_global,
            warnings=warnings,
        )

    def _build_index(self, sections: list[KnowledgeSection]) -> KnowledgeIndex:
        by_product: dict[str, list[SectionIndexEntry]] = {}
        for section in sections:
            key = section.product_code or "UNKNOWN"
            by_product.setdefault(key, []).append(
                SectionIndexEntry(
                    section_id=section.section_id,
                    product_code=section.product_code,
                    product_family_code=section.product_family_code,
                    category=section.category,
                    heading=section.heading,
                    priority=CATEGORY_PRIORITY.get(section.category, 0),
                    token_weights=summarizer_mod.keyword_weights(section),
                )
            )
        return KnowledgeIndex(
            schema_version=_SCHEMA_VERSION, generated_at=_now(), by_product=by_product
        )


def _product_hash(sections: list[KnowledgeSection]) -> str:
    if not sections:
        return ""
    canonical = "\n".join(
        s.model_dump_json(exclude_none=True)
        for s in sorted(sections, key=lambda s: s.section_id)
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _global_hash(products: list[ProductManifestEntry]) -> str:
    basis = "|".join(
        f"{p.product_code}:{p.knowledge_hash}"
        for p in sorted(products, key=lambda p: p.product_code)
    )
    basis = f"{settings.PRODUCT_KNOWLEDGE_SUMMARY_MODEL}|{basis}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StagingNotFoundError(KeyError):
    """Raised when a requested staged document ID does not exist."""


class StagingStateError(RuntimeError):
    """Raised when a staged document is not in a valid state for approval."""


class KnowledgeStagingStore:
    """Two-step staging store for curator preview before AI summarization.

    Documents are parsed, redacted, and checked with ``check_egress_safe()``
    strictly in-process without making any outbound LLM call. Only after an
    authorized curator inspects the scrubbed preview and explicitly approves
    the staged ID is the document promoted to the knowledge docs directory for
    summarization.
    """

    def __init__(self, staging_root: str | None = None, *, max_entries: int = 50) -> None:
        self._explicit_root = staging_root
        self._max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._records: dict[str, tuple[StagedDocumentRecord, str]] = {}

    def _root(self) -> str:
        return self._explicit_root or os.path.join(settings.WORK_DIR, "knowledge_stage")

    def stage_file(
        self,
        staged_path: str,
        *,
        filename: str,
        staged_by: str,
        duplicate_policy: str = "error",
        stage_id: str | None = None,
    ) -> StagedDocumentRecord:
        doc = parsing.describe_document(staged_path, source_root="stage")
        # Override filename to the sanitized target name in case staged_path used a temp name.
        doc = doc.model_copy(
            update={
                "filename": filename,
                "product_code": parsing.extract_product_code(filename),
                "product_family_code": parsing.extract_product_family_code(filename),
                "category": parsing.detect_category(filename),
            }
        )
        _, parsed_sections = parsing.parse_document(doc)
        previews: list[StagedSectionPreview] = []
        total_hits = 0
        all_safe = True
        for section in parsed_sections:
            scrubbed, outcome = redact_extracted_section(section)
            egress = check_egress_safe(scrubbed.text)
            heading_egress = check_egress_safe(scrubbed.heading) if scrubbed.heading else egress
            section_safe = egress.allowed and heading_egress.allowed
            reasons = list(dict.fromkeys([*egress.reasons, *(heading_egress.reasons if scrubbed.heading else ())]))
            total_hits += outcome.hits
            if not section_safe:
                all_safe = False
            previews.append(
                StagedSectionPreview(
                    section_id=scrubbed.section_id,
                    heading=scrubbed.heading,
                    category=scrubbed.category,
                    scrubbed_preview=scrubbed.text,
                    char_count=len(scrubbed.text),
                    redaction_hits=outcome.hits,
                    matched_rules=list(outcome.matched_rules),
                    egress_safe=section_safe,
                    egress_reasons=reasons,
                )
            )

        sid = stage_id or uuid.uuid4().hex
        record = StagedDocumentRecord(
            stage_id=sid,
            filename=filename,
            product_code=doc.product_code,
            product_family_code=doc.product_family_code,
            category=doc.category,
            size_bytes=doc.size_bytes,
            duplicate_policy=duplicate_policy,
            staged_by=staged_by,
            staged_at=_now(),
            status="pending_review",
            total_redaction_hits=total_hits,
            egress_safe=all_safe,
            sections=previews,
        )
        with self._lock:
            self._records[sid] = (record, staged_path)
            while len(self._records) > self._max_entries:
                oldest_id = next(iter(self._records))
                _, old_path = self._records.pop(oldest_id)
                self._cleanup_file(old_path)
        return record.model_copy(deep=True)

    def get(self, stage_id: str) -> StagedDocumentRecord | None:
        with self._lock:
            item = self._records.get(stage_id)
            return item[0].model_copy(deep=True) if item else None

    def approve(
        self,
        stage_id: str,
        *,
        approved_by: str,
        dest_dir: str,
        product_policy: ProductPolicyStore | None = None,
    ) -> tuple[StagedDocumentRecord, str]:
        with self._lock:
            item = self._records.get(stage_id)
            if item is None:
                raise StagingNotFoundError(f"Staged document '{stage_id}' not found.")
            record, staged_path = item
            if record.status != "pending_review":
                raise StagingStateError(
                    f"Staged document '{stage_id}' is already '{record.status}'."
                )
            if not record.egress_safe:
                raise ProductKnowledgeError(
                    f"Staged document '{stage_id}' failed pre-send DLP check and cannot be approved for AI summarization."
                )
            policy = product_policy if product_policy is not None else get_default_product_policy_store()
            decision = policy.check_ai_egress(record.product_code)
            if not decision.allowed:
                raise ProductKnowledgeError(
                    f"LLM summarization is blocked for product '{decision.product_code}' "
                    f"(classification: {decision.classification})."
                )
            if not os.path.isfile(staged_path):
                raise StagingNotFoundError(f"Staged file for '{stage_id}' is no longer present on disk.")
            os.makedirs(dest_dir, exist_ok=True)
            dest_path = os.path.join(dest_dir, record.filename)
            shutil.copyfile(staged_path, dest_path)
            self._cleanup_file(staged_path)
            updated = record.model_copy(
                update={
                    "status": "approved",
                    "approved_by": approved_by,
                    "approved_at": _now(),
                }
            )
            self._records[stage_id] = (updated, dest_path)
            return updated.model_copy(deep=True), dest_path

    def reject(self, stage_id: str) -> bool:
        with self._lock:
            item = self._records.pop(stage_id, None)
            if item is None:
                return False
            _, staged_path = item
            self._cleanup_file(staged_path)
            return True

    def allocate_stage_path(self, filename: str) -> tuple[str, str]:
        sid = uuid.uuid4().hex
        stage_dir = os.path.join(self._root(), sid)
        os.makedirs(stage_dir, exist_ok=True)
        return sid, os.path.join(stage_dir, filename)

    @staticmethod
    def _cleanup_file(path: str) -> None:
        try:
            if path and os.path.isfile(path):
                os.remove(path)
            parent = os.path.dirname(path)
            if parent and os.path.isdir(parent) and not os.listdir(parent):
                os.rmdir(parent)
        except OSError:
            pass

