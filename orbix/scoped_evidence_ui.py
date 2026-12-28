from __future__ import annotations

import asyncio
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Generator

from nicegui import ui

from orbix.catalog import load_catalog
from orbix.database import ProfileRepository, ProfileVersionConflictError
from orbix.domain import EvidenceStatus
from orbix.evidence import EvidenceRecord, EvidenceService, MAX_UPLOAD_BYTES, safe_download_filename
from orbix.profile_store import ProfileAccessError, TabProfileAccess, TabProfileFoundation


class EvidencePanelLifecycle:
    def __init__(self) -> None:
        self.active = True
        self._lock = RLock()

    @contextmanager
    def commit(self) -> Generator[None, None, None]:
        with self._lock:
            if not self.active:
                raise ProfileAccessError("This document panel is no longer active.")
            yield

    def dispose(self) -> None:
        with self._lock:
            self.active = False


def scoped_evidence_panel(
    path: Path, storage_dir: Path, access: TabProfileAccess, lifecycle: EvidencePanelLifecycle,
) -> None:
    client = ui.context.client
    store = TabProfileFoundation(path)
    repository = ProfileRepository(path, profile_access=access)
    service = EvidenceService(repository, storage_dir)
    ui.label(
        "Upload does not prove authenticity, regulatory compliance, or government acceptance."
    ).classes("orbix-muted")
    ui.label(
        f"PDF, JPG, JPEG, or PNG · maximum {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"
    ).classes("orbix-muted")
    message = ui.label("").classes("orbix-muted").props('role="status" aria-live="polite"')
    documents = ui.column().classes("w-full gap-2")
    render_generation = 0

    def report_error(error: Exception) -> None:
        if not lifecycle.active:
            return
        if isinstance(error, ProfileAccessError):
            lifecycle.dispose()
            documents.clear()
            upload_control.disable()
            message.text = "Profile access or scoped evidence storage is unavailable. Check offline migration and recovery."
        elif isinstance(error, (sqlite3.Error, OSError)):
            message.text = "The document operation failed. Please retry."
        else:
            message.text = str(error)

    def render() -> None:
        nonlocal render_generation
        if not lifecycle.active:
            return
        try:
            records = service.list_records()
            rules, _ = load_catalog()
            checklist = {
                item.evidence_id: f"{item.description} ({item.evidence_id})"
                for rule in rules for item in rule.evidence_requirements
            }
            histories = {record.evidence_id: service.review_history(record.evidence_id) for record in records}
        except (ProfileAccessError, sqlite3.Error, OSError, ValueError) as error:
            report_error(error)
            return
        render_generation += 1
        generation = render_generation
        documents.clear()
        with documents:
            ui.label(f"{len(records)} stored evidence file(s)").classes("text-xl font-semibold")
            if not records:
                ui.label("No documents have been uploaded.").classes("orbix-muted")
            for record in records:
                with ui.card().classes("w-full orbix-card"):
                    ui.label(f"{record.display_name} · {record.status.value}").classes("font-semibold")
                    ui.label(
                        f"{record.size_bytes} bytes · SHA-256 {record.sha256[:16]}… · "
                        f"{record.created_at.isoformat()}"
                    ).classes("orbix-muted")
                    if record.extraction_note:
                        ui.label(record.extraction_note).classes("orbix-muted")
                    if record.review_note:
                        ui.label(f"Last review note: {record.review_note}").classes("orbix-muted")
                    if record.linked_checklist_ids:
                        ui.label(f"Checklist IDs: {', '.join(record.linked_checklist_ids)}")
                    with ui.expansion("Preview extracted text").classes("w-full"):
                        ui.label("Extracted text is untrusted and requires human review.").classes("orbix-muted")
                        preview_text = ui.textarea(value="Select Load preview to view extracted text.").classes(
                            "w-full"
                        ).props("readonly autogrow")
                        ui.button(
                            "Load preview",
                            on_click=lambda record=record, preview_text=preview_text, generation=generation: preview(
                                record, preview_text, generation,
                            ),
                        ).props("outline color=cyan")
                    with ui.row().classes("w-full items-center"):
                        ui.button(
                            "Download document", on_click=lambda record=record: download(record),
                        ).props("outline color=cyan")
                        choices = ui.select(options=checklist, label="Link to checklist item")
                        ui.button(
                            "Link checklist",
                            on_click=lambda record=record, choices=choices: link(record, choices.value, checklist),
                        ).props("outline color=cyan")
                    if not checklist:
                        ui.label("No checklist items are available in the catalogue.").classes("orbix-muted")
                    ui.label("Reviewer names are self-asserted and are not identity-verified.").classes("orbix-muted")
                    reviewer = ui.input("Reviewer name").props('maxlength="120"').classes("w-full")
                    note = ui.input("Review note (required when marking reviewed)").classes("w-full")
                    with ui.row().classes("w-full items-center"):
                        if record.status is not EvidenceStatus.AWAITING_REVIEW:
                            ui.button(
                                "Submit for review",
                                on_click=lambda record=record: review(record, EvidenceStatus.AWAITING_REVIEW, "", ""),
                            ).props("outline color=cyan")
                        ui.button(
                            "Mark reviewed",
                            on_click=lambda record=record, reviewer=reviewer, note=note: review(
                                record, EvidenceStatus.CONFIRMED, note.value or "", reviewer.value or "",
                            ),
                        ).props("color=cyan")
                        ui.button(
                            "Reject",
                            on_click=lambda record=record, reviewer=reviewer, note=note: review(
                                record, EvidenceStatus.REJECTED, note.value or "", reviewer.value or "",
                            ),
                        ).props("outline color=cyan")
                    with ui.expansion("Review history").classes("w-full"):
                        history = histories[record.evidence_id]
                        if not history:
                            ui.label("No review decisions recorded.").classes("orbix-muted")
                        for item in history:
                            ui.label(
                                f"{item['created_at']} · {item['status']} · "
                                f"Reviewer: {item['reviewer'] or 'not recorded'}"
                            )

    async def upload(event) -> None:
        if not lifecycle.active:
            return
        try:
            content = event.content.read(MAX_UPLOAD_BYTES + 1)
            profile = store.load_profile(access)
            result = await asyncio.to_thread(
                service.ingest, event.name, content, access.profile_id, profile.profile_version,
                event.type, persist_guard=lifecycle.commit,
            )
        except (ProfileAccessError, ProfileVersionConflictError, sqlite3.Error, OSError, ValueError) as error:
            report_error(error)
            return
        if lifecycle.active and client.has_socket_connection:
            message.text = (
                "This document is already stored for this profile." if result.duplicate else
                f"Document stored with status {result.record.status.value}; human review is required."
            )
            render()

    async def preview(record: EvidenceRecord, target: ui.textarea, generation: int) -> None:
        try:
            text = await asyncio.to_thread(service.preview_text, record.evidence_id)
            store.get_metadata(access)
        except (ProfileAccessError, sqlite3.Error, OSError, ValueError) as error:
            report_error(error)
            return
        if lifecycle.active and client.has_socket_connection and generation == render_generation:
            target.value = text or "No text could be extracted."

    async def review(record: EvidenceRecord, status: EvidenceStatus, note: str, reviewer: str) -> None:
        try:
            await asyncio.to_thread(
                service.update_review, record.evidence_id, status, note,
                expected_updated_at=record.updated_at, reviewer=reviewer, persist_guard=lifecycle.commit,
            )
        except (ProfileAccessError, sqlite3.Error, OSError, ValueError) as error:
            report_error(error)
            return
        if lifecycle.active and client.has_socket_connection:
            message.text = "Review saved. This does not authenticate the document."
            render()

    def link(record: EvidenceRecord, identifier: str | None, choices: dict[str, str]) -> None:
        try:
            with lifecycle.commit():
                if not identifier or identifier not in choices:
                    raise ValueError("Select an available checklist item.")
                service.link_requirement(record.evidence_id, identifier)
        except (ProfileAccessError, sqlite3.Error, OSError, ValueError) as error:
            report_error(error)
            return
        message.text = "Checklist link saved; human review is still required."
        render()

    async def download(record: EvidenceRecord) -> None:
        try:
            if not lifecycle.active:
                return
            content = await asyncio.to_thread(service.read_file, record)
            with lifecycle.commit():
                if not client.has_socket_connection:
                    return
                with repository.authorized_evidence_delivery(record.evidence_id) as stored:
                    current = EvidenceRecord.model_validate(stored)
                    if (
                        current.profile_id != access.profile_id or current.storage_key != record.storage_key
                        or current.sha256 != record.sha256
                    ):
                        raise ValueError("Evidence is unavailable.")
                    ui.download(content, safe_download_filename(current.display_name, current.file_extension),
                                "application/octet-stream")
        except (ProfileAccessError, sqlite3.Error, OSError, ValueError) as error:
            report_error(error)

    upload_control = ui.upload(
        on_upload=upload,
        on_rejected=lambda: ui.notify("The browser rejected the file type or size.", type="warning"),
        max_file_size=MAX_UPLOAD_BYTES, auto_upload=True, label="Upload evidence",
    )
    upload_control.props('accept=".pdf,.jpg,.jpeg,.png"')
    render()
