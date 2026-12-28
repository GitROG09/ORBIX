from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import Awaitable, Callable
from uuid import UUID

from nicegui import ui

from orbix.conversation import ConversationService, ConversationSnapshot
from orbix.database import (
    ConversationAccess,
    ConversationAccessError,
    ConversationVersionConflictError,
    ProfileRepository,
    ProfileVersionConflictError,
    UnresolvedFactConflictError,
)
from orbix.fact_extraction import fact_values_equivalent
from orbix.domain import FactStatus
from orbix.providers import FakeConversationProvider
from orbix.profile_store import ProfileAccessError
from orbix.profile_tab import (
    list_conversation_accesses, select_conversation_access, store_conversation_access,
)
from orbix.workflows import fact_review_anchor, format_inr


_PREFIX = "orbix.conversation.v1."
_ACTIVE = "orbix.conversation.active.v1"
_OWNER = "local-profile-owner"
_CONSTITUTION_ANSWERS = (
    ("Proprietorship", "We are a sole proprietorship"),
    ("Partnership", "We are a partnership"),
    ("LLP", "It is an LLP"),
    ("Private Limited Company", "We are a private limited company"),
)


class ConversationPanelLifecycle:
    def __init__(self) -> None:
        self.active = True
        self.tasks: set[asyncio.Task] = set()
        self.conversation_id: str | None = None
        self.conversation_generation = 0
        self.on_switch: Callable[[], None] | None = None
        self.speech_input_id: int | None = None

    def switch(self, session_id: str | None) -> None:
        self.conversation_generation += 1
        self.conversation_id = session_id
        if self.on_switch:
            self.on_switch()

    def guard_switch(self, button: ui.button) -> None:
        if self.speech_input_id is not None:
            button.on(
                "click",
                js_handler=f"() => window.orbixSpeech.stop({self.speech_input_id})",
            )

    @contextmanager
    def track(self):
        task = asyncio.current_task()
        if task is not None:
            self.tasks.add(task)
        try:
            yield
        finally:
            if task is not None:
                self.tasks.discard(task)

    def dispose(self) -> None:
        self.active = False
        self.switch(None)
        for task in tuple(self.tasks):
            task.cancel()


def _review_value(field_id: str, value: object) -> str:
    if field_id == "annual_turnover" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return format_inr(value)
    return str(value)


def _conversation_title(conversation: dict) -> str:
    for item in conversation["messages"]:
        if not item["interpretation"].get("review") and item["text"].strip():
            text = " ".join(item["text"].split())
            return text if len(text) <= 48 else text[:47].rstrip() + "…"
    return "New conversation"


async def active_conversation_available(repository: ProfileRepository, profile_id: str) -> bool:
    data = await ui.run_javascript(f"""
        return (() => {{
          const id = sessionStorage.getItem({json.dumps(_ACTIVE)});
          return id ? {{id, token: sessionStorage.getItem({json.dumps(_PREFIX)} + id)}} : null;
        }})()
    """, timeout=10)
    if not isinstance(data, dict):
        return False
    session_id, token = data.get("id"), data.get("token")
    try:
        if not isinstance(session_id, str) or str(UUID(session_id)) != session_id:
            return False
        if not isinstance(token, str) or not 1 <= len(token) <= 256:
            return False
        repository.read_conversation(ConversationAccess(session_id, profile_id, _OWNER, token))
        return True
    except (ValueError, ConversationAccessError):
        return False


def conversation_panel(
    repository: ProfileRepository, profile_id: str, *, on_reviewed: Callable[[], None] | None = None,
    external_composer: bool = False, chat_mode: bool = False,
    render_attachments: Callable[[], None] | None = None,
    sidebar: ui.column | None = None, title_label: ui.label | None = None,
    lifecycle: ConversationPanelLifecycle | None = None,
) -> Callable[[str, str, str | None], Awaitable[bool]]:
    service = ConversationService(repository, FakeConversationProvider("normal"))
    lifecycle = lifecycle or ConversationPanelLifecycle()
    scoped = repository._profile_access is not None
    accesses: dict[str, ConversationAccess] = {}
    active: ConversationAccess | None = None
    busy = False
    recovery_done = False
    recovery_message = "Checking for a saved conversation..."
    error_message = ""
    copied_source: tuple[str, str, str | None] | None = None

    if not chat_mode:
        ui.label("Your conversation").classes("text-xl font-semibold")
    ui.label(
        "Demo responses; no live AI." if chat_mode else
        "This demo uses prepared responses, not a live AI assistant."
    ).classes("orbix-muted text-sm")
    with (sidebar if sidebar is not None else nullcontext()):
        controls = (ui.column().classes("w-full gap-1") if sidebar is not None else
                    ui.row().classes("w-full gap-1 items-center") if chat_mode else
                    ui.column().classes("w-full gap-1"))
    if chat_mode:
        chat_scroller = ui.column().classes("w-full orbix-chat-scroll")
    with (chat_scroller if chat_mode else nullcontext()):
        consent = ui.checkbox("I agree to save this conversation on this device")
        with ui.expansion("Privacy and conversation access").classes("w-full"):
            ui.label(
                "Messages are stored in the local application database after consent. "
                "This demo has no account authentication. Closing this tab may prevent you reopening this conversation."
            ).classes("orbix-muted")
        reviewer = ui.input("Your name for review", placeholder="Needed to record your decision").classes("w-full")
        reviewer.set_visibility(False)
        if chat_mode:
            history = ui.column().classes("w-full gap-3 p-2")
            reviews = ui.column().classes("w-full gap-3 p-2")
            if render_attachments:
                render_attachments()
        else:
            history = ui.column().classes("w-full gap-3")
            reviews = ui.column().classes("w-full gap-3")
    composer = ui.input("Message", placeholder="Type a message and press Enter").classes("w-full")
    if external_composer:
        composer.set_visibility(False)
    status = ui.label().classes("orbix-muted").props('role="status" aria-live="polite"')
    recovery_alert = ui.label().classes("orbix-alert").props('role="alert"')
    recovery_alert.set_visibility(False)
    actions = ui.row().classes("w-full items-center")
    actions.set_visibility(not external_composer)
    dialogs = ui.element("div")

    def show_error(error: Exception) -> None:
        nonlocal error_message
        if isinstance(error, (ProfileVersionConflictError, ConversationVersionConflictError)):
            error_message = "The conversation or profile changed. Review the refreshed state and try again."
        elif isinstance(error, (ConversationAccessError, ProfileAccessError)):
            error_message = "Conversation access is unavailable, or review belongs to another session."
        elif isinstance(error, sqlite3.Error):
            error_message = "The local database could not complete the operation. Please retry."
        else:
            error_message = str(error)

    def close_mobile_sidebar() -> None:
        if sidebar is not None:
            ui.run_javascript(
                f"const side = document.getElementById('c{sidebar.id}'); "
                "const layout = side && side.closest('.orbix-conversation-layout'); "
                "if (layout && matchMedia('(max-width: 1023px)').matches) "
                "layout.classList.remove('orbix-sidebar-open');"
            )

    async def set_active(access: ConversationAccess) -> None:
        nonlocal active, error_message
        if busy or not lifecycle.active:
            return
        if scoped:
            lifecycle.switch(None)
        try:
            service.get_state(access)
            if scoped:
                await select_conversation_access(repository, access)
            else:
                await ui.run_javascript(f"sessionStorage.setItem({json.dumps(_ACTIVE)}, {json.dumps(access.session_id)});")
            if not lifecycle.active:
                return
            active = access
            if scoped:
                lifecycle.switch(access.session_id)
            close_mobile_sidebar()
            error_message = ""
        except (ProfileAccessError, ConversationAccessError, ValueError, TimeoutError) as error:
            show_error(error)
        render()

    async def restore() -> None:
        nonlocal active, recovery_message, recovery_done
        try:
            if scoped:
                recovered, active_id, invalid = await list_conversation_accesses(repository)
                if not lifecycle.active:
                    return
                accesses.update((item.session_id, item) for item in recovered)
                active = accesses.get(active_id)
                lifecycle.switch(active.session_id if active else None)
                recovery_message = (
                    "Some saved conversations cannot be reopened in this tab."
                    if invalid else "You can return to this conversation in this browser tab."
                )
                recovery_done = True
                render()
                return
            data = await ui.run_javascript(f"""
                return (() => {{
                  try {{
                    const entries = [];
                    for (let i = 0; i < sessionStorage.length; i++) {{
                      const key = sessionStorage.key(i);
                      if (key && key.startsWith({json.dumps(_PREFIX)}))
                        entries.push([key.substring({len(_PREFIX)}), sessionStorage.getItem(key)]);
                    }}
                    return {{available: true, entries, active: sessionStorage.getItem({json.dumps(_ACTIVE)})}};
                  }} catch (error) {{ return {{available: false}}; }}
                }})()
            """, timeout=10)
            if not isinstance(data, dict) or not data.get("available"):
                recovery_message = "This tab cannot save access to a conversation. Check your browser settings."
                recovery_done = True
                render()
                return
            invalid = 0
            for entry in data.get("entries", []):
                if not isinstance(entry, list) or len(entry) != 2:
                    invalid += 1
                    continue
                session_id, token = entry
                try:
                    if not isinstance(session_id, str) or str(UUID(session_id)) != session_id:
                        raise ValueError("Invalid session identifier")
                    if not isinstance(token, str) or not 1 <= len(token) <= 256:
                        raise ValueError("Invalid capability")
                    access = ConversationAccess(session_id, profile_id, _OWNER, token)
                    service.get_state(access)
                    accesses[session_id] = access
                except (ValueError, ConversationAccessError):
                    invalid += 1
            active = accesses.get(data.get("active"))
            recovery_message = (
                "Some saved conversations cannot be reopened in this tab."
                if invalid or (data.get("active") and active is None)
                else "You can return to this conversation in this browser tab."
            )
        except (TimeoutError, ProfileAccessError, ConversationAccessError, sqlite3.Error):
            recovery_message = "Tab storage could not be read; refresh to retry recovery."
        recovery_done = True
        render()

    async def start() -> None:
        nonlocal active, busy, error_message, recovery_message
        if busy or not recovery_done or not lifecycle.active:
            return
        if not consent.value:
            error_message = "Consent is required before creating a persistent conversation."
            render()
            return
        if scoped:
            lifecycle.switch(None)
        busy = True
        render()
        try:
            available = await ui.run_javascript("""
                return (() => {
                  try {
                    const key = 'orbix.storage.probe';
                    sessionStorage.setItem(key, '1'); sessionStorage.removeItem(key);
                    return true;
                  } catch (error) { return false; }
                })()
            """)
            if available is not True:
                raise ValueError("Tab storage is unavailable; cannot create a recoverable conversation.")
            if not lifecycle.active:
                return
            access = repository.create_conversation(profile_id, _OWNER, consent=True)
            active = access
            if scoped:
                lifecycle.switch(access.session_id)
            accesses[access.session_id] = access
            close_mobile_sidebar()
            try:
                if scoped:
                    await store_conversation_access(repository, access)
                    await select_conversation_access(repository, access)
                    stored = True
                else:
                    stored = await ui.run_javascript(f"""
                    return (() => {{
                      try {{
                        sessionStorage.setItem({json.dumps(_PREFIX + access.session_id)}, {json.dumps(access.token)});
                        sessionStorage.setItem({json.dumps(_ACTIVE)}, {json.dumps(access.session_id)});
                        return true;
                      }} catch (error) {{ return false; }}
                    }})()
                """)
            except (TimeoutError, ProfileAccessError, ConversationAccessError, RuntimeError):
                stored = False
            if not lifecycle.active:
                return
            recovery_message = (
                "Conversation started. You can return to it in this tab."
                if stored is True else
                "Conversation created, but recovery could not be saved. It may be lost on refresh."
            )
            error_message = ""
        except (ValueError, ProfileAccessError, sqlite3.Error, TimeoutError) as error:
            show_error(error)
        finally:
            busy = False
            render()

    async def send(
        text: str | None = None, *, quick_reply_state: tuple[str, int, int] | None = None,
    ) -> bool:
        nonlocal busy, error_message, copied_source
        if busy or active is None or not lifecycle.active:
            if quick_reply_state:
                ui.notify("Please wait for the conversation to finish updating.", type="warning")
            return False
        message = (composer.value if text is None else text) or ""
        if not message.strip():
            error_message = "Enter a message before sending."
            render()
            return False
        busy = True
        succeeded = False
        render()
        try:
            snapshot = service.get_state(active)
            current_profile = repository.load_latest(profile_id) if quick_reply_state else None
            if quick_reply_state and (
                quick_reply_state != (active.session_id, snapshot.version, snapshot.profile_version)
                or snapshot.pending_field != "business_constitution"
                or current_profile is None
                or current_profile.confirmed_value("business_constitution")[0]
            ):
                raise ValueError("This question has changed. Check the latest conversation before answering.")
            source_type = "quick_reply" if quick_reply_state else "typed_transcript"
            original_recognized_text = None
            if text is None and copied_source:
                original, copied_type, original_recognized_text = copied_source
                if message == original:
                    source_type = copied_type
                elif copied_type == "browser_speech_transcript":
                    source_type = "edited_browser_speech_transcript"
            previous = repository.read_conversation(active)["messages"]
            last = previous[-1] if previous else None
            retry_of = (
                last["interpretation"].get("retry_of") or last["message_id"]
                if last and last["text"] == message and last["interpretation"].get("error") else None
            )
            with lifecycle.track():
                result = await service.process_message(
                    active, message, expected_version=snapshot.version, source_type=source_type,
                    original_recognized_text=original_recognized_text,
                    retry_of=retry_of,
                    expected_profile_version=quick_reply_state[2] if quick_reply_state else None,
                )
            if not lifecycle.active:
                return False
            if result.ok:
                succeeded = True
                if text is None:
                    composer.value = ""
                    copied_source = None
                error_message = ""
            else:
                error_message = f"Interpretation unavailable: {result.error}. The original message was preserved."
        except (ValueError, ProfileAccessError, ConversationAccessError, ConversationVersionConflictError,
                ProfileVersionConflictError, UnresolvedFactConflictError, sqlite3.Error) as error:
            show_error(error)
        finally:
            busy = False
            render()
        return succeeded

    def perform_review(
        message_id: str, field_id: str, operation: str, expected_version: int,
        expected_profile_version: int, *, selection: str = "",
    ) -> bool:
        nonlocal busy, error_message
        if busy or active is None or not lifecycle.active:
            return False
        name = (reviewer.value or "").strip()
        if not name:
            error_message = "Enter a reviewer name before making a review decision."
            render()
            return False
        busy = True
        succeeded = False
        try:
            options = dict(
                reviewer=name, expected_version=expected_version,
                expected_profile_version=expected_profile_version,
            )
            if operation == "correction":
                service.resolve_correction(active, field_id, selection=selection, **options)
            elif operation in {"existing", "alternative"}:
                service.resolve_conflict(active, field_id, choose_candidate=operation == "alternative", **options)
            else:
                service.review_candidate(active, message_id, field_id, accept=operation == "confirm", **options)
            error_message = ""
            succeeded = True
            ui.notify("Your decision was saved.", type="positive")
            if on_reviewed:
                on_reviewed()
        except (ValueError, ProfileAccessError, ConversationAccessError, ConversationVersionConflictError,
                ProfileVersionConflictError, UnresolvedFactConflictError, sqlite3.Error) as error:
            show_error(error)
        finally:
            busy = False
            render()
        return succeeded

    def review(
        message_id: str, field_id: str, operation: str, expected_version: int,
        expected_profile_version: int, *, selection: str = "",
        after_success: Callable[[], None] | None = None,
    ) -> None:
        if busy or active is None or not lifecycle.active:
            return
        try:
            profile = repository.load_latest(profile_id)
            fact = profile.facts.get(field_id) if profile else None
            value = fact.value if fact else None
            if operation == "correction" and selection != "original" and fact:
                correction = next((item for item in fact.pending_corrections if item.message_id == selection), None)
                value = correction.value if correction else None
            elif operation in {"confirm", "reject", "alternative"}:
                pending = next((
                    item for item in service.get_state(active).pending_reviews
                    if item.message_id == message_id and item.candidate.field_id == field_id
                ), None)
                value = pending.candidate.value if pending else None
        except (ValueError, ProfileAccessError, ConversationAccessError, sqlite3.Error) as error:
            show_error(error)
            render()
            return
        choice = {
            "correction": "Keep the original" if selection == "original" else "Use the correction",
            "existing": "Use the existing value",
            "alternative": "Use the proposed value",
            "confirm": "Confirm this information",
            "reject": "Mark this information incorrect",
        }[operation]
        with dialogs, ui.dialog().props("persistent") as dialog, ui.card().classes("w-full max-w-lg orbix-card"):
            ui.label("Save your decision").classes("text-xl font-semibold")
            ui.label(f"{choice}: {field_id.replace('_', ' ')}" + (
                f" — {_review_value(field_id, value)}" if value is not None else ""
            ))
            ui.label(
                "Your name is required to record who reviewed this information. "
                "Confirmation does not mean government approval."
            ).classes("orbix-muted")
            name_input = ui.input("Reviewer name *", value=reviewer.value or "").classes("w-full").props(
                'aria-label="Reviewer name, required"'
            )
            feedback = ui.label().classes("orbix-alert").props('role="alert"')
            feedback.set_visibility(False)
            with ui.row().classes("w-full flex-wrap"):
                def commit() -> None:
                    if not (name_input.value or "").strip():
                        ui.notify("Enter your name to save this decision.", type="warning")
                        return
                    reviewer.value = name_input.value
                    if perform_review(
                        message_id, field_id, operation, expected_version,
                        expected_profile_version, selection=selection,
                    ):
                        dialog.close()
                        if after_success:
                            after_success()
                    else:
                        feedback.text = error_message
                        feedback.set_visibility(True)

                ui.button("Save decision", on_click=commit).props("color=cyan").bind_enabled_from(
                    name_input, "value", backward=lambda value: bool(value and value.strip())
                )
                ui.button("Go back", on_click=dialog.close).props("outline color=cyan")
        dialog.open()

    def review_details(
        field_id: str, message_id: str, proposed: object, source: str, qualifier: str | None,
        snapshot: ConversationSnapshot, *, kind: str, existing: object = None, duplicate: bool = False,
    ) -> None:
        if not lifecycle.active:
            return
        with dialogs, ui.dialog().props("persistent") as dialog, ui.card().classes("w-full max-w-lg orbix-card"):
            ui.label(field_id.replace("_", " ").capitalize()).classes("text-xl font-semibold")
            if kind in {"correction", "conflict", "rejected_conflict"}:
                ui.label(f"Previous value: {_review_value(field_id, existing)}")
                if proposed is not None:
                    ui.label(f"Proposed value: {_review_value(field_id, proposed)}")
                ui.label("Which value should ORBIX retain?")
            else:
                ui.label(f"Proposed value: {_review_value(field_id, proposed)}")
            ui.label(f"Source: {source} · Needs your review").classes("orbix-muted")
            if qualifier:
                ui.label(f"Precision: {qualifier}").classes("orbix-muted")
            if duplicate:
                ui.label("This value already exists; review the existing information.")
                ui.link("Review existing information", f"/review#review-{fact_review_anchor(field_id)}")
            with ui.row().classes("w-full flex-wrap"):
                if kind == "candidate":
                    if not duplicate:
                        ui.button("Confirm", on_click=lambda: review(
                            message_id, field_id, "confirm", snapshot.version, snapshot.profile_version,
                            after_success=dialog.close,
                        )).props("color=cyan")
                    ui.button("Incorrect", on_click=lambda: review(
                        message_id, field_id, "reject", snapshot.version, snapshot.profile_version,
                        after_success=dialog.close,
                    )).props("outline color=amber")
                elif kind == "correction":
                    ui.button("Keep previous value", on_click=lambda: review(
                        "", field_id, "correction", snapshot.version, snapshot.profile_version,
                        selection="original", after_success=dialog.close,
                    )).props("outline color=cyan")
                    if proposed is not None and (field_id != "annual_turnover" or qualifier == "exact"):
                        ui.button("Use proposed value", on_click=lambda: review(
                            "", field_id, "correction", snapshot.version, snapshot.profile_version,
                            selection=message_id, after_success=dialog.close,
                        )).props("color=cyan")
                else:
                    ui.button("Keep previous value", on_click=lambda: review(
                        message_id, field_id, "existing", snapshot.version, snapshot.profile_version,
                        after_success=dialog.close,
                    )).props("outline color=cyan")
                    if kind == "conflict":
                        ui.button("Use proposed value", on_click=lambda: review(
                            message_id, field_id, "alternative", snapshot.version, snapshot.profile_version,
                            after_success=dialog.close,
                        )).props("color=cyan")
                        ui.button("Incorrect", on_click=lambda: review(
                            message_id, field_id, "reject", snapshot.version, snapshot.profile_version,
                            after_success=dialog.close,
                        )).props("outline color=amber")
                ui.button("Cancel", on_click=dialog.close).props("flat color=cyan")
        dialog.open()

    def render() -> None:
        if not lifecycle.active:
            return
        show_recovery_alert = scoped and any(
            word in recovery_message.lower() for word in ("cannot", "unavailable", "lost", "could not")
        )
        recovery_alert.text = recovery_message if show_recovery_alert else ""
        recovery_alert.set_visibility(show_recovery_alert)
        controls.clear()
        history.clear()
        reviews.clear()
        actions.clear()
        with controls:
            if sidebar is not None:
                with ui.row().classes("w-full items-center justify-between"):
                    ui.icon("all_inclusive", size="24px").classes("orbix-brand-mark")
                    ui.label("ORBIX").classes("text-lg font-bold")
                    ui.button(icon="close", on_click=lambda: ui.run_javascript(
                        f"const side = document.getElementById('c{sidebar.id}'); "
                        "const layout = side && side.closest('.orbix-conversation-layout'); "
                        "if (layout) { layout.classList.remove('orbix-sidebar-open'); "
                        "if (!matchMedia('(max-width: 1023px)').matches) "
                        "layout.classList.add('orbix-sidebar-collapsed'); }"
                    )).props('flat round dense aria-label="Close conversation sidebar"')
            if not chat_mode or any(word in recovery_message.lower() for word in ("cannot", "unavailable", "lost", "could not")):
                ui.label(recovery_message).classes("orbix-muted text-sm")
            elif active is None:
                ui.label("Agree to storage below to start.").classes("orbix-muted text-sm")
            new_chat = ui.button(
                "New chat" if chat_mode else "Start new conversation", on_click=start,
            ).props("outline color=cyan")
            new_chat.set_enabled(not busy and recovery_done)
            if scoped:
                lifecycle.guard_switch(new_chat)
            if sidebar is not None:
                ui.label("Recent conversations").classes("orbix-muted text-xs pt-3")
                if not accesses:
                    ui.label("No conversations yet.").classes("orbix-muted text-sm")
                for session_id, access in reversed(list(accesses.items())):
                    try:
                        label = _conversation_title(repository.read_conversation(access))
                    except (ProfileAccessError, ConversationAccessError, ValueError, sqlite3.Error) as error:
                        show_error(error)
                        label = "Conversation unavailable"
                    current = bool(active and active.session_id == session_id)
                    button = ui.button(
                        label, on_click=lambda access=access: set_active(access),
                    ).props("flat no-caps align=left").classes(
                        "w-full orbix-conversation-item" + (" orbix-conversation-active" if current else "")
                    )
                    if current:
                        button.props('aria-current="true"')
                    if scoped:
                        lifecycle.guard_switch(button)
                    button.set_enabled(not busy)
                ui.link("Settings", "/settings").classes("mt-4")
                ui.link("Help and review", "/review")
            elif accesses:
                    with ui.expansion("Saved chats" if chat_mode else "Conversations in this tab").classes(
                        "" if chat_mode else "w-full"
                    ):
                        for index, (session_id, access) in enumerate(accesses.items(), start=1):
                            label = "Current" if active and active.session_id == session_id else f"Conversation {index}"
                            button = ui.button(label, on_click=lambda access=access: set_active(access)).props(
                                "flat color=cyan"
                            )
                            button.set_enabled(not busy)
                            if scoped:
                                lifecycle.guard_switch(button)
        if error_message:
            with controls:
                ui.label(error_message).classes("orbix-alert").props('role="alert" aria-live="assertive"')
        if active is None:
            if title_label is not None:
                title_label.text = "New conversation"
            status.text = "Ready · start a consented conversation."
            composer.set_enabled(False)
            reviewer.set_visibility(False)
            return
        try:
            snapshot = service.get_state(active)
            conversation = repository.read_conversation(active)
            if title_label is not None:
                title_label.text = _conversation_title(conversation)
            profile = repository.load_latest(profile_id)
            if profile is None:
                raise ValueError("The conversation profile no longer exists.")
        except (ValueError, ProfileAccessError, ConversationAccessError, ConversationVersionConflictError, sqlite3.Error) as error:
            show_error(error)
            status.text = "Conversation unavailable. Refresh to retry."
            composer.set_enabled(False)
            return
        state = {
            "awaiting_user_response": "Ready for your message",
            "awaiting_fact_review": "Information needs your confirmation",
            "awaiting_clarification": "A question needs an answer",
            "provider_error": "Provider unavailable",
        }[snapshot.state]
        status.text = "Processing..." if busy else state
        if not snapshot.assessment_available:
            status.text += " · Assessment on hold"
        composer.set_enabled(not busy)
        reviewer.set_visibility(not chat_mode)
        review_slots: dict[str, ui.column] = {}
        decisions = {
            (decision["message_id"], decision["field_id"]): decision["accepted"]
            for entry in conversation["messages"]
            if (decision := entry["interpretation"].get("review"))
        }
        with history:
            if not chat_mode:
                ui.label("Conversation history").classes("font-semibold")
            with (nullcontext() if chat_mode else ui.scroll_area().classes("w-full").style("height: 320px")):
                attempts: dict[str, int] = {}
                if chat_mode and not conversation["messages"]:
                    ui.label("Hello! Tell me about your business to get started.").classes(
                        "orbix-bubble orbix-chat-assistant"
                    )
                for item in conversation["messages"]:
                    record = item["interpretation"]
                    if record.get("review"):
                        decision = record["review"]
                        ui.label(
                            f"Review · {decision['field_id'].replace('_', ' ')}: "
                            f"{'confirmed' if decision['accepted'] else 'rejected'}"
                        ).classes("orbix-muted")
                        continue
                    attempts[item["text"]] = attempts.get(item["text"], 0) + 1
                    suffix = f" · repeated attempt {attempts[item['text']]}" if attempts[item["text"]] > 1 else ""
                    with ui.row().classes("w-full justify-end" if chat_mode else "w-full"):
                        ui.label(item["text"] if chat_mode else f"You: {item['text']}").classes(
                            "orbix-bubble orbix-chat-user" if chat_mode else "orbix-bubble bg-slate-700 w-full"
                        )
                        if chat_mode and sidebar is not None:
                            ui.label(datetime.fromisoformat(item["created_at"]).astimezone().strftime("%H:%M")).classes(
                                "orbix-muted text-xs self-end"
                            )
                    original = record.get("original_recognized_text")
                    candidates = (record.get("interpretation") or {}).get("candidates", [])
                    candidate_statuses = []
                    for candidate in candidates:
                        field_id = candidate["field_id"]
                        key = (item["message_id"], field_id)
                        fact = profile.facts.get(field_id)
                        pending = any(
                            p.message_id == item["message_id"] and p.candidate.field_id == field_id
                            for p in snapshot.pending_reviews
                        )
                        if key in decisions:
                            candidate_statuses.append("confirmed" if decisions[key] else "rejected")
                        elif pending:
                            duplicate = bool(
                                fact and fact.source_reference != item["message_id"]
                                and fact.status is FactStatus.EXTRACTED and fact.value is not None
                                and not (fact.pending_transcript or fact.pending_evidence
                                         or fact.pending_corrections or fact.contradicts)
                                and fact_values_equivalent(
                                    field_id, fact.value, candidate["value"],
                                    left_qualifier=fact.value_qualifier,
                                    right_qualifier=candidate["qualifier"],
                                )
                            )
                            candidate_statuses.append(
                                "already awaiting review" if duplicate else "needs your confirmation"
                            )
                        elif record.get("existing_correction_id") and any(
                            correction.message_id == record["existing_correction_id"]
                            for f in profile.facts.values() for correction in f.pending_corrections
                        ):
                            candidate_statuses.append("already awaiting review")
                        elif fact and profile.confirmed_value(field_id)[0] and fact_values_equivalent(
                            field_id, fact.value, candidate["value"],
                            left_qualifier=fact.value_qualifier, right_qualifier=candidate["qualifier"],
                        ):
                            candidate_statuses.append("matches confirmed information")
                        elif fact and fact.status is FactStatus.REJECTED and fact.source_reference == item["message_id"]:
                            candidate_statuses.append("rejected")
                        elif fact and (fact.pending_transcript or fact.pending_evidence
                                       or fact.pending_corrections or fact.contradicts):
                            candidate_statuses.append("unresolved")
                        else:
                            candidate_statuses.append("check current review status")
                    with ui.expansion("Message details").classes("w-full"):
                        ui.label(f"Where this came from: {item['source_type'].replace('_', ' ')}{suffix}")
                        if original and original != item["text"]:
                            ui.label(f"Original recognized text: {original}")
                    response = record.get("dialogue", {}).get("response_text")
                    if response and "Please review the proposed constitution." in response and not any(
                        p.message_id == item["message_id"] and p.candidate.field_id == "business_constitution"
                        for p in snapshot.pending_reviews
                    ):
                        response = response.replace(
                            "Please review the proposed constitution.",
                            "See the current review status below.",
                        )
                    if response and not record.get("error"):
                        ui.label(response if chat_mode else f"ORBIX: {response}").classes(
                            "orbix-bubble orbix-chat-assistant" if chat_mode else "orbix-bubble bg-teal-900 w-full"
                        )
                    existing_correction_pending = bool(
                        record.get("existing_correction_id") and any(
                            correction.message_id == record["existing_correction_id"]
                            for fact in profile.facts.values() for correction in fact.pending_corrections
                        )
                    )
                    if record.get("existing_correction"):
                        ui.link(
                            "Find the existing correction" if existing_correction_pending else "See review status",
                            "/review#review-information" if existing_correction_pending else "/review",
                        )
                    if record.get("error"):
                        ui.label(f"Interpretation error: {record['error']}").classes("text-amber-200")
                    for candidate, review_status in zip(candidates, candidate_statuses):
                        field_id = candidate["field_id"]
                        pending = next((
                            p for p in snapshot.pending_reviews
                            if p.message_id == item["message_id"]
                            and p.candidate.field_id == field_id
                            and p.review_type != "correction"
                        ), None)
                        with ui.row().classes("items-center flex-wrap gap-1"):
                            ui.label(
                                f"Information · {field_id.replace('_', ' ')}: "
                                f"{_review_value(field_id, candidate['value'])} "
                                f"({candidate['qualifier']}) · {review_status}"
                            ).classes("orbix-muted text-sm")
                            if sidebar is not None and pending and review_status != "already awaiting review":
                                existing = profile.facts.get(field_id)
                                duplicate = bool(
                                    pending.review_type == "candidate" and existing
                                    and existing.source_reference != pending.message_id
                                    and existing.status is not FactStatus.REJECTED and existing.value is not None
                                    and fact_values_equivalent(
                                        field_id, existing.value, pending.candidate.value,
                                        left_qualifier=existing.value_qualifier,
                                        right_qualifier=pending.candidate.qualifier,
                                    )
                                )
                                ui.button(
                                    f"Review {field_id.replace('_', ' ')}",
                                    on_click=lambda p=pending, s=snapshot, e=existing, d=duplicate: review_details(
                                        p.candidate.field_id, p.message_id, p.candidate.value,
                                        p.candidate.source_quote, p.candidate.qualifier, s, kind=p.review_type,
                                        existing=e.value if e else None, duplicate=d,
                                    ),
                                ).props("flat no-caps color=cyan").set_enabled(not busy)
                        if review_status in {"unresolved", "check current review status", "already awaiting review"}:
                            ui.link("Review existing information",
                                    f"/review#review-{fact_review_anchor(candidate['field_id'])}")
                    if chat_mode and sidebar is None:
                        review_slots[item["message_id"]] = ui.column().classes("w-full gap-3")
        with reviews:
            if (chat_mode and snapshot.pending_field == "business_constitution"
                    and not profile.confirmed_value("business_constitution")[0]):
                with ui.row().classes("w-full flex-wrap"):
                    for label, answer in _CONSTITUTION_ANSWERS:
                        expected = (active.session_id, snapshot.version, snapshot.profile_version)
                        ui.button(label, on_click=lambda answer=answer, expected=expected: send(
                            answer, quick_reply_state=expected,
                        )).props(
                            "outline color=cyan"
                        ).set_enabled(not busy)
            if not snapshot.assessment_available:
                ui.label(
                    "Unidentified correction: fresh regulatory assessment is on hold. "
                    "Name the field in your next message or cancel the request."
                ).classes("orbix-alert")
                ui.button("Cancel correction request", on_click=lambda: send("Cancel the correction")).props(
                    "outline color=amber"
                ).set_enabled(not busy)
            for pending in snapshot.pending_reviews:
                if pending.review_type == "correction":
                    continue
                candidate = pending.candidate
                if sidebar is not None:
                    continue
                with ui.card().classes("w-full orbix-card") as card:
                    if pending.message_id in review_slots:
                        card.move(review_slots[pending.message_id])
                    ui.label(f"{candidate.field_id.replace('_', ' ').capitalize()} · "
                             f"{_review_value(candidate.field_id, candidate.value)}").classes(
                        "font-semibold"
                    )
                    ui.label(f"Source: Your conversation · Needs your confirmation · {candidate.qualifier}")
                    with ui.expansion("Where this information came from").classes("w-full"):
                        ui.label(candidate.source_quote)
                    if pending.review_type == "conflict":
                        existing = profile.facts.get(candidate.field_id)
                        if existing is not None:
                            ui.label(f"Existing value: {existing.value}")
                        ui.label("Conflicting values require an explicit choice.").classes("text-amber-200")
                        with ui.row():
                            ui.button("Use existing value", on_click=lambda p=pending, s=snapshot: review(
                                p.message_id, p.candidate.field_id, "existing", s.version, s.profile_version
                            )).props("outline color=cyan").set_enabled(not busy)
                            ui.button("Use proposed value", on_click=lambda p=pending, s=snapshot: review(
                                p.message_id, p.candidate.field_id, "alternative", s.version, s.profile_version
                            )).props("outline color=cyan").set_enabled(not busy)
                            ui.button("Incorrect", on_click=lambda p=pending, s=snapshot: review(
                                p.message_id, p.candidate.field_id, "reject", s.version, s.profile_version
                            )).props("outline color=amber").set_enabled(not busy)
                    elif pending.review_type == "candidate":
                        existing = profile.facts.get(candidate.field_id)
                        duplicate = bool(
                            existing and existing.source_reference != pending.message_id
                            and existing.status is not FactStatus.REJECTED
                            and existing.value is not None
                            and fact_values_equivalent(
                                candidate.field_id, existing.value, candidate.value,
                                left_qualifier=existing.value_qualifier,
                                right_qualifier=candidate.qualifier,
                            )
                        )
                        if duplicate:
                            ui.label(
                                "This value already exists in the profile; this conversation candidate "
                                "was not saved as a separate fact."
                            ).classes("text-amber-200")
                            if existing and existing.source_type == "synthetic_demo":
                                ui.label(
                                    "This is a demo input, not a user-provided fact. If it is inappropriate, "
                                    "reject it and submit your transcript again."
                                ).classes("orbix-muted")
                            ui.link("Review existing information",
                                    f"/review#review-{fact_review_anchor(candidate.field_id)}")
                        with ui.row():
                            if not duplicate:
                                ui.button("Confirm", on_click=lambda p=pending, s=snapshot: review(
                                    p.message_id, p.candidate.field_id, "confirm", s.version, s.profile_version
                                )).props("outline color=cyan").set_enabled(not busy)
                            ui.button("Incorrect", on_click=lambda p=pending, s=snapshot: review(
                                p.message_id, p.candidate.field_id, "reject", s.version, s.profile_version
                            )).props("outline color=amber").set_enabled(not busy)
            for field_id, fact in profile.facts.items():
                conflict = fact.pending_transcript
                if (
                    conflict and conflict.value is None
                    and any(item["message_id"] == conflict.source_reference for item in conversation["messages"])
                ):
                    if sidebar is not None:
                        ui.button(
                            f"Review {field_id.replace('_', ' ')}",
                            on_click=lambda f=field_id, fact=fact, c=conflict, s=snapshot: review_details(
                                f, c.source_reference or "", None, c.source_utterance or "Conversation",
                                None, s, kind="rejected_conflict", existing=fact.value,
                            ),
                        ).props("flat no-caps color=cyan").set_enabled(not busy)
                    else:
                        with ui.card().classes("w-full orbix-card") as card:
                            if conflict.source_reference in review_slots:
                                card.move(review_slots[conflict.source_reference])
                            ui.label(f"Rejected proposal · {field_id.replace('_', ' ')}").classes("font-semibold")
                            ui.label(
                                f"Existing value: {fact.value}. The conflict remains blocked until you select it."
                            ).classes("text-amber-200")
                            ui.button("Use existing value", on_click=lambda f=field_id, s=snapshot: review(
                                "", f, "existing", s.version, s.profile_version
                            )).props("outline color=cyan").set_enabled(not busy)
                for correction in fact.pending_corrections:
                    if correction.channel != "conversation" or correction.session_id != active.session_id:
                        continue
                    if sidebar is not None:
                        ui.button(
                            f"Review correction to {field_id.replace('_', ' ')}",
                            on_click=lambda f=field_id, fact=fact, c=correction, s=snapshot: review_details(
                                f, c.message_id, c.value, c.correction_utterance or "Conversation",
                                c.qualifier, s, kind="correction", existing=fact.value,
                            ),
                        ).props("flat no-caps color=cyan").set_enabled(not busy)
                        continue
                    with ui.card().classes("w-full orbix-card") as card:
                        if correction.message_id in review_slots:
                            card.move(review_slots[correction.message_id])
                        ui.label(f"Correction · {field_id.replace('_', ' ')}").classes("font-semibold")
                        ui.label(f"Previous value: {_review_value(field_id, fact.value)}")
                        ui.label(
                            f"Proposed replacement: {_review_value(field_id, correction.value) if correction.value is not None else 'not available'}"
                        )
                        if correction.qualifier:
                            ui.label(f"Precision: {correction.qualifier}")
                        if correction.correction_utterance:
                            ui.label(f"Source: {correction.correction_utterance}")
                        ui.label(
                            "The affected field is unavailable until an explicit review. "
                            "Incomplete or approximate replacements need clarification."
                        ).classes("text-amber-200")
                        with ui.row():
                            ui.button("Keep original", on_click=lambda f=field_id, s=snapshot: review(
                                "", f, "correction", s.version, s.profile_version, selection="original"
                            )).props("outline color=cyan").set_enabled(not busy)
                            if correction.value is not None and (
                                field_id != "annual_turnover" or correction.qualifier == "exact"
                            ):
                                ui.button("Use correction", on_click=lambda f=field_id, c=correction, s=snapshot: review(
                                    "", f, "correction", s.version, s.profile_version, selection=c.message_id
                                )).props("outline color=cyan").set_enabled(not busy)
            if snapshot.provider_error:
                ui.label("The offline interpreter failed. No response was fabricated; you may retry.").classes(
                    "text-amber-200"
                )
        if chat_mode:
            with chat_scroller:
                ui.run_javascript(
                    f"const feed = document.getElementById('c{chat_scroller.id}'); "
                    "if (feed) requestAnimationFrame(() => { feed.scrollTop = feed.scrollHeight; });"
                )
        if not external_composer:
            with actions:
                ui.button("Send", on_click=lambda: send()).props("color=cyan").set_enabled(not busy)

    composer.on("keydown.enter", lambda: send())
    render()
    ui.timer(0.1, restore, once=True)
    async def use_transcript(text: str, source_type: str, original: str | None) -> bool:
        nonlocal copied_source, error_message
        if busy or not lifecycle.active:
            ui.notify("Please wait for the conversation to finish updating.", type="warning")
            return False
        if active is None:
            error_message = "Start or recover a consented conversation before sending the transcript."
            ui.notify(error_message, type="warning")
            render()
            return False
        if not external_composer and composer.value and composer.value != text:
            error_message = "Send or clear the existing message before using the transcript."
            render()
            return False
        composer.value = text
        copied_source = (text, source_type, original)
        return await send()

    return use_transcript
