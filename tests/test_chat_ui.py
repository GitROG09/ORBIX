import asyncio
import re
import sqlite3

import pytest
from nicegui import ui
from nicegui.testing.user_interaction import UserInteraction

from orbix.conversation import ConversationService
from orbix.conversation_ui import conversation_panel
from orbix.database import ProfileRepository
from orbix.domain import BusinessProfile
from orbix.providers import FakeConversationProvider


pytestmark = pytest.mark.database_writes(
    purpose="Tests construct ProfileRepository on new temporary databases; the constructor initializes the schema, so each database is written.",
)

pytest_plugins = ["nicegui.testing.user_plugin"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(("action", "status"), [("Confirm", "confirmed"), ("Incorrect", "rejected")])
async def test_quick_reply_card_review_and_duplicate_click(tmp_path, user, action, status):
    repo = ProfileRepository(tmp_path / "chat.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="chat"))
    access = repo.create_conversation("chat", "local-profile-owner", consent=True)
    service = ConversationService(repo, FakeConversationProvider())
    await service.process_message(
        access, "My annual business turnover is 80 lakh rupees.", expected_version=0,
    )

    @ui.page("/chat")
    def chat_page():
        conversation_panel(repo, "chat", chat_mode=True)

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/chat")
    await asyncio.sleep(0.3)
    await user.should_see("LLP")
    button = user.find("LLP")
    button.click()
    button.click()
    await user.should_see("Business constitution · LLP", retries=30)
    await user.should_see("Please review the proposed constitution.")
    await user.should_see("Confirm")
    assert repo.load_latest("chat").facts["business_constitution"].source_type == "quick_reply"
    assert not repo.load_latest("chat").confirmed_value("business_constitution")[0]
    await asyncio.sleep(0.2)
    messages = repo.read_conversation(access)["messages"]
    assert [message["text"] for message in messages].count("It is an LLP") == 1
    card = next(
        element for element in user.current_layout.descendants()
        if isinstance(element, ui.card) and any(
            "Business constitution · LLP" in getattr(child, "text", "")
            for child in element.descendants()
        )
    )
    review_button = next(
        element for element in card.descendants()
        if isinstance(element, ui.button) and element.props.get("label") == action
    )
    UserInteraction(user, {review_button}, action).click()
    await user.should_see("Save your decision")
    await user.should_see("Reviewer name")
    user.find("Reviewer name").type("Test reviewer")
    user.find("Save decision").click()
    await user.should_see(f"Review · business constitution: {status}", retries=30)
    await user.should_see(f"LLP (exact) · {status}")
    await user.should_not_see("Please review the proposed constitution.")
    assert repo.load_latest("chat").confirmed_value("business_constitution")[0] is (action == "Confirm")


@pytest.mark.anyio
@pytest.mark.parametrize(("scenario", "error"), [("failure", "provider_unavailable"), ("unsupported", "unsupported")])
async def test_quick_reply_processing_failure_is_visible(tmp_path, user, monkeypatch, scenario, error):
    from orbix import conversation_ui

    repo = ProfileRepository(tmp_path / "failure.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="failure"))
    access = repo.create_conversation("failure", "local-profile-owner", consent=True)
    await ConversationService(repo, FakeConversationProvider()).process_message(
        access, "My annual business turnover is 80 lakh rupees.", expected_version=0,
    )
    monkeypatch.setattr(conversation_ui, "FakeConversationProvider", lambda _: FakeConversationProvider(scenario))

    @ui.page("/failure")
    def failure_page():
        conversation_panel(repo, "failure", chat_mode=True)

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/failure")
    await asyncio.sleep(0.3)
    user.find("LLP").click()
    await user.should_see(f"Interpretation unavailable: {error}", retries=30)
    assert repo.read_conversation(access)["messages"][-1]["text"] == "It is an LLP"
    assert "business_constitution" not in repo.load_latest("failure").facts


@pytest.mark.anyio
async def test_quick_reply_rejects_stale_profile_state(tmp_path, user):
    repo = ProfileRepository(tmp_path / "stale.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="stale"))
    access = repo.create_conversation("stale", "local-profile-owner", consent=True)
    await ConversationService(repo, FakeConversationProvider()).process_message(
        access, "My annual business turnover is 80 lakh rupees.", expected_version=0,
    )

    @ui.page("/stale")
    def stale_page():
        conversation_panel(repo, "stale", chat_mode=True)

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/stale")
    await asyncio.sleep(0.3)
    await user.should_see("LLP")
    repo.save(repo.load_latest("stale"), "test_concurrent_update", {})
    user.find("LLP").click()
    await user.should_see("This question has changed", retries=30)
    assert len(repo.read_conversation(access)["messages"]) == 1
    assert "business_constitution" not in repo.load_latest("stale").facts


@pytest.mark.anyio
@pytest.mark.parametrize("redesigned", [False, True])
async def test_failed_fact_review_keeps_decision_dialog_open(tmp_path, user, monkeypatch, redesigned):
    repo = ProfileRepository(tmp_path / "review-failure.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="review-failure"))
    access = repo.create_conversation("review-failure", "local-profile-owner", consent=True)
    await ConversationService(repo, FakeConversationProvider()).process_message(
        access, "My annual business turnover is 80 lakh rupees.", expected_version=0,
    )

    def fail_review(*args, **kwargs):
        raise sqlite3.OperationalError("simulated failure")

    monkeypatch.setattr(ConversationService, "review_candidate", fail_review)

    @ui.page("/review-failure")
    def review_failure_page():
        sidebar = ui.column() if redesigned else None
        conversation_panel(repo, "review-failure", chat_mode=True, sidebar=sidebar)

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/review-failure")
    await asyncio.sleep(0.3)
    if redesigned:
        user.find("Review annual turnover").click()
    user.find("Confirm").click()
    await user.should_see("Save your decision")
    assert not next(iter(user.find("Save decision").elements)).enabled
    user.find("Reviewer name").type("Test reviewer")
    user.find("Save decision").click()
    await user.should_see("The local database could not complete the operation", retries=30)
    await user.should_see("Save your decision")
    assert not repo.load_latest("review-failure").confirmed_value("annual_turnover")[0]


@pytest.mark.anyio
async def test_sidebar_switches_only_between_recovered_conversations(tmp_path, user):
    repo = ProfileRepository(tmp_path / "sidebar.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="sidebar"))
    first = repo.create_conversation("sidebar", "local-profile-owner", consent=True)
    second = repo.create_conversation("sidebar", "local-profile-owner", consent=True)
    service = ConversationService(repo, FakeConversationProvider())
    await service.process_message(first, "My annual business turnover is 80 lakh rupees.", expected_version=0)
    await service.process_message(second, "My annual business turnover is 90 lakh rupees.", expected_version=0)

    @ui.page("/sidebar")
    def sidebar_page():
        sidebar = ui.column()
        title = ui.label("New conversation")
        conversation_panel(repo, "sidebar", chat_mode=True, sidebar=sidebar, title_label=title)

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True,
        "entries": [[first.session_id, first.token], [second.session_id, second.token]],
        "active": first.session_id,
    }
    user.javascript_rules[re.compile(r"sessionStorage\.setItem\(.*")] = lambda _: None
    await user.open("/sidebar")
    await asyncio.sleep(0.3)
    await user.should_see("My annual business turnover is 80 lakh")
    user.find(kind=ui.button, content="My annual business turnover is 90 lakh").click()
    await user.should_see("₹90,00,000", retries=30)
    assert not any(
        isinstance(element, ui.label) and element.text == "My annual business turnover is 80 lakh rupees."
        for element in user.current_layout.descendants()
    )


@pytest.mark.anyio
async def test_disposed_panel_cancels_pending_message(tmp_path, user, monkeypatch):
    from orbix import conversation_ui

    repo = ProfileRepository(tmp_path / "disposed-chat.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="disposed"))
    access = repo.create_conversation("disposed", "local-profile-owner", consent=True)
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowProvider(FakeConversationProvider):
        async def interpret(self, text, document_text=None):
            started.set()
            await release.wait()
            return await super().interpret(text, document_text)

    monkeypatch.setattr(conversation_ui, "FakeConversationProvider", lambda _: SlowProvider("normal"))
    lifecycle = conversation_ui.ConversationPanelLifecycle()

    @ui.page("/disposed")
    def disposed_page():
        conversation_panel(repo, "disposed", chat_mode=True, lifecycle=lifecycle)

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/disposed")
    await asyncio.sleep(0.3)
    user.find(kind=ui.input, content="Message").type("We manufacture snacks.")
    user.find(kind=ui.button, content="Send").click()
    await asyncio.wait_for(started.wait(), timeout=3)
    lifecycle.dispose()
    release.set()
    await asyncio.sleep(0.1)
    assert repo.read_conversation(access)["messages"] == []


@pytest.mark.anyio
async def test_scoped_voice_preserves_edited_transcript_provenance(tmp_path, user):
    from nicegui import events
    from orbix.conversation_ui import ConversationPanelLifecycle
    from orbix.profile_admin import recover_profile_access, upgrade_grant_lineage, upgrade_profile_access
    from orbix.profile_store import ProfileFoundation, TabProfileFoundation
    from orbix.scoped_voice_ui import scoped_voice_controls

    path = tmp_path / "scoped-voice.sqlite3"
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="voice"))
    ProfileFoundation(path).migrate("voice")
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    profile_access = store.claim("voice", recover_profile_access(path, "voice"))
    repo = ProfileRepository(path, profile_access=profile_access)
    access = repo.create_conversation("voice", "local-profile-owner", consent=True)
    lifecycle = ConversationPanelLifecycle()

    @ui.page("/scoped-voice-provenance")
    def scoped_voice_page():
        submit = conversation_panel(repo, "voice", chat_mode=True, external_composer=True, lifecycle=lifecycle)
        scoped_voice_controls(lifecycle, submit)

    payload = {
        "session_id": access.session_id, "profile_id": access.profile_id,
        "owner_id": access.owner_id, "token": access.token,
    }
    user.javascript_rules[re.compile(r"(?s).*ids: Object\.keys.*")] = lambda _: {
        "ids": [access.session_id], "active": access.session_id,
    }
    user.javascript_rules[re.compile(r"(?s).*const value = sessionStorage\.getItem.*")] = lambda _: payload

    def recognition(_match):
        transcript = next(iter(user.find(kind=ui.textarea, content="Your message").elements))
        transcript.value = "We manufacture snacks."
        return {"supported": True, "transcript": "We manufacture snacks."}

    user.javascript_rules[re.compile(r"(?s).*window\.orbixSpeech\.start.*")] = recognition
    await user.open("/scoped-voice-provenance")
    await asyncio.sleep(0.3)
    start = next(
        element for element in user.current_layout.descendants()
        if isinstance(element, ui.button) and element.props.get("aria-label") == "Start listening"
    )
    listener = next(item for item in start._event_listeners.values() if item.handler)
    events.handle_event(listener.handler, events.GenericEventArguments(sender=start, client=user.client, args=1))
    await user.should_see("Speech received. Check and edit the text before sending.", retries=30)
    transcript = next(iter(user.find(kind=ui.textarea, content="Your message").elements))
    transcript.value = "We manufacture organic snacks."
    user.find(kind=ui.button, content="Send").click()
    await user.should_see("Message sent. You can add more information.", retries=30)
    message = repo.read_conversation(access)["messages"][0]
    assert message["source_type"] == "edited_browser_speech_transcript"
    assert message["interpretation"]["original_recognized_text"] == "We manufacture snacks."


@pytest.mark.anyio
async def test_scoped_evidence_preview_does_not_render_after_disposal(tmp_path, user, monkeypatch):
    import io
    from threading import Event

    from reportlab.pdfgen import canvas
    from orbix.evidence import EvidenceService
    from orbix.profile_admin import (
        recover_profile_access, upgrade_evidence_storage, upgrade_grant_lineage, upgrade_profile_access,
    )
    from orbix.profile_store import ProfileFoundation, TabProfileFoundation
    from orbix.scoped_evidence_ui import EvidencePanelLifecycle, scoped_evidence_panel

    path = tmp_path / "scoped-evidence.sqlite3"
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="food"))
    ProfileFoundation(path).migrate("food")
    upgrade_profile_access(path)
    upgrade_evidence_storage(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim("food", recover_profile_access(path, "food"))
    repository = ProfileRepository(path, profile_access=access)
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.drawString(40, 750, "Synthetic preview")
    pdf.save()
    EvidenceService(repository, tmp_path / "evidence").ingest("food.pdf", buffer.getvalue(), "food", 1)
    lifecycle = EvidencePanelLifecycle()
    started, release = Event(), Event()

    def slow_preview(_service, _evidence_id):
        started.set()
        assert release.wait(5)
        return "stale preview"

    monkeypatch.setattr(EvidenceService, "preview_text", slow_preview)

    @ui.page("/scoped-evidence-preview")
    def page():
        scoped_evidence_panel(path, tmp_path / "evidence", access, lifecycle)

    await user.open("/scoped-evidence-preview")
    user.find(kind=ui.button, content="Load preview").click()
    assert await asyncio.to_thread(started.wait, 5)
    lifecycle.dispose()
    release.set()
    await asyncio.sleep(0.2)
    assert all(
        element.value != "stale preview"
        for element in user.current_layout.descendants() if isinstance(element, ui.textarea)
    )


@pytest.mark.anyio
@pytest.mark.parametrize("interrupt", ["switch", "revoke", "none"])
async def test_scoped_download_is_cancelled_during_preparation(tmp_path, user, monkeypatch, interrupt):
    import io
    from threading import Event

    from reportlab.pdfgen import canvas
    from orbix.evidence import EvidenceService
    from orbix.profile_admin import (
        recover_profile_access, upgrade_evidence_storage, upgrade_grant_lineage, upgrade_profile_access,
    )
    from orbix.profile_store import ProfileFoundation, TabProfileFoundation
    from orbix.scoped_evidence_ui import EvidencePanelLifecycle, scoped_evidence_panel

    path = tmp_path / "scoped-download.sqlite3"
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="food"))
    ProfileFoundation(path).migrate("food")
    upgrade_profile_access(path)
    upgrade_evidence_storage(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim("food", recover_profile_access(path, "food"))
    service = EvidenceService(ProfileRepository(path, profile_access=access), tmp_path / "evidence")
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.drawString(40, 750, "Synthetic download")
    pdf.save()
    service.ingest("food.pdf", buffer.getvalue(), "food", 1)
    lifecycle = EvidencePanelLifecycle()
    started, release = Event(), Event()
    original = EvidenceService.read_file

    def slow_read(self, record):
        content = original(self, record)
        started.set()
        release.wait(2)
        return content

    monkeypatch.setattr(EvidenceService, "read_file", slow_read)

    @ui.page(f"/scoped-download-{interrupt}")
    def page():
        scoped_evidence_panel(path, tmp_path / "evidence", access, lifecycle)

    await user.open(f"/scoped-download-{interrupt}")
    user.find(kind=ui.button, content="Download document").click()
    assert await asyncio.to_thread(started.wait, 3)
    if interrupt == "switch":
        lifecycle.dispose()
    elif interrupt == "revoke":
        store.revoke(access)
    release.set()
    await asyncio.sleep(0.3)
    assert len(user.download.http_responses) == (1 if interrupt == "none" else 0)


@pytest.mark.anyio
async def test_scoped_evidence_fails_closed_without_evidence_migration(tmp_path, user):
    from orbix.profile_admin import recover_profile_access, upgrade_grant_lineage, upgrade_profile_access
    from orbix.profile_store import ProfileFoundation, TabProfileFoundation
    from orbix.scoped_evidence_ui import EvidencePanelLifecycle, scoped_evidence_panel

    path = tmp_path / "scoped-no-evidence.sqlite3"
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="food"))
    ProfileFoundation(path).migrate("food")
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    access = TabProfileFoundation(path).claim("food", recover_profile_access(path, "food"))

    @ui.page("/scoped-evidence-migration-required")
    def page():
        scoped_evidence_panel(path, tmp_path / "evidence", access, EvidencePanelLifecycle())

    await user.open("/scoped-evidence-migration-required")
    await user.should_see("Profile access or scoped evidence storage is unavailable.")
    assert not next(iter(user.find(kind=ui.upload).elements)).enabled


@pytest.mark.anyio
async def test_introduction_review_actions_are_next_to_extracted_information(tmp_path, user):
    repo = ProfileRepository(tmp_path / "introduction.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="intro"))
    access = repo.create_conversation("intro", "local-profile-owner", consent=True)
    await ConversationService(repo, FakeConversationProvider()).process_message(
        access, "I run a textile manufacturing business in Nashik.", expected_version=0,
    )

    @ui.page("/introduction")
    def introduction_page():
        conversation_panel(repo, "intro", chat_mode=True, sidebar=ui.column())

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/introduction")
    await asyncio.sleep(0.3)
    await user.should_see("Information · business activity: manufacture")
    await user.should_see("Information · operating location: Nashik")
    assert len(user.find("Review business activity").elements) == 1
    user.find("Review business activity").click()
    await user.should_see("Source: I run a textile manufacturing business in Nashik")
    assert not repo.load_latest("intro").confirmed_value("business_activity")[0]


@pytest.mark.anyio
async def test_repeated_introduction_does_not_duplicate_review_actions(tmp_path, user):
    repo = ProfileRepository(tmp_path / "duplicate-introduction.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="intro"))
    access = repo.create_conversation("intro", "local-profile-owner", consent=True)
    service = ConversationService(repo, FakeConversationProvider())
    text = "I run a textile manufacturing business in Nashik."
    await service.process_message(access, text, expected_version=0)
    await service.process_message(access, text, expected_version=1)

    @ui.page("/duplicate-introduction")
    def introduction_page():
        conversation_panel(repo, "intro", chat_mode=True, sidebar=ui.column())

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/duplicate-introduction")
    await asyncio.sleep(0.3)
    assert len(user.find("Review business activity").elements) == 1
    assert len(user.find("Review operating location").elements) == 1
    await user.should_see("already awaiting review")


@pytest.mark.anyio
async def test_conflict_dialog_shows_the_candidate_selected_by_its_action(tmp_path, user):
    repo = ProfileRepository(tmp_path / "introduction-conflict.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="intro"))
    access = repo.create_conversation("intro", "local-profile-owner", consent=True)
    service = ConversationService(repo, FakeConversationProvider())
    await service.process_message(access, "I own a small bakery in Pune.", expected_version=0)
    await service.process_message(
        access, "I run a textile manufacturing business in Nashik.", expected_version=1,
    )

    @ui.page("/introduction-conflict")
    def conflict_page():
        conversation_panel(repo, "intro", chat_mode=True, sidebar=ui.column())

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/introduction-conflict")
    await asyncio.sleep(0.3)
    assert len(user.find("Review business activity").elements) == 1
    user.find("Review business activity").click()
    await user.should_see("Previous value: bakery")
    await user.should_see("Proposed value: manufacture")


@pytest.mark.anyio
@pytest.mark.parametrize(("action", "confirmed"), [("Confirm", True), ("Incorrect", False)])
async def test_sidebar_chat_fact_review_uses_dialog(tmp_path, user, action, confirmed):
    repo = ProfileRepository(tmp_path / "modal.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="modal"))
    access = repo.create_conversation("modal", "local-profile-owner", consent=True)
    await ConversationService(repo, FakeConversationProvider()).process_message(
        access, "My annual business turnover is 80 lakh rupees.", expected_version=0,
    )

    @ui.page("/modal")
    def modal_page():
        conversation_panel(repo, "modal", chat_mode=True, sidebar=ui.column())

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/modal")
    await asyncio.sleep(0.3)
    await user.should_see("Review annual turnover")
    await user.should_not_see("Proposed value:")
    user.find("Review annual turnover").click()
    await user.should_see("Proposed value: ₹80,00,000")
    user.find(action).click()
    await user.should_see("Reviewer name")
    user.find("Reviewer name").type("Test reviewer")
    user.find("Save decision").click()
    await user.should_see(f"Review · annual turnover: {'confirmed' if confirmed else 'rejected'}", retries=30)
    assert repo.load_latest("modal").confirmed_value("annual_turnover")[0] is confirmed


@pytest.mark.anyio
async def test_cancelling_fact_dialog_does_not_change_profile(tmp_path, user):
    repo = ProfileRepository(tmp_path / "cancel.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="cancel"))
    access = repo.create_conversation("cancel", "local-profile-owner", consent=True)
    await ConversationService(repo, FakeConversationProvider()).process_message(
        access, "My annual business turnover is 80 lakh rupees.", expected_version=0,
    )
    before = repo.load_latest("cancel").profile_version

    @ui.page("/cancel")
    def cancel_page():
        conversation_panel(repo, "cancel", chat_mode=True, sidebar=ui.column())

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/cancel")
    await asyncio.sleep(0.3)
    user.find("Review annual turnover").click()
    user.find("Cancel").click()
    assert repo.load_latest("cancel").profile_version == before
    assert not repo.load_latest("cancel").confirmed_value("annual_turnover")[0]


@pytest.mark.anyio
@pytest.mark.parametrize(("action", "expected"), [
    ("Keep previous value", 10_000_000),
    ("Use proposed value", 8_000_000),
])
async def test_sidebar_chat_correction_review_uses_dialog(tmp_path, user, action, expected):
    repo = ProfileRepository(tmp_path / "correction-modal.sqlite3")
    repo.load_or_create(BusinessProfile(profile_id="correction-modal"))
    access = repo.create_conversation("correction-modal", "local-profile-owner", consent=True)
    service = ConversationService(repo, FakeConversationProvider())
    first = await service.process_message(
        access, "My annual business turnover is 1 crore rupees.", expected_version=0,
    )
    await service.process_message(
        access, "Actually it is 80 lakh.", expected_version=first.version,
    )

    @ui.page("/correction-modal")
    def correction_page():
        conversation_panel(repo, "correction-modal", chat_mode=True, sidebar=ui.column())

    user.javascript_rules[re.compile(r"(?s).*const entries = \[\];.*")] = lambda _: {
        "available": True, "entries": [[access.session_id, access.token]], "active": access.session_id,
    }
    await user.open("/correction-modal")
    await asyncio.sleep(0.3)
    user.find("Review correction to annual turnover").click()
    await user.should_see("Previous value: ₹1,00,00,000")
    await user.should_see("Proposed value: ₹80,00,000")
    user.find(action).click()
    user.find("Reviewer name").type("Test reviewer")
    user.find("Save decision").click()
    await asyncio.sleep(0.2)
    assert repo.load_latest("correction-modal").facts["annual_turnover"].value == expected
    assert not repo.load_latest("correction-modal").facts["annual_turnover"].pending_corrections
