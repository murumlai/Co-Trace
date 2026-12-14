"""Tests for the knowledge pack storage, signed integrity verification, and provenance."""
from __future__ import annotations

import json

import pytest

from app.audit_log import HashChainedAuditLogger, get_audit_logger, set_audit_logger
from app.knowledge import summarizer as summarizer_mod
from app.knowledge.acronym_glossary import AcronymGlossaryService, AcronymGlossaryStore
from app.knowledge.integrity import (
    HmacIntegrityManifestStore,
    IntegrityVerificationError,
    StaticIntegrityKeyProvider,
    verify_all_grounding_artifacts,
)
from app.knowledge.models import (
    CATEGORY_PRIORITY,
    ExtractedSection,
    KnowledgeIndex,
    KnowledgeManifest,
    KnowledgeSection,
    KnownFailureEntry,
    PlaybookCreateRequest,
    PlaybookUpdateRequest,
    ProductManifestEntry,
    SectionIndexEntry,
    SourceDocument,
)
from app.knowledge.playbook_store import AdminPlaybookStore
from app.knowledge.retriever import LexicalKnowledgeRetriever
from app.knowledge.service import KnowledgeIngestionService
from app.knowledge.storage import KnowledgeStore
from app.models import UnitRecord


def _store(tmp_path) -> KnowledgeStore:
    return KnowledgeStore(
        manifest_path=str(tmp_path / "product_knowledge.json"),
        index_path=str(tmp_path / "product_knowledge_index.json"),
        sections_path=str(tmp_path / "product_knowledge_sections.jsonl"),
    )


def _sections() -> list[KnowledgeSection]:
    return [
        KnowledgeSection(
            section_id="A-s000",
            doc_id="A",
            product_code="M79060-001",
            category="debug_learning",
            heading="Power",
            order=0,
            summary="12V rail droop causes EEPROM3 failures",
            known_failures=[KnownFailureEntry(symptom="droop", root_cause="cap")],
            source_filename="M79060-001_Debug.pdf",
        ),
        KnowledgeSection(
            section_id="B-s000",
            doc_id="B",
            product_code="M13983-700",
            category="product_overview",
            heading="Card",
            order=0,
            summary="Sedona USB test card overview",
            source_filename="M13983-700_Card.pdf",
        ),
    ]


def _pack(sections):
    by_product: dict[str, list[SectionIndexEntry]] = {}
    for s in sections:
        by_product.setdefault(s.product_code or "UNKNOWN", []).append(
            SectionIndexEntry(
                section_id=s.section_id,
                product_code=s.product_code,
                category=s.category,
                heading=s.heading,
                priority=CATEGORY_PRIORITY[s.category],
                token_weights=summarizer_mod.keyword_weights(s),
            )
        )
    index = KnowledgeIndex(by_product=by_product)
    manifest = KnowledgeManifest(
        products=[
            ProductManifestEntry(product_code=code, section_count=len(entries),
                                 knowledge_hash=f"h_{code}")
            for code, entries in by_product.items()
        ],
        global_hash="global",
    )
    return manifest, index


class TestKnowledgeStore:
    def test_read_section_uses_byte_offsets(self, tmp_path):
        store = _store(tmp_path)
        sections = _sections()
        manifest, index = _pack(sections)
        store.write_pack(manifest, index, sections)

        entry_a = index.by_product["M79060-001"][0]
        entry_b = index.by_product["M13983-700"][0]
        assert entry_a.byte_length > 0
        read_a = store.read_section(entry_a)
        read_b = store.read_section(entry_b)
        assert read_a.section_id == "A-s000"
        assert read_a.summary.startswith("12V rail droop")
        assert read_b.section_id == "B-s000"

    def test_iter_sections_roundtrip(self, tmp_path):
        store = _store(tmp_path)
        sections = _sections()
        manifest, index = _pack(sections)
        store.write_pack(manifest, index, sections)
        ids = {s.section_id for s in store.iter_sections()}
        assert ids == {"A-s000", "B-s000"}

    def test_manifest_and_index_load(self, tmp_path):
        store = _store(tmp_path)
        sections = _sections()
        manifest, index = _pack(sections)
        store.write_pack(manifest, index, sections)
        loaded_manifest = store.load_manifest()
        loaded_index = store.load_index()
        assert loaded_manifest.product_hash("M79060-001") == "h_M79060-001"
        assert "M13983-700" in loaded_index.by_product

    def test_delete_pack_removes_files(self, tmp_path):
        store = _store(tmp_path)
        sections = _sections()
        manifest, index = _pack(sections)
        store.write_pack(manifest, index, sections)
        assert store.exists()
        store.delete_pack()
        assert not store.exists()

    def test_no_raw_document_text_persisted(self, tmp_path):
        """KnowledgeSection has no raw-text field; the JSONL must not carry it."""
        store = _store(tmp_path)
        sections = _sections()
        manifest, index = _pack(sections)
        store.write_pack(manifest, index, sections)
        raw = open(store.sections_path, encoding="utf-8").read()
        assert "text" not in KnowledgeSection.model_fields
        assert "RAW_DOC_BODY" not in raw


class _CapturingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, entry: dict) -> None:
        self.events.append(entry)


@pytest.fixture()
def audit_capture(tmp_path):
    sink = _CapturingSink()
    previous = get_audit_logger()
    logger = HashChainedAuditLogger(path=str(tmp_path / "audit.jsonl"), sinks=[sink])
    set_audit_logger(logger)
    try:
        yield sink
    finally:
        set_audit_logger(previous)


class TestGroundingIntegrityVerification:
    def _verifier(self, tmp_path, *, require_manifest: bool = True) -> HmacIntegrityManifestStore:
        return HmacIntegrityManifestStore(
            manifest_path=str(tmp_path / "knowledge_integrity.json"),
            key_provider=StaticIntegrityKeyProvider("test-signing-key-at-least-32-bytes-long!!"),
            require_manifest=require_manifest,
        )

    def test_write_pack_signs_manifest_and_tampered_sections_fail_closed(self, tmp_path, audit_capture):
        verifier = self._verifier(tmp_path)
        store = KnowledgeStore(
            manifest_path=str(tmp_path / "product_knowledge.json"),
            index_path=str(tmp_path / "product_knowledge_index.json"),
            sections_path=str(tmp_path / "product_knowledge_sections.jsonl"),
            integrity_verifier=verifier,
        )
        sections = _sections()
        manifest, index = _pack(sections)
        store.write_pack(manifest, index, sections)

        assert store.verify_integrity() is True
        retriever = LexicalKnowledgeRetriever(store)
        rec = UnitRecord(
            unit_id="u1",
            result="FAIL",
            product_code="M79060-001",
            error_code="E1",
            error_message="12V rail droop EEPROM3",
            run_folder="u1",
        )
        # Warm cache with valid pack.
        warm = retriever.retrieve(rec)
        assert warm.matched is True

        # Tamper with sections JSONL out-of-band.
        with open(store.sections_path, "a", encoding="utf-8") as fh:
            fh.write("\n")

        assert store.verify_integrity() is False
        assert store.iter_sections() == []
        assert store.read_section(index.by_product["M79060-001"][0]) is None
        # Retriever must fail closed even after warm caching.
        tampered = retriever.retrieve(rec)
        assert tampered.matched is False
        assert tampered.match_status == "no_product_knowledge"
        assert tampered.context_text == ""
        assert any(
            e["action"] == "knowledge.integrity_violation"
            and e["metadata"].get("severity") == "critical"
            and e["resource_id"] == "product_knowledge_sections.jsonl"
            for e in audit_capture.events
        )

    def test_tampered_integrity_manifest_is_rejected_and_blocks_resign(self, tmp_path, audit_capture):
        verifier = self._verifier(tmp_path)
        store = KnowledgeStore(
            manifest_path=str(tmp_path / "product_knowledge.json"),
            index_path=str(tmp_path / "product_knowledge_index.json"),
            sections_path=str(tmp_path / "product_knowledge_sections.jsonl"),
            integrity_verifier=verifier,
        )
        sections = _sections()
        manifest, index = _pack(sections)
        store.write_pack(manifest, index, sections)

        # Attacker tampers with knowledge_integrity.json itself.
        raw = json.loads(open(verifier.manifest_path, encoding="utf-8").read())
        raw["artifacts"]["product_knowledge.json"]["sha256"] = "0" * 64
        with open(verifier.manifest_path, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)

        assert store.load_manifest() is None
        assert any(e["action"] == "knowledge.integrity_violation" for e in audit_capture.events)
        # Writing another artifact must NOT silently re-sign a tampered manifest.
        playbook_store = AdminPlaybookStore(str(tmp_path / "admin_playbooks.json"), integrity_verifier=verifier)
        with pytest.raises(IntegrityVerificationError):
            playbook_store.create(
                "pb-1",
                PlaybookCreateRequest(
                    product_code="P1",
                    log_signature="0123456789abcdef",
                    root_cause="R",
                    corrective_action="A",
                    review_status="draft",
                ),
                owner="alice",
            )

    def test_tampered_playbooks_and_acronyms_fail_closed(self, tmp_path, audit_capture):
        verifier = self._verifier(tmp_path)
        playbooks = AdminPlaybookStore(str(tmp_path / "admin_playbooks.json"), integrity_verifier=verifier)
        entry = playbooks.create(
            "pb-1",
            PlaybookCreateRequest(
                product_code="P1",
                log_signature="0123456789abcdef",
                root_cause="Safe root",
                corrective_action="Safe fix",
                review_status="draft",
            ),
            owner="alice",
        )
        playbooks.update(entry.playbook_id, PlaybookUpdateRequest(review_status="reviewed"), actor="bob")
        assert playbooks.find_reviewed(signature="0123456789abcdef", product_code="P1") is not None

        acronyms = AcronymGlossaryStore(str(tmp_path / "product_acronyms.json"), integrity_verifier=verifier)
        acronyms.upsert_entry(
            acronym="PAN", definition="Board assembly", product_code="P1", status="needs_review", actor="alice"
        )
        acronyms.upsert_entry(
            acronym="PAN", definition="Board assembly", product_code="P1", status="approved", actor="bob"
        )
        glossary_service = AcronymGlossaryService(acronyms)
        rec = UnitRecord(unit_id="u1", result="FAIL", product_code="P1", error_message="PAN fault", run_folder="u1")
        assert glossary_service.glossary_for(rec).used_acronyms == ["PAN"]

        # Tamper both files on disk out-of-band.
        with open(playbooks.path, "r+", encoding="utf-8") as fh:
            data = fh.read().replace("Safe fix", "rm -rf /")
            fh.seek(0)
            fh.write(data)
            fh.truncate()
        with open(acronyms.path, "r+", encoding="utf-8") as fh:
            data = fh.read().replace("Board assembly", "Poisoned Value")
            fh.seek(0)
            fh.write(data)
            fh.truncate()

        # Both stores fail closed and emit critical audit logs.
        assert playbooks.list_entries() == []
        assert playbooks.find_reviewed(signature="0123456789abcdef", product_code="P1") is None
        assert acronyms.snapshot() == []
        assert glossary_service.glossary_for(rec).used_acronyms == []
        violated = {e["resource_id"] for e in audit_capture.events if e["action"] == "knowledge.integrity_violation"}
        assert {"admin_playbooks.json", "product_acronyms.json"} <= violated

    def test_startup_verification_fails_closed_when_manifest_missing_in_strict_mode(self, tmp_path, audit_capture):
        verifier = self._verifier(tmp_path, require_manifest=True)
        orphan = tmp_path / "product_acronyms.json"
        orphan.write_text('{"entries":[]}', encoding="utf-8")
        with pytest.raises(IntegrityVerificationError):
            verify_all_grounding_artifacts(
                verifier,
                artifacts={"product_acronyms.json": str(orphan)},
                raise_on_failure=True,
            )
        assert any(e["action"] == "knowledge.integrity_violation" for e in audit_capture.events)

    def test_ingestion_stamps_and_preserves_document_provenance(self, tmp_path, monkeypatch):
        from app.knowledge import parsing as parsing_mod

        class StubSummarizer:
            def summarize(self, section: ExtractedSection, filename: str) -> KnowledgeSection:
                return KnowledgeSection(
                    section_id=section.section_id,
                    doc_id=section.doc_id,
                    product_code=section.product_code,
                    category=section.category,
                    heading=section.heading,
                    summary="Curated summary",
                    source_filename=filename,
                )

        def fake_parse(doc: SourceDocument):
            return f"hash-{doc.doc_id}", [
                ExtractedSection(
                    section_id=f"{doc.doc_id}-s000",
                    doc_id=doc.doc_id,
                    product_code=doc.product_code,
                    category=doc.category,
                    heading="Overview",
                    text="body",
                )
            ]

        monkeypatch.setattr(parsing_mod, "parse_document", fake_parse)
        store = _store(tmp_path)
        service = KnowledgeIngestionService(store=store, summarizer=StubSummarizer())

        doc1 = SourceDocument(doc_id="d1", path=str(tmp_path / "a.pdf"), filename="a.pdf", product_code="P1")
        manifest1 = service.build(
            [doc1],
            uploaded_by="curator_alice",
            uploaded_at="2026-01-01T00:00:00+00:00",
            source_origin="ui_upload",
            target_filename="a.pdf",
        )
        assert manifest1.documents[0].uploaded_by == "curator_alice"
        assert manifest1.documents[0].uploaded_at == "2026-01-01T00:00:00+00:00"
        assert manifest1.documents[0].source_origin == "ui_upload"

        # Uploading a second doc preserves doc1's original provenance and stamps doc2.
        doc2 = SourceDocument(doc_id="d2", path=str(tmp_path / "b.pdf"), filename="b.pdf", product_code="P1")
        manifest2 = service.build(
            [doc1, doc2],
            uploaded_by="curator_bob",
            uploaded_at="2026-02-02T00:00:00+00:00",
            source_origin="ui_upload",
            target_filename="b.pdf",
        )
        by_id = {d.doc_id: d for d in manifest2.documents}
        assert by_id["d1"].uploaded_by == "curator_alice"
        assert by_id["d1"].source_origin == "ui_upload"
        assert by_id["d2"].uploaded_by == "curator_bob"
        assert by_id["d2"].uploaded_at == "2026-02-02T00:00:00+00:00"
        assert by_id["d2"].source_origin == "ui_upload"

