import asyncio
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from urllib.error import URLError
from urllib.request import urlopen

import pytest

from orbix.catalog import load_catalog
from orbix.conversation import ConversationService
from orbix.database import (
    ConversationAccessError, ConversationVersionConflictError, ProfileRepository, ProfileVersionConflictError,
)
from orbix.domain import (
    BusinessFact, BusinessProfile, ConditionEvaluationStatus, FactStatus, evaluate_rules,
)
from orbix.providers import FakeConversationProvider


UTTERANCE = "My annual business turnover is 80 lakh rupees."


@pytest.fixture
def correction_case(tmp_path, register_test_database):
    path = register_test_database(
        tmp_path / "disposable-correction.sqlite3", purpose="Initialize the correction review fixture",
        expectation="writes",
    )
    repo = ProfileRepository(path)
    profile = BusinessProfile(
        profile_id="disposable-correction-test", is_synthetic=True,
        facts={"annual_turnover": BusinessFact(
            field_id="annual_turnover", value=10_000_000, value_qualifier="exact",
            status=FactStatus.CONFIRMED, source_type="test_fixture",
            source_reference="Disposable isolated correction test fixture",
            confirmed_by="test fixture",
        )},
    )
    repo.save(profile, "profile_initialized", {"source": "test_fixture"})
    access = repo.create_conversation(profile.profile_id, "test-owner", consent=True)
    service = ConversationService(repo, FakeConversationProvider())
    return repo, access, service


def propose(repo, access, service):
    result = asyncio.run(service.process_message(access, UTTERANCE, expected_version=0))
    assert result.ok
    profile = repo.load_latest(access.profile_id)
    assert profile is not None
    return result, profile


def registration_turnover_condition(profile):
    rules, sources = load_catalog()
    result = next(
        item for item in evaluate_rules(profile, rules, sources)
        if item.rule_id == "fssai-lr-registration-turnover-candidate"
    )
    return next(item for item in result.condition_evaluations if item.field_id == "annual_turnover")


@pytest.mark.parametrize(("selection", "expected"), [("correction", 8_000_000), ("original", 10_000_000)])
def test_isolated_turnover_review_preserves_history_and_rule_safety(correction_case, selection, expected):
    repo, access, service = correction_case
    result, pending = propose(repo, access, service)
    fact = pending.facts["annual_turnover"]
    assert fact.value == 10_000_000
    assert len(fact.pending_corrections) == 1
    assert fact.pending_corrections[0].value == 8_000_000
    assert pending.confirmed_value("annual_turnover") == (False, None)
    condition = registration_turnover_condition(pending)
    assert condition.status is ConditionEvaluationStatus.CONTRADICTORY
    assert condition.actual_value is None

    reviewed = service.resolve_correction(
        access, "annual_turnover", selection=result.message_id if selection == "correction" else "original",
        reviewer="test reviewer", expected_version=result.version,
        expected_profile_version=pending.profile_version,
    )
    assert reviewed.confirmed_value("annual_turnover") == (True, expected)
    assert reviewed.facts["annual_turnover"].confirmed_by == "test reviewer"
    assert not reviewed.facts["annual_turnover"].pending_corrections
    assert registration_turnover_condition(reviewed).actual_value == expected

    reopened = ProfileRepository(repo.path)
    assert reopened.load_latest(access.profile_id) == reviewed
    with sqlite3.connect(repo.path) as connection:
        versions = [BusinessProfile.model_validate_json(row[0]) for row in connection.execute(
            "SELECT profile_json FROM business_profiles WHERE profile_id = ? ORDER BY profile_version",
            (access.profile_id,),
        )]
    assert versions[0].facts["annual_turnover"].value == 10_000_000
    assert versions[1].facts["annual_turnover"].pending_corrections[0].value == 8_000_000
    events = [event for event in reopened.list_events() if event["event_type"] == "turnover_correction_resolved"]
    assert len(events) == 1
    assert events[0]["details"]["reviewer"] == "test reviewer"
    assert len(reopened.read_conversation(access)["messages"]) == 1


def test_isolated_correction_requires_reviewer_and_current_profile_version(correction_case):
    repo, access, service = correction_case
    result, pending = propose(repo, access, service)
    with pytest.raises(ValueError, match="reviewer"):
        service.resolve_correction(
            access, "annual_turnover", selection=result.message_id, reviewer=" ",
            expected_version=result.version, expected_profile_version=pending.profile_version,
        )
    assert repo.load_latest(access.profile_id) == pending
    repo.save(pending, "test_unrelated_save", {})
    with pytest.raises(ProfileVersionConflictError):
        service.resolve_correction(
            access, "annual_turnover", selection=result.message_id, reviewer="test reviewer",
            expected_version=result.version, expected_profile_version=pending.profile_version,
        )
    assert repo.load_latest(access.profile_id).confirmed_value("annual_turnover") == (False, None)


def test_isolated_correction_rolls_back_if_review_audit_fails(correction_case):
    repo, access, service = correction_case
    result, pending = propose(repo, access, service)
    events = repo.list_events()
    with sqlite3.connect(repo.path) as connection:
        connection.execute("""
            CREATE TRIGGER reject_test_correction_audit BEFORE INSERT ON audit_events
            WHEN NEW.event_type = 'turnover_correction_resolved'
            BEGIN SELECT RAISE(ABORT, 'test audit failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="test audit failure"):
        service.resolve_correction(
            access, "annual_turnover", selection=result.message_id, reviewer="test reviewer",
            expected_version=result.version, expected_profile_version=pending.profile_version,
        )
    assert repo.load_latest(access.profile_id) == pending
    assert repo.list_events() == events


def test_isolated_concurrent_correction_reviews_save_only_one_decision(correction_case):
    repo, access, service = correction_case
    result, pending = propose(repo, access, service)
    barrier = Barrier(2)

    def review():
        barrier.wait()
        try:
            service.resolve_correction(
                access, "annual_turnover", selection=result.message_id, reviewer="test reviewer",
                expected_version=result.version, expected_profile_version=pending.profile_version,
            )
            return "saved"
        except ProfileVersionConflictError:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: review(), range(2)))
    assert sorted(outcomes) == ["saved", "stale"]
    assert repo.load_latest(access.profile_id).confirmed_value("annual_turnover") == (True, 8_000_000)
    assert sum(event["event_type"] == "turnover_correction_resolved" for event in repo.list_events()) == 1


def test_isolated_concurrent_correction_submissions_accept_only_one_version(correction_case):
    repo, access, service = correction_case
    barrier = Barrier(2)

    def submit():
        barrier.wait()
        try:
            asyncio.run(service.process_message(access, UTTERANCE, expected_version=0))
            return "saved"
        except ConversationVersionConflictError:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: submit(), range(2)))
    assert sorted(outcomes) == ["saved", "stale"]
    profile = repo.load_latest(access.profile_id)
    assert len(profile.facts["annual_turnover"].pending_corrections) == 1
    assert len(repo.read_conversation(access)["messages"]) == 1


def test_duplicate_correction_submission_should_not_create_duplicate_pending_items(correction_case):
    repo, access, service = correction_case
    first, _ = propose(repo, access, service)
    second = asyncio.run(service.process_message(access, UTTERANCE, expected_version=first.version))
    assert second.ok
    assert "already" in second.response_text.lower()
    profile = repo.load_latest(access.profile_id)
    assert len(profile.facts["annual_turnover"].pending_corrections) == 1
    assert profile.facts["annual_turnover"].pending_corrections[0].message_id == first.message_id
    state = service.get_state(access)
    assert len(state.pending_reviews) == 1
    assert state.pending_reviews[0].review_type == "correction"
    messages = repo.read_conversation(access)["messages"]
    assert len(messages) == 2
    assert messages[-1]["interpretation"]["existing_correction_id"] == first.message_id
    from orbix.review_center import review_summary
    assert review_summary(profile, [], []).information_waiting == 1
    reviewed = service.resolve_correction(
        access, "annual_turnover", selection=first.message_id, reviewer="test reviewer",
        expected_version=second.version, expected_profile_version=profile.profile_version,
    )
    assert review_summary(reviewed, [], []).information_waiting == 0
    assert review_summary(reviewed, [], []).completed_reviews == 1
    assert not service.get_state(access).pending_reviews


def test_different_and_later_corrections_remain_reviewable(correction_case):
    repo, access, service = correction_case
    first, _ = propose(repo, access, service)
    other = asyncio.run(service.process_message(
        access, "My annual business turnover is 70 lakh rupees.", expected_version=first.version,
    ))
    pending = repo.load_latest(access.profile_id)
    assert [c.value for c in pending.facts["annual_turnover"].pending_corrections] == [8_000_000, 7_000_000]
    service.resolve_correction(
        access, "annual_turnover", selection="original", reviewer="test reviewer",
        expected_version=other.version, expected_profile_version=pending.profile_version,
    )
    again = asyncio.run(service.process_message(access, UTTERANCE, expected_version=other.version))
    assert again.ok
    assert "already" not in again.response_text.lower()
    assert repo.load_latest(access.profile_id).facts["annual_turnover"].pending_corrections[0].message_id == again.message_id
    assert [(p.message_id, p.review_type) for p in service.get_state(access).pending_reviews] == [
        (again.message_id, "correction"),
    ]


def test_duplicate_retry_after_concurrent_version_conflict(correction_case):
    repo, access, service = correction_case
    first, pending = propose(repo, access, service)
    with pytest.raises(ConversationVersionConflictError):
        asyncio.run(service.process_message(access, UTTERANCE, expected_version=0))
    result = asyncio.run(service.process_message(access, UTTERANCE, expected_version=first.version))
    assert "already" in result.response_text.lower()
    assert repo.load_latest(access.profile_id).profile_version == pending.profile_version


def test_duplicate_does_not_skip_stale_profile_check(correction_case):
    repo, access, service = correction_case
    first, pending = propose(repo, access, service)
    repo.save(pending, "test_unrelated_save", {})
    with pytest.raises(ProfileVersionConflictError):
        repo.append_conversation_message(
            access, first.version, UTTERANCE, {"ok": True},
            turnover_correction={"value": 8_000_000, "qualifier": "exact"},
            expected_profile_version=pending.profile_version,
        )


def test_standalone_voice_duplicate_is_a_no_op(correction_case):
    repo, access, _ = correction_case
    text = "My annual turnover is 1 crore. Actually it is 80 lakh."
    first = repo.record_voice_turnover_correction(
        access.profile_id, 1, text, source_type="typed_transcript", consent=True,
    )
    second = repo.record_voice_turnover_correction(
        access.profile_id, first.profile_version, text, source_type="typed_transcript", consent=True,
    )
    assert second.profile_version == first.profile_version
    assert len(second.facts["annual_turnover"].pending_corrections) == 1


def test_duplicate_in_another_conversation_preserves_review_ownership(correction_case):
    repo, access, service = correction_case
    _, pending = propose(repo, access, service)
    other = repo.create_conversation(access.profile_id, "other-owner", consent=True)
    duplicate = asyncio.run(service.process_message(other, UTTERANCE, expected_version=0))
    assert "already" in duplicate.response_text.lower()
    assert len(repo.load_latest(access.profile_id).facts["annual_turnover"].pending_corrections) == 1
    with pytest.raises(ConversationAccessError):
        service.resolve_correction(
            other, "annual_turnover", selection="original", reviewer="other",
            expected_version=duplicate.version, expected_profile_version=pending.profile_version,
        )


def test_incomplete_correction_repeated_verbatim_has_one_hold(correction_case):
    repo, access, service = correction_case
    text = "Actually my annual turnover is wrong."
    first = asyncio.run(service.process_message(access, text, expected_version=0))
    second = asyncio.run(service.process_message(access, text, expected_version=first.version))
    assert second.version == 2
    assert len(repo.load_latest(access.profile_id).facts["annual_turnover"].pending_corrections) == 1


def test_non_turnover_correction_duplicate_reuses_pending_item(correction_case):
    repo, access, service = correction_case
    text = "Actually the business constitution is an LLP."
    first = asyncio.run(service.process_message(access, text, expected_version=0))
    second = asyncio.run(service.process_message(access, text, expected_version=first.version))
    assert "already" in second.response_text.lower()
    corrections = repo.load_latest(access.profile_id).facts["business_constitution"].pending_corrections
    assert len(corrections) == 1
    assert corrections[0].message_id == first.message_id


def test_failed_duplicate_audit_rolls_back_and_can_be_retried(correction_case):
    repo, access, service = correction_case
    first, pending = propose(repo, access, service)
    with sqlite3.connect(repo.path) as connection:
        connection.execute("""
            CREATE TRIGGER reject_test_message_audit BEFORE INSERT ON audit_events
            WHEN NEW.event_type = 'conversation_message_recorded'
            BEGIN SELECT RAISE(ABORT, 'test message audit failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="test message audit failure"):
        asyncio.run(service.process_message(access, UTTERANCE, expected_version=first.version))
    assert repo.load_latest(access.profile_id) == pending
    assert len(repo.read_conversation(access)["messages"]) == 1
    with sqlite3.connect(repo.path) as connection:
        connection.execute("DROP TRIGGER reject_test_message_audit")
    retried = asyncio.run(service.process_message(access, UTTERANCE, expected_version=first.version))
    assert "already" in retried.response_text.lower()
    assert len(repo.load_latest(access.profile_id).facts["annual_turnover"].pending_corrections) == 1


def test_test_fixture_dossier_marks_exports_without_changing_normal_defaults(correction_case):
    import pymupdf

    from orbix.dossier import build_dossier
    from orbix.exports import dossier_json_bytes, dossier_pdf_bytes

    repo, access, _ = correction_case
    profile = repo.load_latest(access.profile_id)
    test_dossier = build_dossier(profile, [], [], test_fixture=True)
    assert any("TEST DATA" in item for item in test_dossier.limitations)
    assert b"TEST DATA" in dossier_json_bytes(test_dossier)
    with pymupdf.open(stream=dossier_pdf_bytes(test_dossier), filetype="pdf") as document:
        assert "TEST DATA" in document[0].get_text()
    assert any("TEST DATA" in item for item in build_dossier(profile, [], []).limitations)
    normal = BusinessProfile(profile_id="normal")
    assert not any("TEST DATA" in item for item in build_dossier(normal, [], []).limitations)


@pytest.mark.parametrize(("fixture_flag", "source", "expected"), [
    (False, "typed_transcript", False),
    (True, "typed_transcript", True),
    (False, "test_fixture", True),
])
def test_fixture_marker_on_all_main_pages_and_default_unchanged(
    tmp_path, fixture_flag, source, expected, register_test_database,
):
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "config"
    config.mkdir()
    for name in ("rules.json", "sources.json"):
        shutil.copyfile(root / "data" / name, config / name)
    profile = BusinessProfile(
        profile_id="page-fixture", is_synthetic=True,
        facts={"annual_turnover": BusinessFact(
            field_id="annual_turnover", value=10_000_000, value_qualifier="exact",
            status=FactStatus.CONFIRMED, source_type=source,
        )},
    )
    (config / "demo_profile.json").write_text(profile.model_dump_json(), encoding="utf-8")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    (tmp_path / "data").mkdir()
    register_test_database(
        tmp_path / "data" / "orbix.sqlite3",
        purpose="Persist the disposable profile served by the application subprocess",
        expectation="writes",
    )
    env = os.environ.copy()
    env.update({
        "ORBIX_CONFIG_DIR": str(config), "ORBIX_DATA_DIR": str(tmp_path / "data"),
        "ORBIX_HOST": "127.0.0.1", "ORBIX_PORT": str(port),
    })
    env.pop("ORBIX_TEST_FIXTURE", None)
    if fixture_flag:
        env["ORBIX_TEST_FIXTURE"] = "1"
    process = subprocess.Popen(
        [sys.executable, "main.py"], cwd=root, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 20
        while True:
            if process.poll() is not None:
                pytest.fail(f"Isolated application exited with code {process.returncode}")
            try:
                with urlopen(base + "/", timeout=2) as response:
                    response.read()
                break
            except URLError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        for route in ("/", "/identity", "/voice", "/review", "/dossier"):
            with urlopen(base + route, timeout=10) as response:
                html = response.read().decode("utf-8")
            assert ("TEST DATA" in html) is expected, route
            if route == "/identity":
                assert ("Test information" in html) is expected
            if route == "/voice":
                assert "Business compliance assistant" in html
                assert "orbix-chat-scroll" in html
                assert "Send to ORBIX" in html
                assert "Attach a document" in html
                assert "Start listening" in html
    finally:
        process.terminate()
        process.wait(timeout=10)
