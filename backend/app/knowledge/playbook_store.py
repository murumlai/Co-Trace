"""Atomic persistence for admin-authored known-failure playbooks."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone

from ..config import settings
from .integrity import GroundingIntegrityVerifier, resolve_integrity_verifier
from .models import (
    AdminPlaybookEntry,
    MakerCheckerViolationError,
    PlaybookCreateRequest,
    PlaybookRevision,
    PlaybookUpdateRequest,
    RevisionNotFoundError,
    actors_match,
)

_PLAYBOOK_CONTENT_FIELDS: tuple[str, ...] = (
    "product_code",
    "log_signature",
    "symptom",
    "failing_step",
    "root_cause",
    "corrective_action",
    "station_check",
    "confidence",
    "applies_to",
)


def _snapshot_playbook(entry: AdminPlaybookEntry, *, recorded_at: str, recorded_by: str | None) -> PlaybookRevision:
    return PlaybookRevision(
        version=entry.version,
        recorded_at=recorded_at,
        recorded_by=recorded_by,
        product_code=entry.product_code,
        log_signature=entry.log_signature,
        symptom=entry.symptom,
        failing_step=entry.failing_step,
        root_cause=entry.root_cause,
        corrective_action=entry.corrective_action,
        station_check=entry.station_check,
        confidence=entry.confidence,
        applies_to=entry.applies_to,
        review_status=entry.review_status,
        created_by=entry.created_by,
        updated_by=entry.updated_by,
        approved_by=entry.approved_by,
        approved_at=entry.approved_at,
    )


def _has_content_changes(entry: AdminPlaybookEntry, updates: dict[str, object]) -> bool:
    for field in _PLAYBOOK_CONTENT_FIELDS:
        if field in updates and updates[field] != getattr(entry, field):
            return True
    return False


class AdminPlaybookStore:
    def __init__(
        self,
        path: str | None = None,
        *,
        integrity_verifier: GroundingIntegrityVerifier | None = None,
    ) -> None:
        self.path = path or settings.PRODUCT_KNOWLEDGE_PLAYBOOKS_FILE
        self._lock = threading.Lock()
        self._verifier: GroundingIntegrityVerifier = resolve_integrity_verifier(
            self.path, integrity_verifier
        )

    @property
    def integrity_verifier(self) -> GroundingIntegrityVerifier:
        return self._verifier

    def verify_integrity(self) -> bool:
        return self._verifier.verify_artifact(self.path, key="admin_playbooks.json")

    def list_entries(
        self,
        *,
        product_code: str | None = None,
        review_status: str | None = None,
    ) -> list[AdminPlaybookEntry]:
        with self._lock:
            entries = self._load()
        return [
            entry for entry in entries
            if (not product_code or entry.product_code.casefold() == product_code.casefold())
            and (not review_status or entry.review_status == review_status)
        ]

    def create(
        self,
        playbook_id: str,
        request: PlaybookCreateRequest,
        *,
        owner: str,
    ) -> AdminPlaybookEntry:
        creator = (owner or "").strip()
        if request.review_status == "reviewed":
            raise MakerCheckerViolationError(
                "Self-approval is not allowed: create playbooks in 'draft' status and have a different reviewer approve them."
            )
        now = datetime.now(timezone.utc).isoformat()
        entry = AdminPlaybookEntry(
            playbook_id=playbook_id,
            owner=creator,
            created_by=creator or None,
            updated_by=creator or None,
            approved_by=None,
            approved_at=None,
            version=1,
            history=[],
            created_at=now,
            updated_at=now,
            **request.model_dump(),
        )
        with self._lock:
            entries = self._load()
            entries.append(entry)
            self._save(entries)
        return entry

    def update(
        self,
        playbook_id: str,
        request: PlaybookUpdateRequest,
        *,
        actor: str | None = None,
    ) -> AdminPlaybookEntry | None:
        actor_id = (actor or "").strip() or None
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            entries = self._load()
            for index, entry in enumerate(entries):
                if entry.playbook_id != playbook_id:
                    continue
                updates = request.model_dump(exclude_none=True)
                content_changed = _has_content_changes(entry, updates)
                explicit_status = updates.get("review_status")
                target_status = explicit_status if explicit_status is not None else entry.review_status

                if target_status == "reviewed" and (entry.review_status != "reviewed" or content_changed):
                    if content_changed:
                        if explicit_status == "reviewed":
                            raise MakerCheckerViolationError(
                                "Self-approval is not allowed: content edits cannot be approved in the same request."
                            )
                        # Editing a reviewed playbook automatically demotes it back to draft.
                        target_status = "draft"
                        updates["review_status"] = "draft"
                    else:
                        if not actor_id:
                            raise MakerCheckerViolationError(
                                "An authenticated reviewer identity is required to approve a playbook."
                            )
                        creator = entry.created_by or entry.owner
                        if actors_match(actor_id, creator) or actors_match(actor_id, entry.updated_by):
                            raise MakerCheckerViolationError(
                                "Maker-checker violation: approver must differ from the playbook creator and last editor."
                            )

                revision = _snapshot_playbook(entry, recorded_at=now, recorded_by=actor_id)
                new_history = [*entry.history, revision]
                updates["history"] = new_history
                updates["version"] = entry.version + 1
                updates["updated_at"] = now

                if target_status == "reviewed" and entry.review_status != "reviewed":
                    # Approval preserves updated_by (content author) so approved_by != updated_by holds.
                    updates["approved_by"] = actor_id
                    updates["approved_at"] = now
                else:
                    if actor_id is not None:
                        updates["updated_by"] = actor_id
                    if target_status != "reviewed":
                        updates["approved_by"] = None
                        updates["approved_at"] = None

                entries[index] = entry.model_copy(update=updates)
                self._save(entries)
                return entries[index]
        return None

    def retire(self, playbook_id: str, *, actor: str | None = None) -> AdminPlaybookEntry | None:
        return self.update(playbook_id, PlaybookUpdateRequest(review_status="retired"), actor=actor)

    def rollback(
        self,
        playbook_id: str,
        target_version: int,
        *,
        actor: str | None = None,
    ) -> AdminPlaybookEntry | None:
        actor_id = (actor or "").strip() or None
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            entries = self._load()
            for index, entry in enumerate(entries):
                if entry.playbook_id != playbook_id:
                    continue
                target = next((rev for rev in entry.history if rev.version == target_version), None)
                if target is None:
                    raise RevisionNotFoundError(
                        f"Playbook '{playbook_id}' has no revision version {target_version}."
                    )
                revision = _snapshot_playbook(entry, recorded_at=now, recorded_by=actor_id)
                restored_fields = {
                    field: getattr(target, field)
                    for field in _PLAYBOOK_CONTENT_FIELDS
                }
                # Rollback returns the playbook to draft so a distinct checker must re-approve it.
                restored_fields.update({
                    "review_status": "draft",
                    "updated_by": actor_id or entry.updated_by,
                    "approved_by": None,
                    "approved_at": None,
                    "updated_at": now,
                    "version": entry.version + 1,
                    "history": [*entry.history, revision],
                })
                entries[index] = entry.model_copy(update=restored_fields)
                self._save(entries)
                return entries[index]
        return None

    def find_reviewed(
        self,
        *,
        signature: str,
        product_code: str | None,
    ) -> AdminPlaybookEntry | None:
        if not product_code:
            return None
        return next(
            (
                entry for entry in self.list_entries(
                    product_code=product_code,
                    review_status="reviewed",
                )
                if entry.log_signature.casefold() == signature.casefold()
            ),
            None,
        )

    def _load(self) -> list[AdminPlaybookEntry]:
        if not os.path.exists(self.path):
            return []
        if not self._verifier.verify_artifact(self.path, key="admin_playbooks.json"):
            return []
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            return [AdminPlaybookEntry.model_validate(item) for item in data.get("entries", [])]
        except (OSError, json.JSONDecodeError, ValueError):
            return []

    def _save(self, entries: list[AdminPlaybookEntry]) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="playbooks.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"schema_version": 1, "entries": [entry.model_dump() for entry in entries]},
                    handle,
                    ensure_ascii=True,
                    separators=(",", ":"),
                )
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)
        self._verifier.sign_artifact(self.path, key="admin_playbooks.json")