import asyncio
import io
import json
import shutil
import sqlite3
import subprocess
import sys
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event

import pytest
from reportlab.pdfgen import canvas

from orbix.conversation import ConversationService
from orbix.database import ConversationAccess, ConversationAccessError, ProfileRepository
from orbix.domain import BusinessProfile, EvidenceStatus
from orbix.evidence import EvidenceService
from orbix.profile_admin import (
    recover_profile_access, upgrade_evidence_storage, upgrade_grant_lineage, upgrade_profile_access,
)
from orbix.profile_store import ProfileAccessError, ProfileFoundation, TabProfileAccess, TabProfileFoundation
from orbix.providers import FakeConversationProvider


@pytest.fixture
def scoped(tmp_path, register_test_database):
    path = register_test_database(
        tmp_path / "scoped.sqlite3", purpose="Initialize the scoped workflow fixture",
        expectation="writes",
    )
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="food", business_name="Food"))
    foundation = ProfileFoundation(path)
    foundation.migrate("food")
    second = foundation.create_profile("Textile")
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    food = store.claim("food", recover_profile_access(path, "food"))
    textile = store.claim(second.profile_id, recover_profile_access(path, second.profile_id))
    return path, store, food, textile


def send(service, conversation, text, version):
    return asyncio.run(service.process_message(conversation, text, expected_version=version))


def test_scoped_conversations_and_candidate_review_are_isolated(scoped):
    path, store, food, textile = scoped
    food_repo = ProfileRepository(path, profile_access=food)
    textile_repo = ProfileRepository(path, profile_access=textile)
    food_conversation = food_repo.create_conversation(food.profile_id, "owner-a", consent=True)
    textile_conversation = textile_repo.create_conversation(textile.profile_id, "owner-b", consent=True)
    food_service = ConversationService(food_repo, FakeConversationProvider())
    textile_service = ConversationService(textile_repo, FakeConversationProvider())
    result = send(food_service, food_conversation, "We manufacture packaged snacks.", 0)
    other = send(textile_service, textile_conversation, "We manufacture textile products.", 0)
    assert result.ok and other.ok
    assert "packaged snacks" in food_repo.read_conversation(food_conversation)["messages"][0]["text"]
    with pytest.raises((ProfileAccessError, ConversationAccessError)):
        textile_repo.read_conversation(food_conversation)
    with pytest.raises((ProfileAccessError, ConversationAccessError)):
        textile_service.review_candidate(
            food_conversation, result.message_id, "product_description",
            accept=True, reviewer="Reviewer", expected_version=1,
            expected_profile_version=result.profile_version,
        )
    reviewed = food_service.review_candidate(
        food_conversation, result.message_id, "product_description",
        accept=True, reviewer="Reviewer", expected_version=1,
        expected_profile_version=result.profile_version,
    )
    assert reviewed.confirmed_value("product_description") == (True, "packaged snacks")
    assert not store.load_profile(textile).confirmed_value("product_description")[0]
    with pytest.raises(ProfileAccessError):
        food_repo.create_conversation(textile.profile_id, "owner-a", consent=True)


def test_scoped_unconfirmed_candidate_cannot_determine_a_rule(scoped):
    from orbix.domain import (
        ConditionOperator, RegulatoryRule, RequirementStatus, RuleCondition, SourceKind,
        SourceReference, SourceVerificationStatus, evaluate_rules,
    )

    path, store, food, _ = scoped
    repo = ProfileRepository(path, profile_access=food)
    conversation = repo.create_conversation(food.profile_id, "owner", consent=True)
    send(ConversationService(repo, FakeConversationProvider()), conversation, "We manufacture snacks.", 0)
    source = SourceReference(
        source_id="test-source", title="Synthetic test source", source_kind=SourceKind.SYNTHETIC,
        document_reference="test-only", verification_status=SourceVerificationStatus.VERIFIED,
    )
    rule = RegulatoryRule(
        rule_id="test-rule", requirement_id="test-requirement", description="Synthetic test rule",
        conditions=[RuleCondition(field_id="business_activity", operator=ConditionOperator.EQ, value="manufacture")],
        source_ids=["test-source"], verification_status=SourceVerificationStatus.VERIFIED, synthetic=True,
    )
    assert evaluate_rules(store.load_profile(food), [rule], [source], allow_synthetic=True)[0].status \
        is RequirementStatus.UNRESOLVED


def test_scoped_conversation_rejects_bad_expired_and_revoked_grants(scoped):
    path, store, food, textile = scoped
    repository = ProfileRepository(path, profile_access=food)
    conversation = repository.create_conversation(food.profile_id, "owner", consent=True)
    bad = ConversationAccess(conversation.session_id, food.profile_id, "owner", "invalid")
    with pytest.raises(ConversationAccessError):
        repository.read_conversation(bad)
    with pytest.raises(ProfileAccessError):
        ProfileRepository(path, profile_access=TabProfileAccess(food.profile_id, food.token, textile.session_id))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE profile_tab_grants SET expires_at=? WHERE profile_id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), food.profile_id),
        )
    with pytest.raises(ProfileAccessError):
        repository.read_conversation(conversation)
    new = store.claim(food.profile_id, recover_profile_access(path, food.profile_id))
    repository = ProfileRepository(path, profile_access=new)
    store.revoke(new)
    with pytest.raises(ProfileAccessError):
        repository.read_conversation(conversation)


def test_revoked_profile_cannot_submit_speech_transcript(scoped):
    path, store, food, _ = scoped
    repository = ProfileRepository(path, profile_access=food)
    conversation = repository.create_conversation(food.profile_id, "owner", consent=True)
    service = ConversationService(repository, FakeConversationProvider())
    store.revoke(food)
    with pytest.raises(ProfileAccessError):
        asyncio.run(service.process_message(
            conversation, "We manufacture snacks.", expected_version=0,
            source_type="edited_browser_speech_transcript",
            original_recognized_text="We manufacture packs.",
        ))
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id=?", (conversation.session_id,),
        ).fetchone()[0] == 0


def test_scoped_repository_does_not_enable_legacy_write_methods(scoped):
    path, store, food, _ = scoped
    repository = ProfileRepository(path, profile_access=food)
    with pytest.raises(ProfileAccessError):
        repository.save(store.load_profile(food), "unscoped_write", {})


def test_scoped_conversation_audit_failure_rolls_back(scoped):
    path, _, food, _ = scoped
    repository = ProfileRepository(path, profile_access=food)
    conversation = repository.create_conversation(food.profile_id, "owner", consent=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_message_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type='conversation_message_recorded'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        repository.append_conversation_message(conversation, 0, "test", {"ok": True})
    assert repository.read_conversation(conversation)["version"] == 0


def test_scoped_assistant_messages_preserve_turn_context(scoped):
    path, store, food, textile = scoped
    store.add_manual_fact(food, "annual_turnover: 10000000", expected_version=1)
    store.review_manual_fact(food, "annual_turnover", confirm=True, reviewer="Reviewer", expected_version=2)
    repository = ProfileRepository(path, profile_access=food)
    conversation = repository.create_conversation(food.profile_id, "owner", consent=True)
    service = ConversationService(repository, FakeConversationProvider())
    send(service, conversation, "My turnover is 1 crore.", 0)
    message_id = str(uuid4())
    reply = repository.append_assistant_message(
        conversation, 1, "I have noted your turnover.", message_id=message_id,
    )
    assert reply["version"] == 2
    assert repository.append_assistant_message(
        conversation, 1, "I have noted your turnover.", message_id=message_id,
    ) == reply
    history = repository.read_conversation(conversation)
    assert history["messages"][-1]["role"] == "assistant"
    with pytest.raises((ProfileAccessError, ConversationAccessError)):
        ProfileRepository(path, profile_access=textile).append_assistant_message(
            conversation, 2, "Wrong profile", message_id=str(uuid4()),
        )
    corrected = send(service, conversation, "Actually it is 80 lakh.", 2)
    assert corrected.ok
    pending = store.load_profile(food)
    assert pending.facts["annual_turnover"].pending_corrections[0].value == 8_000_000


def test_concurrent_scoped_conversation_writes_are_versioned(scoped):
    from orbix.database import ConversationVersionConflictError

    path, _, food, _ = scoped
    repository = ProfileRepository(path, profile_access=food)
    conversation = repository.create_conversation(food.profile_id, "owner", consent=True)
    barrier = Barrier(2)

    def append(text):
        barrier.wait()
        try:
            repository.append_conversation_message(conversation, 0, text, {"ok": True})
            return "saved"
        except ConversationVersionConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(append, ["first", "second"])) == ["conflict", "saved"]
    assert len(repository.read_conversation(conversation)["messages"]) == 1


def test_scoped_correction_review_stays_with_originating_profile(scoped):
    path, store, food, textile = scoped
    store.add_manual_fact(food, "annual_turnover: 10000000", expected_version=1)
    store.review_manual_fact(food, "annual_turnover", confirm=True, reviewer="Reviewer", expected_version=2)
    food_repo = ProfileRepository(path, profile_access=food)
    textile_repo = ProfileRepository(path, profile_access=textile)
    conversation = food_repo.create_conversation(food.profile_id, "owner", consent=True)
    service = ConversationService(food_repo, FakeConversationProvider())
    send(service, conversation, "My turnover is 1 crore.", 0)
    message = send(service, conversation, "Actually it is 80 lakh.", 1)
    pending = store.load_profile(food)
    assert pending.facts["annual_turnover"].pending_corrections
    with pytest.raises((ProfileAccessError, ConversationAccessError)):
        ConversationService(textile_repo, FakeConversationProvider()).resolve_correction(
            conversation, "annual_turnover", selection=message.message_id, reviewer="Reviewer",
            expected_version=2, expected_profile_version=pending.profile_version,
        )
    with pytest.raises(ConversationAccessError):
        food_repo.resolve_turnover_correction(
            food.profile_id, pending.profile_version, selection="original", reviewer="Reviewer",
        )
    resolved = service.resolve_correction(
        conversation, "annual_turnover", selection=message.message_id, reviewer="Reviewer",
        expected_version=2, expected_profile_version=pending.profile_version,
    )
    assert resolved.confirmed_value("annual_turnover") == (True, 8_000_000)
    assert store.load_profile(textile).facts == {}


def test_scoped_duplicate_correction_remains_idempotent(scoped):
    path, store, food, _ = scoped
    store.add_manual_fact(food, "annual_turnover: 10000000", expected_version=1)
    store.review_manual_fact(food, "annual_turnover", confirm=True, reviewer="Reviewer", expected_version=2)
    repo = ProfileRepository(path, profile_access=food)
    conversation = repo.create_conversation(food.profile_id, "owner", consent=True)
    service = ConversationService(repo, FakeConversationProvider())
    send(service, conversation, "My turnover is 1 crore.", 0)
    first = send(service, conversation, "Actually it is 80 lakh.", 1)
    send(service, conversation, "Actually it is 80 lakh.", first.version)
    assert len(store.load_profile(food).facts["annual_turnover"].pending_corrections) == 1


def pdf_bytes():
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.drawString(40, 750, "Business name: Test business")
    pdf.save()
    return buffer.getvalue()


def test_scoped_evidence_duplicate_uploads_and_reviews_are_isolated(scoped, tmp_path):
    path, store, food, textile = scoped
    upgrade_evidence_storage(path)
    first = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    second = EvidenceService(ProfileRepository(path, profile_access=textile), tmp_path / "evidence")
    content = pdf_bytes()
    food_record = first.ingest("food.pdf", content, food.profile_id, 1).record
    textile_record = second.ingest("textile.pdf", content, textile.profile_id, 1).record
    assert food_record.evidence_id != textile_record.evidence_id
    assert food_record.storage_key != textile_record.storage_key
    assert food_record.sha256 == textile_record.sha256
    assert first.ingest("again.pdf", content, food.profile_id, 1).duplicate
    assert [record.evidence_id for record in first.list_records()] == [food_record.evidence_id]
    with pytest.raises((ProfileAccessError, ValueError)):
        second.get_record(food_record.evidence_id)
    with pytest.raises((ProfileAccessError, ValueError)):
        second.link_requirement(food_record.evidence_id, "fssai-license-form-b")
    reviewed = first.update_review(
        food_record.evidence_id, EvidenceStatus.CONFIRMED, "Reviewed",
        expected_updated_at=food_record.updated_at, reviewer="Reviewer",
    )
    assert reviewed.status is EvidenceStatus.CONFIRMED
    assert second.get_record(textile_record.evidence_id).status is EvidenceStatus.AWAITING_REVIEW
    assert first.read_file(reviewed) == content
    assert len(store.list_audit_events(food)) > 0


def test_scoped_checklist_link_validation_preserves_records_and_audit(scoped, tmp_path):
    path, store, food, textile = scoped
    upgrade_evidence_storage(path)
    repository = ProfileRepository(path, profile_access=food)
    other = ProfileRepository(path, profile_access=textile)
    service = EvidenceService(repository, tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    service.link_requirement(record.evidence_id, "fssai-license-form-b")
    before = repository.get_evidence_record(record.evidence_id)
    events = store.list_audit_events(food)
    for identifier in ("unknown-document", " fssai-license-form-b", "bad/id"):
        with pytest.raises(ValueError):
            repository.add_evidence_requirement_link(record.evidence_id, identifier)
    with pytest.raises((ProfileAccessError, ValueError)):
        other.add_evidence_requirement_link(record.evidence_id, "fssai-license-form-b")
    assert repository.get_evidence_record(record.evidence_id) == before
    assert store.list_audit_events(food) == events


def test_scoped_download_read_rejects_other_invalid_and_revoked_access(scoped, tmp_path):
    path, store, food, textile = scoped
    upgrade_evidence_storage(path)
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    other = EvidenceService(ProfileRepository(path, profile_access=textile), tmp_path / "evidence")
    content = pdf_bytes()
    record = service.ingest("food.pdf", content, food.profile_id, 1).record
    assert service.read_file(record) == content
    with pytest.raises((ProfileAccessError, ValueError)):
        other.read_file(record)
    with pytest.raises(ValueError):
        service.get_record("../not-an-id")
    with pytest.raises(ProfileAccessError):
        ProfileRepository(path, profile_access=TabProfileAccess(food.profile_id, "invalid", food.session_id))
    store.revoke(food)
    with pytest.raises(ProfileAccessError):
        service.read_file(record)


def test_download_delivery_authorization_serializes_with_revocation(scoped, tmp_path):
    path, store, food, _ = scoped
    upgrade_evidence_storage(path)
    repository = ProfileRepository(path, profile_access=food)
    service = EvidenceService(repository, tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    started, finished = Event(), Event()

    def revoke():
        started.set()
        store.revoke(food)
        finished.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with repository.authorized_evidence_delivery(record.evidence_id) as current:
            assert current["evidence_id"] == record.evidence_id
            future = executor.submit(revoke)
            assert started.wait(2)
            assert not finished.wait(0.2)
        future.result(timeout=5)
    with pytest.raises(ProfileAccessError):
        with repository.authorized_evidence_delivery(record.evidence_id):
            pass


def test_download_delivery_releases_lock_with_an_active_reader(scoped, tmp_path):
    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    repository = ProfileRepository(path, profile_access=food)
    service = EvidenceService(repository, tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record

    reader = sqlite3.connect(path)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM evidence_documents").fetchone()
        with repository.authorized_evidence_delivery(record.evidence_id) as current:
            assert current["evidence_id"] == record.evidence_id
    finally:
        reader.close()


def test_download_delivery_fails_fast_when_another_writer_holds_lock(scoped, tmp_path):
    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    repository = ProfileRepository(path, profile_access=food)
    service = EvidenceService(repository, tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record

    writer = sqlite3.connect(path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with repository.authorized_evidence_delivery(record.evidence_id):
                pass
    finally:
        writer.close()


def test_scoped_evidence_review_requires_reviewer_and_preserves_history(scoped, tmp_path):
    path, store, food, textile = scoped
    upgrade_evidence_storage(path)
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    other = EvidenceService(ProfileRepository(path, profile_access=textile), tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    with pytest.raises(ValueError, match="reviewer"):
        service.update_review(
            record.evidence_id, EvidenceStatus.CONFIRMED, "Reviewed",
            expected_updated_at=record.updated_at,
        )
    updated = service.update_review(
        record.evidence_id, EvidenceStatus.CONFIRMED, "Reviewed",
        expected_updated_at=record.updated_at, reviewer="Reviewer A",
    )
    service.update_review(
        record.evidence_id, EvidenceStatus.REJECTED, "Incorrect",
        expected_updated_at=updated.updated_at, reviewer="Reviewer B",
    )
    history = service.review_history(record.evidence_id)
    assert [(item["status"], item["reviewer"]) for item in history] == [
        ("rejected", "Reviewer B"), ("confirmed", "Reviewer A"),
    ]
    with pytest.raises(ValueError):
        other.review_history(record.evidence_id)
    assert not [
        event for event in store.list_audit_events(textile)
        if event["event_type"] == "evidence_review_updated"
    ]
    store.revoke(food)
    with pytest.raises(ProfileAccessError):
        service.review_history(record.evidence_id)


def test_scoped_upload_does_not_commit_after_panel_disposal(scoped, tmp_path, monkeypatch):
    from orbix import evidence
    from orbix.scoped_evidence_ui import EvidencePanelLifecycle

    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    lifecycle = EvidencePanelLifecycle()
    entered, release = Event(), Event()
    extract = evidence._extract_text

    def delayed_extract(content, extension):
        entered.set()
        assert release.wait(5)
        return extract(content, extension)

    monkeypatch.setattr(evidence, "_extract_text", delayed_extract)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            service.ingest, "food.pdf", pdf_bytes(), food.profile_id, 1,
            persist_guard=lifecycle.commit,
        )
        assert entered.wait(5)
        lifecycle.dispose()
        release.set()
        with pytest.raises(ProfileAccessError):
            future.result(timeout=5)
    assert service.list_records() == []
    assert list((tmp_path / "evidence").iterdir()) == []


def test_scoped_review_guard_rejects_disposed_panel(scoped, tmp_path):
    from orbix.scoped_evidence_ui import EvidencePanelLifecycle

    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    lifecycle = EvidencePanelLifecycle()
    lifecycle.dispose()
    with pytest.raises(ProfileAccessError), lifecycle.commit():
        service.update_review(
            record.evidence_id, EvidenceStatus.CONFIRMED, "Reviewed",
            expected_updated_at=record.updated_at, reviewer="Reviewer",
        )
    assert service.get_record(record.evidence_id).status is EvidenceStatus.AWAITING_REVIEW


def test_scoped_review_waiting_for_database_is_cancelled_on_profile_switch(scoped, tmp_path, monkeypatch):
    from orbix.scoped_evidence_ui import EvidencePanelLifecycle

    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    repository = ProfileRepository(path, profile_access=food)
    service = EvidenceService(repository, tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    lifecycle = EvidencePanelLifecycle()
    started = Event()
    transaction = repository._authorized_transaction

    @contextmanager
    def announced(*args, **kwargs):
        if kwargs.get("write"):
            started.set()
        with transaction(*args, **kwargs) as connection:
            yield connection

    monkeypatch.setattr(repository, "_authorized_transaction", announced)
    with sqlite3.connect(path) as blocker, ThreadPoolExecutor(max_workers=1) as executor:
        blocker.execute("BEGIN IMMEDIATE")
        future = executor.submit(
            service.update_review, record.evidence_id, EvidenceStatus.CONFIRMED, "Reviewed",
            expected_updated_at=record.updated_at, reviewer="Reviewer", persist_guard=lifecycle.commit,
        )
        assert started.wait(5)
        lifecycle.dispose()
        blocker.rollback()
        with pytest.raises(ProfileAccessError):
            future.result(timeout=5)
    assert service.get_record(record.evidence_id).status is EvidenceStatus.AWAITING_REVIEW


def test_evidence_migration_rolls_back_ambiguous_ownership(scoped):
    path, _, food, _ = scoped
    with sqlite3.connect(path) as connection:
        connection.execute(
            """INSERT INTO evidence_documents VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("invalid", "invalid.pdf", "0" * 64, "uploaded", "{}", "2000", "2000"),
        )
    with pytest.raises(ValueError, match="ownership"):
        upgrade_evidence_storage(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM evidence_documents").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=6").fetchone()[0] == 0
        connection.execute("DELETE FROM evidence_documents WHERE evidence_id='invalid'")
    assert upgrade_evidence_storage(path)
    assert not upgrade_evidence_storage(path)


def test_evidence_migration_rolls_back_after_table_rebuild(scoped, monkeypatch):
    path, _, _, _ = scoped
    original = ProfileFoundation._connect

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            result = super().execute(sql, parameters)
            if sql.startswith("ALTER TABLE evidence_documents_v6 RENAME"):
                raise RuntimeError("injected migration failure")
            return result

    def failing_connect(self):
        connection = sqlite3.connect(self.path, factory=FailingConnection)
        connection.row_factory = sqlite3.Row
        return connection

    monkeypatch.setattr(ProfileFoundation, "_connect", failing_connect)
    with pytest.raises(RuntimeError, match="injected"):
        upgrade_evidence_storage(path)
    monkeypatch.setattr(ProfileFoundation, "_connect", original)
    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(evidence_documents)")}
        assert "profile_id" not in columns
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=6").fetchone()[0] == 0
    assert upgrade_evidence_storage(path)


def test_evidence_migration_cli_requires_offline_confirmation(scoped):
    path, _, _, _ = scoped
    command = [sys.executable, "-m", "orbix.profile_admin", "--database", str(path), "upgrade-evidence"]
    cancelled = subprocess.run(command, input="cancel\n", capture_output=True, text=True, check=False)
    assert cancelled.returncode != 0
    completed = subprocess.run(command, input="OFFLINE\n", capture_output=True, text=True, check=True)
    assert "Evidence storage upgraded." in completed.stdout
    assert not upgrade_evidence_storage(path)


@pytest.mark.database_writes(purpose="Create a legacy database and apply the evidence-storage migration")
def test_evidence_migration_preserves_existing_record_and_audit(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    repository = ProfileRepository(path)
    repository.load_or_create(BusinessProfile(profile_id="food"))
    evidence = EvidenceService(repository, tmp_path / "evidence")
    content = pdf_bytes()
    record = evidence.ingest("existing.pdf", content, "food", 1).record
    store = ProfileFoundation(path)
    store.migrate("food")
    upgrade_profile_access(path)
    with sqlite3.connect(path) as connection:
        before = connection.execute(
            """SELECT evidence_id, storage_key, sha256, status, record_json, created_at, updated_at
               FROM evidence_documents"""
        ).fetchall()
        events = connection.execute("SELECT * FROM audit_events").fetchall()
    upgrade_evidence_storage(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            """SELECT evidence_id, storage_key, sha256, status, record_json, created_at, updated_at
               FROM evidence_documents"""
        ).fetchall() == before
        assert connection.execute("SELECT * FROM audit_events").fetchall() == events
    upgrade_grant_lineage(path)
    tab_store = TabProfileFoundation(path)
    access = tab_store.claim("food", recover_profile_access(path, "food"))
    scoped_service = EvidenceService(ProfileRepository(path, profile_access=access), tmp_path / "evidence")
    assert scoped_service.read_file(scoped_service.get_record(record.evidence_id)) == content


def test_scoped_evidence_rejects_cross_profile_fact_link_and_tampering(scoped, tmp_path):
    path, store, food, textile = scoped
    upgrade_evidence_storage(path)
    textile_profile = store.add_manual_fact(textile, "business_activity: manufacturing", expected_version=1)
    textile_fact = textile_profile.facts["business_activity"]
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    with pytest.raises(ProfileAccessError):
        service.link_fact(record.evidence_id, textile_fact.fact_id)
    (tmp_path / "evidence" / record.storage_key).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="integrity"):
        service.read_file(record)


def test_scoped_evidence_cannot_prelink_another_profiles_fact(scoped, tmp_path):
    path, store, food, textile = scoped
    upgrade_evidence_storage(path)
    textile_profile = store.add_manual_fact(textile, "business_activity: manufacturing", expected_version=1)
    repo = ProfileRepository(path, profile_access=food)
    service = EvidenceService(repo, tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    forged = record.model_dump(mode="json")
    forged.update({
        "evidence_id": str(uuid4()), "storage_key": "new.pdf", "sha256": "a" * 64,
        "linked_fact_ids": [textile_profile.facts["business_activity"].fact_id],
    })
    with pytest.raises(ValueError, match="cannot contain"):
        repo.add_evidence_record(forged)
    forged["linked_fact_ids"] = []
    forged["storage_key"] = record.storage_key
    with pytest.raises(sqlite3.IntegrityError):
        repo.add_evidence_record(forged)


def test_scoped_evidence_review_rejects_concurrent_changes(scoped, tmp_path):
    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes(), food.profile_id, 1).record
    barrier = Barrier(2)

    def review(status):
        barrier.wait()
        try:
            service.update_review(
                record.evidence_id, status, "Reviewed",
                expected_updated_at=record.updated_at, reviewer="Reviewer",
            )
            return "saved"
        except ValueError as error:
            assert "changed" in str(error)
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(review, [EvidenceStatus.CONFIRMED, EvidenceStatus.REJECTED])) == [
            "conflict", "saved",
        ]
    assert service.get_record(record.evidence_id).updated_at > record.updated_at


def test_scoped_evidence_cleans_file_after_authorization_failure(scoped, tmp_path, monkeypatch):
    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    repository = ProfileRepository(path, profile_access=food)
    service = EvidenceService(repository, tmp_path / "evidence")

    def deny(_record):
        raise ProfileAccessError("Access revoked")

    monkeypatch.setattr(repository, "add_evidence_record", deny)
    with pytest.raises(ProfileAccessError):
        service.ingest("test.pdf", pdf_bytes(), food.profile_id, 1)
    assert list((tmp_path / "evidence").iterdir()) == []


def test_scoped_evidence_audit_failure_rolls_back_and_cleans_file(scoped, tmp_path):
    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_upload_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type='evidence_uploaded'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        service.ingest("test.pdf", pdf_bytes(), food.profile_id, 1)
    assert service.list_records() == []
    assert list((tmp_path / "evidence").iterdir()) == []


def test_concurrent_scoped_uploads_deduplicate_within_profile(scoped, tmp_path, monkeypatch):
    path, _, food, _ = scoped
    upgrade_evidence_storage(path)
    repository = ProfileRepository(path, profile_access=food)
    service = EvidenceService(repository, tmp_path / "evidence")
    original = repository.add_evidence_record
    barrier = Barrier(2)

    def synchronized(record):
        barrier.wait()
        original(record)

    monkeypatch.setattr(repository, "add_evidence_record", synchronized)
    content = pdf_bytes()
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(
            lambda name: service.ingest(name, content, food.profile_id, 1),
            ["first.pdf", "second.pdf"],
        ))
    assert results[0].record.evidence_id == results[1].record.evidence_id
    assert sorted(result.duplicate for result in results) == [False, True]
    assert len(list((tmp_path / "evidence").iterdir())) == 1


def test_tab_storage_revalidates_profile_and_conversation(scoped, monkeypatch):
    from orbix import profile_tab

    path, store, food, textile = scoped
    repository = ProfileRepository(path, profile_access=food)
    conversation = repository.create_conversation(food.profile_id, "owner", consent=True)
    responses = iter([
        True,
        {"profile_id": food.profile_id, "token": food.token, "session_id": food.session_id},
        True,
        {"session_id": conversation.session_id, "profile_id": food.profile_id,
         "owner_id": conversation.owner_id, "token": conversation.token},
        None,
        {"profile_id": food.profile_id, "token": food.token, "session_id": textile.session_id},
    ])
    scripts = []

    async def javascript(code, **_kwargs):
        scripts.append(code)
        return next(responses)

    monkeypatch.setattr(profile_tab.ui, "run_javascript", javascript)
    asyncio.run(profile_tab.store_profile_access(store, food))
    assert asyncio.run(profile_tab.restore_profile_access(store)) == food
    asyncio.run(profile_tab.store_conversation_access(repository, conversation))
    assert asyncio.run(profile_tab.restore_conversation_access(repository, conversation.session_id)) == conversation
    assert asyncio.run(profile_tab.restore_profile_access(store)) is None
    with pytest.raises(ProfileAccessError):
        asyncio.run(profile_tab.restore_profile_access(store))
    assert all("localStorage" not in script for script in scripts)
    assert all("sessionStorage" in script for script in scripts)


def test_scoped_conversation_recovery_excludes_other_profiles_and_invalid_tokens(scoped, monkeypatch):
    from orbix import profile_tab

    path, store, food, textile = scoped
    food_repo = ProfileRepository(path, profile_access=food)
    textile_repo = ProfileRepository(path, profile_access=textile)
    own = food_repo.create_conversation(food.profile_id, "owner", consent=True)
    other = textile_repo.create_conversation(textile.profile_id, "owner", consent=True)
    invalid_id = str(uuid4())
    payloads = {
        access.session_id: {
            "session_id": access.session_id, "profile_id": access.profile_id,
            "owner_id": access.owner_id, "token": access.token,
        }
        for access in (own, other)
    }
    payloads[invalid_id] = {
        "session_id": invalid_id, "profile_id": food.profile_id,
        "owner_id": "owner", "token": "invalid",
    }

    async def javascript(code, **_kwargs):
        if "ids: Object.keys" in code:
            return {"ids": list(payloads), "active": other.session_id}
        return next((value for key, value in payloads.items() if key in code), None)

    monkeypatch.setattr(profile_tab.ui, "run_javascript", javascript)
    recovered, active_id, invalid = asyncio.run(profile_tab.list_conversation_accesses(food_repo))
    assert recovered == [own]
    assert active_id == other.session_id
    assert invalid == 1
    store.revoke(food)
    with pytest.raises(ProfileAccessError):
        asyncio.run(profile_tab.list_conversation_accesses(food_repo))


def test_disposing_conversation_panel_cancels_inflight_work():
    from orbix.conversation_ui import ConversationPanelLifecycle

    async def run():
        lifecycle = ConversationPanelLifecycle()
        started = asyncio.Event()

        async def work():
            with lifecycle.track():
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(work())
        await started.wait()
        lifecycle.dispose()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not lifecycle.active

    asyncio.run(run())


def test_tab_profile_selection_validates_each_stored_grant(scoped, monkeypatch):
    from orbix import profile_tab

    _, store, food, textile = scoped
    valid_food = {"profile_id": food.profile_id, "token": food.token, "session_id": food.session_id}
    valid_textile = {"profile_id": textile.profile_id, "token": textile.token, "session_id": textile.session_id}
    responses = iter([
        [[profile_tab._PROFILE_PREFIX + food.profile_id, valid_food],
         [profile_tab._PROFILE_PREFIX + textile.profile_id, valid_textile],
         [profile_tab._PROFILE_PREFIX + "forged", valid_food],
         [profile_tab._PROFILE_PREFIX + "broken", None]],
        valid_textile,
        True,
        valid_food,
    ])
    scripts = []

    async def javascript(code, **_kwargs):
        scripts.append(code)
        return next(responses)

    monkeypatch.setattr(profile_tab.ui, "run_javascript", javascript)
    accesses, invalid = asyncio.run(profile_tab.list_profile_accesses(store))
    assert accesses == [food, textile]
    assert invalid == 2
    assert asyncio.run(profile_tab.select_profile_access(store, textile.profile_id)) == textile
    assert profile_tab._PROFILE_KEY in scripts[2]
    assert profile_tab._PROFILE_PREFIX + textile.profile_id in scripts[2]
    store.revoke(food)
    with pytest.raises(ProfileAccessError):
        asyncio.run(profile_tab.select_profile_access(store, food.profile_id))
    assert all("localStorage" not in script for script in scripts)


def test_tab_profile_selection_accepts_legacy_active_grant(scoped, monkeypatch):
    from orbix import profile_tab

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the sessionStorage scripts")
    _, store, food, textile = scoped
    storage = {
        profile_tab._PROFILE_KEY: json.dumps({
            "profile_id": food.profile_id, "token": food.token, "session_id": food.session_id,
        })
    }

    async def javascript(code, **_kwargs):
        nonlocal storage
        runner = """
            let input = '';
            process.stdin.on('data', chunk => input += chunk);
            process.stdin.on('end', () => {
                const request = JSON.parse(input);
                const sessionStorage = Object.assign({}, request.storage);
                Object.defineProperties(sessionStorage, {
                    getItem: {value: key => Object.hasOwn(sessionStorage, key) ? sessionStorage[key] : null},
                    setItem: {value: (key, value) => sessionStorage[key] = String(value)},
                    removeItem: {value: key => delete sessionStorage[key]}
                });
                globalThis.sessionStorage = sessionStorage;
                globalThis.window = {opener: null};
                const result = new Function(request.code)();
                process.stdout.write(JSON.stringify({result, storage: sessionStorage}));
            });
        """
        completed = subprocess.run(
            [node, "-e", runner], input=json.dumps({"code": code, "storage": storage}),
            text=True, capture_output=True, check=True,
        )
        response = json.loads(completed.stdout)
        storage = response["storage"]
        return response["result"]

    monkeypatch.setattr(profile_tab.ui, "run_javascript", javascript)
    assert asyncio.run(profile_tab.list_profile_accesses(store)) == ([food], 0)
    with pytest.raises(ProfileAccessError):
        asyncio.run(profile_tab.select_profile_access(store, textile.profile_id))
    assert asyncio.run(profile_tab.select_profile_access(store, food.profile_id)) == food
    assert profile_tab._PROFILE_PREFIX + food.profile_id in storage
    storage.pop(profile_tab._PROFILE_PREFIX + food.profile_id)
    storage["orbix.conversation.active.v1"] = "old-session"
    asyncio.run(profile_tab.clear_active_selection())
    assert profile_tab._PROFILE_KEY not in storage
    assert profile_tab._PROFILE_PREFIX + food.profile_id in storage
    assert "orbix.conversation.active.v1" not in storage
    storage[profile_tab._PROFILE_KEY] = "invalid"
    with pytest.raises(RuntimeError):
        asyncio.run(profile_tab.clear_active_selection())
    asyncio.run(profile_tab.clear_active_selection(discard_invalid=True))
    assert profile_tab._PROFILE_KEY not in storage
    assert profile_tab._PROFILE_PREFIX + food.profile_id in storage


def test_tab_sign_out_clears_storage_even_if_grant_is_revoked(scoped, monkeypatch):
    from orbix import profile_tab

    _, store, food, _ = scoped
    store.revoke(food)
    scripts = []

    async def javascript(code, **_kwargs):
        scripts.append(code)
        return True

    monkeypatch.setattr(profile_tab.ui, "run_javascript", javascript)
    asyncio.run(profile_tab.revoke_tab_access(store, food))
    assert len(scripts) == 1 and "removeItem" in scripts[0]
    invalid = TabProfileAccess(food.profile_id, "invalid", food.session_id)
    with pytest.raises(ProfileAccessError):
        asyncio.run(profile_tab.revoke_tab_access(store, invalid))
    assert len(scripts) == 2 and "removeItem" in scripts[1]

