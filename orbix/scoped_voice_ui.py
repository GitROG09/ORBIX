from __future__ import annotations

import json
from typing import Awaitable, Callable

from nicegui import ui

from orbix.conversation_ui import ConversationPanelLifecycle
from orbix.fact_extraction import parse_typed_transcript
from orbix.providers import browser_speech_outcome
from orbix.workflows import format_inr


def _speech_diagnostics_text(value: object) -> str:
    if not isinstance(value, dict):
        return "Diagnostics unavailable."

    def boolean(key: str) -> str:
        return "yes" if value.get(key) is True else "no" if value.get(key) is False else "unknown"

    def choice(key: str, allowed: set[str]) -> str:
        item = value.get(key)
        return item if isinstance(item, str) and item in allowed else "unavailable"

    permission = choice("permission", {"granted", "denied", "prompt", "unavailable"})
    language = choice("language", {"en-IN", "hi-IN", "mr-IN", "other"})
    error = choice("native_error", {
        "no-speech", "aborted", "audio-capture", "network", "not-allowed",
        "service-not-allowed", "bad-grammar", "language-not-supported", "other",
    })
    return (
        f"Recognition supported: {boolean('supported')} · Secure context: {boolean('secure_context')} · "
        f"Microphone permission: {permission} · Language: {language} · "
        f"Start observed: {boolean('started')} · End observed: {boolean('ended')} · "
        f"Native error: {error} · Transcript received: {boolean('transcript_received')}"
    )


def scoped_voice_controls(
    lifecycle: ConversationPanelLifecycle,
    submit: Callable[[str, str, str | None], Awaitable[bool]],
) -> None:
    client = ui.context.client
    recognized: str | None = None
    listening = False
    attempt = 0

    language = ui.select(
        options={"en-IN": "English (India)", "hi-IN": "Hindi", "mr-IN": "Marathi (India)"},
        value="en-IN", label="Speech language",
    ).props('dense aria-label="Speech language"')
    speech_status = ui.label("").classes("orbix-muted text-sm").props('role="status" aria-live="polite"')
    provenance = ui.label("Typed input").classes("orbix-muted text-xs")
    ui.label(
        "Your browser needs microphone permission and may process audio. "
        "ORBIX stores no audio; business understanding is English only."
    ).classes("orbix-muted text-xs")
    with ui.expansion("Speech diagnostics").classes("w-full"):
        diagnostics = ui.label("Run recognition, then refresh diagnostics. No transcript is included.").classes(
            "orbix-muted text-xs"
        )
        diagnostics_button = ui.button("Refresh speech diagnostics").props("flat color=cyan")
    with ui.row().classes("w-full items-end flex-nowrap orbix-chat-composer"):
        transcript = ui.textarea(
            "Your message", placeholder="Tell ORBIX about your business",
        ).classes("orbix-chat-input").props('autogrow aria-label="Your message"')
        start = ui.button(icon="mic").props('flat round color=cyan aria-label="Start listening"')
        stop = ui.button(icon="stop").props('flat round color=cyan aria-label="Stop listening"')
        stop.disable()
        send_button = ui.button("Send", icon="send").props('color=cyan aria-label="Send to ORBIX"')
        cancel_button = ui.button("Cancel").props('flat color=cyan aria-label="Cancel transcript"')
    ui.label("Edit before sending · Enter to send · Shift+Enter for a new line").classes("orbix-muted text-xs")
    with ui.expansion("Advanced transcript tools").classes("w-full orbix-card"):
        ui.label("Preview supported candidates without saving; send the message to request conversation review.").classes(
            "orbix-muted"
        )
        preview = ui.column().classes("w-full gap-2")
        preview_button = ui.button("Extract candidate fields from transcript").props("outline color=cyan")

    lifecycle.speech_input_id = transcript.id

    def update_provenance() -> None:
        if recognized is None:
            provenance.text = "Typed input"
        elif transcript.value == recognized:
            provenance.text = "Recognized speech"
        else:
            provenance.text = "Edited speech transcript"

    def changed(event) -> None:
        nonlocal recognized
        preview.clear()
        if not event.value:
            recognized = None
        update_provenance()

    transcript.on_value_change(changed)

    def reset() -> None:
        nonlocal recognized, listening, attempt
        attempt += 1
        recognized = None
        listening = False
        transcript.value = ""
        preview.clear()
        update_provenance()
        speech_status.text = ""
        diagnostics.text = "Run recognition, then refresh diagnostics. No transcript is included."
        speech_status.classes(remove="orbix-listening")
        start.enable()
        stop.disable()
        if client.has_socket_connection:
            ui.run_javascript(f"window.orbixSpeech.stop({transcript.id})")

    lifecycle.on_switch = reset

    async def refresh_diagnostics() -> None:
        current_attempt = attempt
        generation = lifecycle.conversation_generation
        try:
            with lifecycle.track():
                result = await ui.run_javascript(
                    f"return await window.orbixSpeech.diagnostics({transcript.id});",
                    timeout=5.0,
                )
        except TimeoutError:
            result = None
        if lifecycle.active and current_attempt == attempt and generation == lifecycle.conversation_generation:
            diagnostics.text = _speech_diagnostics_text(result)

    async def capture(event) -> None:
        nonlocal recognized, listening, attempt
        token = event.args
        if listening:
            return
        if not lifecycle.active or lifecycle.conversation_id is None or type(token) is not int:
            if client.has_socket_connection:
                speech_status.text = (
                    "Start or recover a conversation before listening."
                    if lifecycle.conversation_id is None else "Listening could not be started. Try again."
                )
                ui.run_javascript(f"window.orbixSpeech.stop({transcript.id})")
            return
        listening = True
        attempt += 1
        current_attempt = attempt
        current_conversation = lifecycle.conversation_generation
        start.disable()
        stop.enable()
        speech_status.text = "Listening... Speak clearly, then check the text below."
        speech_status.classes(add="orbix-listening")
        try:
            with lifecycle.track():
                result = await ui.run_javascript(
                    f"return await window.orbixSpeech.start({transcript.id}, "
                    f"{json.dumps(language.value)}, {token});",
                    timeout=20.0,
                )
        except TimeoutError:
            if client.has_socket_connection:
                ui.run_javascript(f"window.orbixSpeech.stop({transcript.id})")
            result = {"supported": True, "error": "timeout"}
        finally:
            if lifecycle.active and current_attempt == attempt:
                listening = False
                start.enable()
                stop.disable()
                speech_status.classes(remove="orbix-listening")
        if (
            not lifecycle.active or current_attempt != attempt
            or current_conversation != lifecycle.conversation_generation
        ):
            return
        outcome = browser_speech_outcome(result)
        if isinstance(result, dict) and result.get("error") in {"stopped", "edited"}:
            if result["error"] == "edited":
                speech_status.text = "Your edit was kept. The later speech result was not used."
            else:
                speech_status.text = "Listening stopped. You can type or start again."
            return
        if outcome != "success":
            speech_status.text = {
                "unsupported": "This browser cannot use speech recognition. You can type instead.",
                "permission_denied": "Microphone access was denied. Allow it in your browser or type instead.",
                "network_error": "Your browser could not reach its speech service. Try again or type instead.",
                "recognition_error": "Speech could not be recognised. Try again or type instead.",
                "timeout": "Listening took too long. Try again or type instead.",
            }.get(outcome, "No speech was received. Try again or type instead.")
            return
        recognized = result["transcript"]
        update_provenance()
        speech_status.text = "Speech received. Check and edit the text before sending."

    def stop_listening() -> None:
        if listening:
            stop.disable()
            speech_status.text = "Finishing speech recognition..."

    async def send() -> None:
        nonlocal recognized
        if not lifecycle.active or lifecycle.conversation_id is None:
            speech_status.text = "Start or recover a conversation before sending."
            return
        if listening:
            speech_status.text = "Stop listening before sending your message."
            return
        text = transcript.value or ""
        original = recognized
        generation = lifecycle.conversation_generation
        source = (
            "typed_transcript" if original is None else
            "browser_speech_transcript" if text == original else "edited_browser_speech_transcript"
        )
        sent = await submit(text, source, original)
        if sent and lifecycle.active and generation == lifecycle.conversation_generation:
            if transcript.value == text and recognized == original:
                transcript.value = ""
                recognized = None
                update_provenance()
            speech_status.text = "Message sent. You can add more information."

    def show_preview() -> None:
        preview.clear()
        if not lifecycle.active or lifecycle.conversation_id is None:
            speech_status.text = "Start or recover a conversation before previewing."
            return
        source = (
            "typed_transcript" if recognized is None else
            "browser_speech_transcript" if transcript.value == recognized else "edited_browser_speech_transcript"
        )
        try:
            facts = parse_typed_transcript(transcript.value or "", source_type=source)
        except ValueError:
            with preview:
                ui.label("Could not preview these candidates. Send the message for conversation review.").classes(
                    "orbix-alert"
                )
            return
        with preview:
            if not facts:
                ui.label("No supported candidates found.").classes("orbix-muted")
            for fact in facts:
                value = format_inr(fact.value) if fact.field_id == "annual_turnover" else str(fact.value)
                ui.label(f"{fact.field_id.replace('_', ' ').capitalize()}: {value} · needs review")

    start.on(
        "click", capture,
        js_handler=f"() => emit(window.orbixSpeech.prepare({transcript.id}))",
    )
    stop.on(
        "click", lambda: stop_listening(),
        js_handler=f"() => {{ window.orbixSpeech.finish({transcript.id}); emit(); }}",
    )
    cancel_button.on(
        "click", lambda: reset(),
        js_handler=f"() => {{ window.orbixSpeech.stop({transcript.id}); emit(); }}",
    )
    send_button.on("click", lambda: send())
    transcript.on(
        "keydown", lambda: send(),
        js_handler="(event) => { if (event.key === 'Enter' && !event.shiftKey && !event.repeat && !event.isComposing) { event.preventDefault(); emit(); } }",
    )
    preview_button.on("click", lambda: show_preview())
    diagnostics_button.on("click", lambda: refresh_diagnostics())
