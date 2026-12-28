from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Callable, ContextManager

from pydantic import BaseModel, ConfigDict, Field

from orbix.database import ProfileRepository, ProfileVersionConflictError
from orbix.domain import BusinessFact, BusinessProfile, EvidenceStatus, FactStatus
from orbix.fact_extraction import fact_values_equivalent, parse_annual_turnover
from orbix.profile_store import ProfileAccessError

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_DOCUMENT_PAGES = 200
MAX_EXTRACTED_CHARACTERS = 1_000_000

_SIGNATURES = {
    ".pdf": lambda content: content.startswith(b"%PDF-"),
    ".png": lambda content: content.startswith(b"\x89PNG\r\n\x1a\n"),
    ".jpg": lambda content: content.startswith(b"\xff\xd8\xff"),
    ".jpeg": lambda content: content.startswith(b"\xff\xd8\xff"),
}
_FIELD_ALIASES = {
    "business_name": {"business name", "name of business"},
    "premises_address": {"address", "premises address", "unit address"},
    "annual_turnover": {"annual turnover", "turnover"},
    "product_category": {"product category", "food category"},
    "production_capacity": {"production capacity", "installed capacity"},
}


class EvidenceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(min_length=1)
    profile_id: str
    profile_version: int = Field(ge=1)
    display_name: str
    storage_key: str
    media_type: str
    file_extension: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size_bytes: int = Field(gt=0, le=MAX_UPLOAD_BYTES)
    status: EvidenceStatus
    linked_fact_ids: list[str] = Field(default_factory=list)
    linked_requirement_ids: list[str] = Field(default_factory=list)
    linked_checklist_ids: list[str] = Field(default_factory=list)
    extraction_note: str | None = None
    review_note: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CandidateFact(BaseModel):
    field_id: str
    value: str
    evidence_id: str
    confidence: float = Field(ge=0, le=1)
    requires_confirmation: bool = True


def prepare_evidence_candidate(
    profile: BusinessProfile, candidate: CandidateFact,
) -> tuple[BusinessProfile, str, dict]:
    old = profile.facts.get(candidate.field_id)
    if old and (old.status is FactStatus.CONTRADICTORY or old.contradicts
                or old.pending_transcript or old.pending_evidence or old.pending_corrections):
        raise ValueError("Resolve the existing fact conflict before adding document candidates.")
    proposed = BusinessFact(
        field_id=candidate.field_id, value=candidate.value, status=FactStatus.EXTRACTED,
        source_type="document_candidate", source_reference=candidate.evidence_id,
        confidence=candidate.confidence, requires_confirmation=True,
        evidence_ids=[candidate.evidence_id], extraction_method="labelled_text_candidate",
    )
    facts = dict(profile.facts)
    equivalent = False
    if old is not None and old.value is not None:
        equivalent = fact_values_equivalent(
            candidate.field_id, old.value, candidate.value,
            left_qualifier=old.value_qualifier,
        )
        if equivalent:
            facts[candidate.field_id] = old.model_copy(update={
                "evidence_ids": list(dict.fromkeys([*old.evidence_ids, candidate.evidence_id])),
            })
            event = "document_fact_equivalent_candidate_linked"
        else:
            facts[candidate.field_id] = old.model_copy(update={
                "status": FactStatus.CONTRADICTORY, "requires_confirmation": True,
                "pending_evidence": proposed,
            })
            event = "evidence_fact_conflict_detected"
    else:
        facts[candidate.field_id] = proposed.model_copy(update={
            "fact_id": old.fact_id if old else proposed.fact_id,
        })
        event = "document_fact_candidate_added"
    return profile.model_copy(update={"facts": facts}), event, {
        "field_id": candidate.field_id, "evidence_id": candidate.evidence_id,
        "candidate_id": proposed.fact_id,
    }


def resolve_evidence_conflict(
    profile: BusinessProfile, field_id: str, *, choose_candidate: bool, reviewer: str,
) -> tuple[BusinessProfile, str, dict]:
    if type(choose_candidate) is not bool or not reviewer.strip():
        raise ValueError("Select an alternative and identify the reviewer.")
    fact = profile.facts.get(field_id)
    if fact is None or fact.status is not FactStatus.CONTRADICTORY or fact.pending_evidence is None \
            or fact.contradicts or fact.pending_transcript or fact.pending_corrections:
        raise ValueError("No reviewable document conflict exists for this fact.")
    candidate = fact.pending_evidence
    chosen = candidate if choose_candidate else fact
    if choose_candidate and fact.value_qualifier == "approximate" \
            and chosen.value_qualifier != "approximate":
        raise ValueError("Select the original approximation, then review the exact turnover separately.")
    value = parse_annual_turnover(chosen.value) if field_id == "annual_turnover" else chosen.value
    now = datetime.now(timezone.utc)
    resolved = chosen.model_copy(update={
        "fact_id": fact.fact_id, "value": value, "status": FactStatus.CONFIRMED,
        "requires_confirmation": False, "pending_evidence": None,
        "confirmed_by": reviewer.strip(), "confirmed_at": now, "recorded_at": now,
    })
    changes = {"facts": {**profile.facts, field_id: resolved}}
    if field_id == "business_name" and isinstance(value, str):
        changes["business_name"] = value
    return profile.model_copy(update=changes), "evidence_fact_conflict_resolved", {
        "field_id": field_id, "candidate_id": candidate.fact_id,
        "action": "candidate_confirmed" if choose_candidate else "existing_confirmed",
        "reviewer": reviewer.strip(), "reviewed_at": now.isoformat(),
        "existing_source_reference": fact.source_reference,
        "candidate_source_reference": candidate.source_reference,
    }


class EvidenceIntakeResult(BaseModel):
    record: EvidenceRecord
    extracted_text: str = ""
    candidate_facts: list[CandidateFact] = Field(default_factory=list)
    duplicate: bool = False


class EvidenceService:
    def __init__(
        self,
        repository: ProfileRepository,
        storage_dir: Path,
        max_upload_bytes: int = MAX_UPLOAD_BYTES,
    ) -> None:
        self.repository = repository
        self.storage_dir = storage_dir.resolve()
        self.max_upload_bytes = max_upload_bytes
        self.storage_dir.mkdir(parents=True, exist_ok=True)

    def ingest(
        self,
        filename: str,
        content: bytes,
        profile_id: str,
        profile_version: int,
        media_type: str | None = None,
        *,
        persist_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> EvidenceIntakeResult:
        self.repository.validate_evidence_target(profile_id)
        extension = Path(filename).suffix.lower()
        if extension not in _SIGNATURES:
            raise ValueError("Only PDF, JPG, JPEG, and PNG files are accepted.")
        if not content:
            raise ValueError("The uploaded file is empty.")
        if len(content) > self.max_upload_bytes:
            raise ValueError(
                f"The uploaded file exceeds the {self.max_upload_bytes / (1024 * 1024):g} MB limit."
            )
        if not _SIGNATURES[extension](content):
            raise ValueError("The file contents do not match the selected file type.")

        digest = hashlib.sha256(content).hexdigest()
        existing = self.repository.find_evidence_by_hash(digest)
        if existing:
            if existing.get("profile_id") != profile_id:
                raise ValueError("This document could not be added to this profile.")
            return EvidenceIntakeResult(
                record=EvidenceRecord.model_validate(existing),
                duplicate=True,
            )

        display_name = safe_download_filename(filename, extension)
        storage_key = f"{uuid.uuid4().hex}{extension}"
        destination = self._resolve_storage_key(storage_key)
        text, status, note = _extract_text(content, extension)
        record = EvidenceRecord(
            evidence_id=str(uuid.uuid4()),
            profile_id=profile_id,
            profile_version=profile_version,
            display_name=display_name,
            storage_key=storage_key,
            media_type=_media_type(extension),
            file_extension=extension,
            sha256=digest,
            size_bytes=len(content),
            status=status,
            extraction_note=note,
        )
        with destination.open("xb") as file:
            file.write(content)
        try:
            if persist_guard is None:
                self.repository.add_evidence_record(record.model_dump(mode="json"))
            else:
                self.repository.add_evidence_record(record.model_dump(mode="json"), persist_guard=persist_guard)
        except sqlite3.IntegrityError:
            destination.unlink(missing_ok=True)
            duplicate = self.repository.find_evidence_by_hash(digest)
            if duplicate is None:
                raise
            if duplicate.get("profile_id") != profile_id:
                raise ValueError("This document could not be added to this profile.")
            return EvidenceIntakeResult(
                record=EvidenceRecord.model_validate(duplicate),
                duplicate=True,
            )
        except (sqlite3.Error, ProfileAccessError, ProfileVersionConflictError, ValueError):
            destination.unlink(missing_ok=True)
            raise
        return EvidenceIntakeResult(
            record=record,
            extracted_text=text,
            candidate_facts=extract_candidate_facts(text, record.evidence_id),
        )

    def list_records(self) -> list[EvidenceRecord]:
        return [
            EvidenceRecord.model_validate(record)
            for record in self.repository.list_evidence_records()
        ]

    def get_record(self, evidence_id: str) -> EvidenceRecord:
        record = self.repository.get_evidence_record(evidence_id)
        if record is None:
            raise ValueError(f"Evidence '{evidence_id}' does not exist.")
        return EvidenceRecord.model_validate(record)

    def preview_text(self, evidence_id: str) -> str:
        record = self.get_record(evidence_id)
        content = self.read_file(record)
        text, _, _ = _extract_text(content, record.file_extension)
        return text

    def read_file(self, record: EvidenceRecord) -> bytes:
        stored = self.repository.get_evidence_record(record.evidence_id)
        if (
            stored is None or stored.get("profile_id") != record.profile_id
            or stored.get("storage_key") != record.storage_key
            or stored.get("sha256") != record.sha256
        ):
            raise ValueError("Evidence is unavailable.")
        content = self._resolve_storage_key(record.storage_key).read_bytes()
        if hashlib.sha256(content).hexdigest() != stored["sha256"]:
            raise ValueError("Evidence content failed its integrity check.")
        return content

    def update_review(
        self,
        evidence_id: str,
        status: EvidenceStatus,
        review_note: str,
        *,
        expected_updated_at: datetime | None = None,
        reviewer: str | None = None,
        persist_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> EvidenceRecord:
        if status is EvidenceStatus.CONFIRMED and not review_note.strip():
            raise ValueError("A review note is required before confirming evidence.")
        record = self.get_record(evidence_id)
        updated = record.model_copy(
            update={
                "status": status,
                "review_note": review_note.strip() or None,
                "updated_at": datetime.now(timezone.utc),
            }
        )
        saved = self.repository.update_evidence_record(
            evidence_id,
            updated.model_dump(mode="json"),
            "evidence_review_updated",
            expected_updated_at=expected_updated_at,
            reviewer=reviewer,
            persist_guard=persist_guard,
        )
        return EvidenceRecord.model_validate(saved)

    def review_history(self, evidence_id: str) -> list[dict]:
        return self.repository.list_evidence_review_history(evidence_id)

    def link_fact(self, evidence_id: str, fact_id: str) -> EvidenceRecord:
        if not fact_id.strip():
            raise ValueError("A fact identifier is required.")
        record = self.repository.add_evidence_fact_link(
            evidence_id,
            fact_id,
        )
        return EvidenceRecord.model_validate(record)

    def link_requirement(self, evidence_id: str, requirement_id: str) -> EvidenceRecord:
        record = self.repository.add_evidence_requirement_link(evidence_id, requirement_id)
        return EvidenceRecord.model_validate(record)

    def _resolve_storage_key(self, storage_key: str) -> Path:
        if Path(storage_key).name != storage_key or PureWindowsPath(storage_key).name != storage_key:
            raise ValueError("Invalid evidence storage key.")
        candidate = (self.storage_dir / storage_key).resolve()
        if candidate.parent != self.storage_dir:
            raise ValueError("Evidence path escapes the private storage directory.")
        return candidate


def extract_candidate_facts(text: str, evidence_id: str) -> list[CandidateFact]:
    candidates: list[CandidateFact] = []
    aliases = {
        alias: field_id
        for field_id, values in _FIELD_ALIASES.items()
        for alias in values
    }
    for line in text.splitlines():
        match = re.match(r"^\s*([^:=]{1,80})\s*[:=]\s*(.{1,240})\s*$", line)
        if match is None:
            continue
        field_id = aliases.get(match.group(1).strip().lower())
        if field_id:
            candidates.append(
                CandidateFact(
                    field_id=field_id,
                    value=match.group(2).strip(),
                    evidence_id=evidence_id,
                    confidence=0.6,
                )
            )
    return candidates


def safe_download_filename(filename: str, extension: str) -> str:
    if extension not in _SIGNATURES:
        raise ValueError("Unsupported evidence file type.")
    basename = PureWindowsPath(filename).name
    cleaned = "".join(
        "_" if character in '<>:"|?*' else character
        for character in basename
        if not unicodedata.category(character).startswith("C") and character not in "/\\"
    )
    if cleaned.lower().endswith(extension):
        cleaned = cleaned[:-len(extension)]
    cleaned = cleaned.strip(" .")
    reserved = {"CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$"} | {
        f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789¹²³"
    }
    if not cleaned or cleaned.split(".", 1)[0].rstrip(" ").upper() in reserved:
        cleaned = "document"
    limit = 180 - len(extension.encode("utf-8"))
    cleaned = cleaned.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .")
    return (cleaned or "document") + extension


def _media_type(extension: str) -> str:
    return {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }[extension]


def _extract_text(content: bytes, extension: str) -> tuple[str, EvidenceStatus, str | None]:
    import pymupdf

    try:
        document = pymupdf.open(stream=content, filetype=extension.lstrip("."))
    except (pymupdf.FileDataError, ValueError) as error:
        raise ValueError("The uploaded document is malformed or unreadable.") from error

    with document:
        if document.page_count > MAX_DOCUMENT_PAGES:
            raise ValueError(f"Documents may contain at most {MAX_DOCUMENT_PAGES} pages.")
        extracted: list[str] = []
        ocr_failed = False
        for page in document:
            page_text = page.get_text()
            if not page_text.strip():
                try:
                    text_page = page.get_textpage_ocr(language="eng")
                    page_text = text_page.extractText()
                except RuntimeError:
                    ocr_failed = True
            if page_text.strip():
                extracted.append(page_text)
            if sum(map(len, extracted)) > MAX_EXTRACTED_CHARACTERS:
                raise ValueError("Extracted text exceeds the supported size limit.")
        text = "\n".join(extracted)[:MAX_EXTRACTED_CHARACTERS]
    if not text.strip():
        note = (
            "No text could be extracted. Local Tesseract OCR may be required for scanned documents."
            if ocr_failed or extension != ".pdf"
            else "The document contains no extractable text."
        )
        return "", EvidenceStatus.UNREADABLE, note
    note = (
        "Some pages may require local OCR; extracted text is a candidate for human review."
        if ocr_failed
        else "Extracted text is untrusted and requires human review."
    )
    return text, EvidenceStatus.AWAITING_REVIEW, note
