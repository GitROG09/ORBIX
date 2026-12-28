import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock

import pytest

from orbix.database import ProfileRepository, ProfileVersionConflictError
from orbix.domain import BusinessProfile
from orbix.profile_admin import recover_profile_access, upgrade_grant_lineage, upgrade_profile_access
from orbix.profile_store import (
    ProfileAccessError,
    ProfileFoundation,
    TabProfileAccess,
    TabProfileFoundation,
)


@pytest.fixture
def migrated(tmp_path, register_test_database):
    path = register_test_database(
        tmp_path / "test.sqlite3", purpose="Initialize the migrated profile-access fixture",
        expectation="writes",
    )
    repository = ProfileRepository(path)
    original = repository.load_or_create(BusinessProfile(profile_id="legacy", business_name="Test"))
    store = ProfileFoundation(path)
    first = store.claim("legacy", store.migrate("legacy"))
    second = store.create_profile("Second")
    return path, original, store, first, second


def test_upgrade_invalidates_v4_without_changing_profiles(migrated):
    path, original, old_store, first, second = migrated
    before_first = old_store.load_profile(first)
    before_second = old_store.load_profile(second)
    assert upgrade_profile_access(path) is True
    assert upgrade_profile_access(path) is False
    for access in (first, second):
        with pytest.raises(ProfileAccessError):
            old_store.load_profile(access)
    with pytest.raises(ProfileAccessError):
        old_store.create_profile("Unscoped")
    with sqlite3.connect(path) as connection:
        profiles = connection.execute(
            "SELECT profile_json FROM business_profiles ORDER BY profile_id"
        ).fetchall()
        assert sorted(row[0] for row in profiles) == sorted(
            [before_first.model_dump_json(), before_second.model_dump_json()]
        )
        assert connection.execute("SELECT COUNT(*) FROM profile_grants").fetchone()[0] == 0
    assert before_first == original


@pytest.mark.database_writes(purpose="Create a legacy database and upgrade it to profile access v5")
def test_upgrade_invalidates_unclaimed_v4_setup_code(tmp_path):
    path = tmp_path / "test.sqlite3"
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy"))
    old_store = ProfileFoundation(path)
    old_code = old_store.migrate("legacy")
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    with pytest.raises(ProfileAccessError):
        TabProfileFoundation(path).claim("legacy", old_code)
    code = recover_profile_access(path, "legacy")
    assert TabProfileFoundation(path).claim("legacy", code).profile_id == "legacy"


def test_upgrade_rolls_back_after_audit_failure(migrated):
    path, _, old_store, first, second = migrated
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_v5_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type='profile_grants_invalidated'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        upgrade_profile_access(path)
    assert old_store.load_profile(first).profile_id == first.profile_id
    assert old_store.load_profile(second).profile_id == second.profile_id
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT count(*) FROM schema_migrations WHERE version=5"
        ).fetchone()[0] == 0
        connection.execute("DROP TRIGGER reject_v5_audit")
    assert upgrade_profile_access(path) is True


@pytest.mark.database_writes(purpose="Create a legacy database with records and upgrade it to profile access v5")
def test_upgrade_preserves_conversation_evidence_and_existing_audit(tmp_path):
    import io

    from reportlab.pdfgen import canvas
    from orbix.evidence import EvidenceService

    path = tmp_path / "records.sqlite3"
    repository = ProfileRepository(path)
    repository.load_or_create(BusinessProfile(profile_id="legacy"))
    conversation = repository.create_conversation("legacy", "owner", consent=True)
    repository.append_conversation_message(conversation, 0, "test", {"ok": True})
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.drawString(40, 750, "Synthetic evidence")
    pdf.save()
    evidence = EvidenceService(repository, tmp_path / "evidence").ingest(
        "test.pdf", buffer.getvalue(), "legacy", 1,
    ).record
    store = ProfileFoundation(path)
    old = store.claim("legacy", store.migrate("legacy"))
    with sqlite3.connect(path) as connection:
        before = {
            table: connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("business_profiles", "conversation_sessions", "conversation_messages", "evidence_documents")
        }
        audit = connection.execute("SELECT * FROM audit_events").fetchall()
    upgrade_profile_access(path)
    with sqlite3.connect(path) as connection:
        for table, rows in before.items():
            assert connection.execute(f"SELECT * FROM {table}").fetchall() == rows
        assert connection.execute("SELECT * FROM audit_events").fetchall()[:len(audit)] == audit
    upgrade_grant_lineage(path)
    access = TabProfileFoundation(path).claim("legacy", recover_profile_access(path, "legacy"))
    scoped = TabProfileFoundation(path)
    assert scoped.read_conversation(access, conversation)["messages"][0]["text"] == "test"
    assert scoped.get_evidence_record(access, evidence.evidence_id)["profile_id"] == old.profile_id


def test_recovery_grants_are_scoped_session_bound_and_single_use(migrated):
    path, _, old_store, first, second = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    first_code = recover_profile_access(path, first.profile_id)
    second_code = recover_profile_access(path, second.profile_id)
    store = TabProfileFoundation(path)
    access = store.claim(first.profile_id, first_code)
    other = store.claim(second.profile_id, second_code)
    assert store.load_profile(access).profile_id == first.profile_id
    assert store.load_profile(other).profile_id == second.profile_id
    assert access.session_id != other.session_id
    for invalid in (
        TabProfileAccess(second.profile_id, access.token, access.session_id),
        TabProfileAccess(first.profile_id, access.token, other.session_id),
    ):
        with pytest.raises(ProfileAccessError):
            store.load_profile(invalid)
    with pytest.raises(ProfileAccessError):
        store.claim(first.profile_id, first_code)
    with sqlite3.connect(path) as connection:
        assert access.token not in repr(connection.execute("SELECT * FROM profile_tab_grants").fetchall())
        assert first_code not in repr(connection.execute("SELECT * FROM profile_claims").fetchall())
    with pytest.raises(ProfileAccessError):
        old_store.claim(first.profile_id, first_code)


def test_browser_onboarding_redeems_one_time_codes_without_recording_them(migrated, caplog):
    from orbix.profile_onboarding import ProfileOnboarding

    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    onboarding = ProfileOnboarding(store)
    first_code = recover_profile_access(path, first.profile_id)
    first_access = onboarding.redeem(first.profile_id, first_code)
    assert store.get_metadata(first_access).profile_id == first.profile_id
    with pytest.raises(ProfileAccessError, match="Profile access is unavailable"):
        onboarding.redeem(first.profile_id, first_code)
    recovery_code = recover_profile_access(path, first.profile_id)
    recovered = onboarding.redeem(first.profile_id, recovery_code)
    with pytest.raises(ProfileAccessError):
        store.get_metadata(first_access)
    assert store.get_metadata(recovered).profile_id == first.profile_id
    with sqlite3.connect(path) as connection:
        audit = repr(connection.execute("SELECT * FROM audit_events").fetchall())
        grants = repr(connection.execute("SELECT * FROM profile_tab_grants").fetchall())
    for secret in (first_code, recovery_code, first_access.token, recovered.token):
        assert secret not in audit
        assert secret not in grants
        assert secret not in caplog.text


def test_browser_onboarding_limits_invalid_attempts_globally(migrated, monkeypatch):
    from orbix import profile_onboarding

    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    code = recover_profile_access(path, first.profile_id)
    clock = [1000.0]
    monkeypatch.setattr(profile_onboarding, "monotonic", lambda: clock[0])
    onboarding = profile_onboarding.ProfileOnboarding(TabProfileFoundation(path))
    for profile_id, bad_code in [
        ("not-a-profile", "bad"), (first.profile_id, ""), (first.profile_id, None),
        (first.profile_id, "not a code"), (first.profile_id, "x" * 257),
    ]:
        with pytest.raises(ProfileAccessError, match="Profile access is unavailable"):
            onboarding.redeem(profile_id, bad_code)
    with pytest.raises(ProfileAccessError, match="Profile access is unavailable"):
        onboarding.redeem(first.profile_id, code)
    clock[0] += 61
    assert onboarding.redeem(first.profile_id, code).profile_id == first.profile_id


def test_browser_onboarding_concurrent_redemption_is_single_use(migrated):
    from orbix.profile_onboarding import ProfileOnboarding

    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    code = recover_profile_access(path, first.profile_id)
    onboarding = ProfileOnboarding(TabProfileFoundation(path))
    barrier = Barrier(2)

    def redeem():
        barrier.wait()
        try:
            return onboarding.redeem(first.profile_id, code)
        except ProfileAccessError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: redeem(), range(2)))
    assert sum(access is not None for access in outcomes) == 1


def test_browser_onboarding_attempt_limit_is_thread_safe(migrated, monkeypatch):
    from orbix.profile_onboarding import ProfileOnboarding

    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    attempts = []
    lock = Lock()

    def reject(profile_id, code):
        with lock:
            attempts.append((profile_id, code))
        raise ProfileAccessError("Profile access is unavailable.")

    monkeypatch.setattr(store, "claim", reject)
    onboarding = ProfileOnboarding(store)
    barrier = Barrier(12)

    def redeem(_):
        barrier.wait()
        with pytest.raises(ProfileAccessError):
            onboarding.redeem(first.profile_id, "invalid-code")

    with ThreadPoolExecutor(max_workers=12) as executor:
        list(executor.map(redeem, range(12)))
    assert len(attempts) == 5


def test_expiry_revocation_and_offline_recovery(migrated):
    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE profile_tab_grants SET expires_at=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),),
        )
    with pytest.raises(ProfileAccessError):
        store.load_profile(access)
    renewed = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    assert store.load_profile(renewed).profile_id == first.profile_id
    store.revoke(renewed)
    with pytest.raises(ProfileAccessError):
        store.load_profile(renewed)
    again = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    assert store.load_profile(again).profile_id == first.profile_id
    events = store.list_audit_events(again)
    assert {"profile_access_recovery_reset", "profile_access_revoked", "profile_grants_invalidated"} <= {
        event["event_type"] for event in events
    }


def test_recovery_failure_preserves_existing_grant(migrated):
    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_recovery_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type='profile_access_recovery_reset'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        recover_profile_access(path, first.profile_id)
    assert store.load_profile(access).profile_id == first.profile_id


def test_offline_recovery_command_requires_confirmation(migrated):
    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    command = [
        sys.executable, "-m", "orbix.profile_admin", "--database", str(path),
        "recover", "--profile-id", first.profile_id,
    ]
    cancelled = subprocess.run(command, input="cancel\n", capture_output=True, text=True, check=False)
    assert cancelled.returncode != 0
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM profile_tab_grants").fetchone()[0] == 0
    completed = subprocess.run(command, input="OFFLINE\n", capture_output=True, text=True, check=True)
    code = completed.stdout.strip().splitlines()[-1]
    assert TabProfileFoundation(path).claim(first.profile_id, code).profile_id == first.profile_id


def test_additional_tab_grant_cannot_extend_expiry_and_follows_parent(migrated):
    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    other_tab = store.issue_additional_tab(access)
    assert other_tab.session_id != access.session_id
    assert other_tab.token != access.token
    assert store.load_profile(other_tab).profile_id == first.profile_id
    with sqlite3.connect(path) as connection:
        expiries = connection.execute(
            "SELECT expires_at FROM profile_tab_grants WHERE profile_id=?", (first.profile_id,)
        ).fetchall()
    assert len(expiries) == 2 and expiries[0] == expiries[1]
    store.revoke(access)
    with pytest.raises(ProfileAccessError):
        store.load_profile(access)
    with pytest.raises(ProfileAccessError):
        store.load_profile(other_tab)


def test_scoped_manual_fact_requires_review_and_versions(migrated):
    path, _, _, first, second = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    other = store.claim(second.profile_id, recover_profile_access(path, second.profile_id))
    profile = store.add_manual_fact(access, "annual_turnover: around 80 lakh", expected_version=1)
    assert profile.facts["annual_turnover"].value_qualifier == "approximate"
    assert not profile.confirmed_value("annual_turnover")[0]
    with pytest.raises(ProfileAccessError):
        store.add_manual_fact(
            TabProfileAccess(other.profile_id, access.token, access.session_id),
            "business_activity: manufacturing", expected_version=1,
        )
    with pytest.raises(ProfileVersionConflictError):
        store.review_manual_fact(
            access, "annual_turnover", confirm=True, reviewer="Reviewer", expected_version=1,
        )
    reviewed = store.review_manual_fact(
        access, "annual_turnover", confirm=True, reviewer="Reviewer", expected_version=2,
    )
    assert reviewed.facts["annual_turnover"].value_qualifier == "approximate"
    assert not reviewed.confirmed_value("annual_turnover")[0]
    assert store.load_profile(other).facts == {}


def test_scoped_manual_fact_audit_atomicity_and_concurrent_writes(migrated):
    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_fact_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type='transcript_fact_candidate_added'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        store.add_manual_fact(access, "business_activity: manufacturing", expected_version=1)
    assert store.load_profile(access).profile_version == 1
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TRIGGER reject_fact_audit")
    barrier = Barrier(2)

    def update(value):
        barrier.wait()
        try:
            store.add_manual_fact(access, f"business_activity: {value}", expected_version=1)
            return "saved"
        except ProfileVersionConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(update, ["manufacturing", "retail"])) == ["conflict", "saved"]


@pytest.mark.parametrize(("choose_candidate", "expected"), [(False, "manufacturing"), (True, "retail")])
def test_scoped_manual_fact_conflict_requires_explicit_review(migrated, choose_candidate, expected):
    path, _, _, first, _ = migrated
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim(first.profile_id, recover_profile_access(path, first.profile_id))
    store.add_manual_fact(access, "business_activity: manufacturing", expected_version=1)
    store.review_manual_fact(access, "business_activity", confirm=True, reviewer="Reviewer", expected_version=2)
    conflict = store.add_manual_fact(access, "business_activity: retail", expected_version=3)
    assert not conflict.confirmed_value("business_activity")[0]
    with pytest.raises(ValueError):
        store.review_manual_fact(access, "business_activity", confirm=True, reviewer="Reviewer", expected_version=4)
    resolved = store.resolve_manual_fact_conflict(
        access, "business_activity", choose_candidate=choose_candidate, reviewer="Reviewer", expected_version=4,
    )
    assert resolved.confirmed_value("business_activity") == (True, expected)
