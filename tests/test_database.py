from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from threading import Barrier, Event, Lock
import time
from urllib.error import URLError
from urllib.request import urlopen

import pytest
from pydantic import ValidationError

from orbix.database import ProfileRepository, ProfileVersionConflictError
from orbix.domain import BusinessFact, BusinessProfile, SourceReference


pytestmark = pytest.mark.database_writes(
    purpose="Tests construct ProfileRepository on new temporary databases; the constructor initializes the schema, so each database is written.",
)


def test_profile_versions_and_audit_events_are_persisted(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    initial = BusinessProfile(profile_id="test")

    version_one = repository.load_or_create(initial)
    version_two = repository.save(
        version_one.model_copy(update={"business_name": "Example"}),
        "business_name_updated",
        {"field": "business_name"},
    )
    version_three = repository.save(
        version_two.model_copy(update={"business_name": "Updated"}),
        "business_name_updated",
        {"field": "business_name"},
    )

    loaded = repository.load_latest("test")
    events = repository.list_events()

    assert version_one.profile_version == 1
    assert version_two.profile_version == 2
    assert version_three.profile_version == 3
    assert loaded is not None
    assert loaded.business_name == "Updated"
    assert len(events) == 3
    assert events[0]["event_type"] == "business_name_updated"
    assert events[0]["profile_version"] == 3


def test_schedule_assessment_save_is_versioned_and_stale_edits_are_audited_only_on_success(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    initial = repository.load_or_create(BusinessProfile(profile_id="screen"))
    fact = BusinessFact(field_id="schedule_1_screen", value={
        "I": {"state": "not_applicable", "reviewed_by": "reviewer", "support": "Reviewed"}
    }, status="confirmed")
    edited = initial.model_copy(update={"facts": {"schedule_1_screen": fact}})
    saved = repository.save(edited, "schedule_1_assessment_updated", {"criterion": "I"})
    assert saved.profile_version == 2
    assert repository.load_latest("screen").facts["schedule_1_screen"].value["I"]["state"] == "not_applicable"
    events = repository.list_events()
    with pytest.raises(ProfileVersionConflictError):
        repository.save(edited, "schedule_1_assessment_updated", {"criterion": "II"})
    assert repository.list_events() == events


def test_stale_profile_save_is_rejected_without_writing_then_reload_allows_update(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    version_one = repository.load_or_create(BusinessProfile(profile_id="test"))
    edit_a = version_one.model_copy(update={"business_name": "First edit"})
    edit_b = version_one.model_copy(update={"business_name": "Stale edit"})

    version_two = repository.save(edit_a, "edit_a", {"business_name": "First edit"})
    events_before_rejection = repository.list_events()

    with pytest.raises(ProfileVersionConflictError, match="version conflict"):
        repository.save(edit_b, "edit_b", {"business_name": "Stale edit"})

    latest_after_rejection = repository.load_latest("test")
    assert latest_after_rejection is not None
    assert latest_after_rejection.profile_version == 2
    assert latest_after_rejection.business_name == "First edit"
    assert repository.list_events() == events_before_rejection

    version_three = repository.save(
        latest_after_rejection.model_copy(update={"business_name": "Reloaded edit"}),
        "edit_after_reload",
        {"business_name": "Reloaded edit"},
    )

    assert version_two.profile_version == 2
    assert version_three.profile_version == 3
    assert repository.load_latest("test").business_name == "Reloaded edit"
    assert [event["event_type"] for event in repository.list_events()] == [
        "edit_after_reload",
        "edit_a",
        "profile_initialized",
    ]


def test_concurrent_updates_from_same_version_allow_only_one_writer(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    version_one = repository.load_or_create(BusinessProfile(profile_id="test"))
    candidates = [
        version_one.model_copy(update={"business_name": "Edit A"}),
        version_one.model_copy(update={"business_name": "Edit B"}),
    ]
    barrier = Barrier(2)

    def save_candidate(candidate):
        barrier.wait()
        try:
            return repository.save(candidate, "concurrent_edit", {}).profile_version
        except ProfileVersionConflictError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save_candidate, candidates))

    successes = [result for result in results if isinstance(result, int)]
    conflicts = [
        result
        for result in results
        if isinstance(result, ProfileVersionConflictError)
    ]
    latest = repository.load_latest("test")

    assert successes == [2]
    assert len(conflicts) == 1
    assert latest is not None
    assert latest.profile_version == 2
    assert len(repository.list_events()) == 2


def test_scenario_save_requires_current_profile_version_and_is_audited(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    original = repository.load_or_create(BusinessProfile(profile_id="scenario"))
    record = {
        "simulation_id": "first", "profile_id": original.profile_id,
        "profile_version": original.profile_version, "payload": {},
    }
    repository.save_scenario_run(record)
    assert repository.list_scenario_runs() == [record]
    assert repository.list_events()[0]["event_type"] == "scenario_run_saved"

    latest = repository.save(original, "profile_updated", {})
    events = repository.list_events()
    with pytest.raises(ProfileVersionConflictError):
        repository.save_scenario_run({**record, "simulation_id": "stale"})
    assert repository.list_scenario_runs() == [record]
    assert repository.list_events() == events
    assert repository.load_latest(original.profile_id) == latest
    with pytest.raises(ProfileVersionConflictError):
        repository.save_scenario_run({**record, "simulation_id": "missing", "profile_id": "absent"})


@pytest.mark.parametrize("changes", [
    {"profile_id": None}, {"profile_id": ""}, {"profile_version": None},
    {"profile_version": True}, {"profile_version": "1"}, {"profile_version": 0},
])
def test_scenario_save_rejects_invalid_profile_identity(tmp_path, changes):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    repository.load_or_create(BusinessProfile(profile_id="scenario"))
    record = {
        "simulation_id": "invalid", "profile_id": "scenario", "profile_version": 1,
        **changes,
    }
    events = repository.list_events()
    with pytest.raises(ValueError):
        repository.save_scenario_run(record)
    assert repository.list_scenario_runs() == []
    assert repository.list_events() == events


def test_scenario_save_rolls_back_if_audit_insert_fails(tmp_path):
    path = tmp_path / "orbix.sqlite3"
    repository = ProfileRepository(path)
    profile = repository.load_or_create(BusinessProfile(profile_id="scenario"))
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_scenario_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type = 'scenario_run_saved'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    events = repository.list_events()
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        repository.save_scenario_run({
            "simulation_id": "rollback", "profile_id": profile.profile_id,
            "profile_version": profile.profile_version,
        })
    assert repository.list_scenario_runs() == []
    assert repository.list_events() == events


def test_repository_closes_connections_after_each_operation(tmp_path, monkeypatch):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    connections = []
    original_connect = repository._connect

    def track_connection():
        connection = original_connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(repository, "_connect", track_connection)
    profile = repository.load_or_create(BusinessProfile(profile_id="test"))
    repository.load_latest("test")
    repository.save(profile, "test_event", {})
    repository.record_event("another_event", "test", 2, {})
    repository.list_events()

    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")


def test_profile_foundation_migrates_and_claims_once(tmp_path):
    from orbix.profile_store import ProfileAccessError, ProfileFoundation

    path = tmp_path / "profiles.sqlite3"
    legacy = ProfileRepository(path)
    original = legacy.load_or_create(BusinessProfile(profile_id="legacy", business_name="Legacy"))
    events = legacy.list_events()
    store = ProfileFoundation(path)
    code = store.migrate("legacy")
    assert code and store.migrate("legacy") is None
    with sqlite3.connect(path) as connection:
        assert code not in repr(connection.execute("SELECT * FROM profile_claims").fetchall())
        assert connection.execute("SELECT count(*) FROM schema_migrations WHERE version=4").fetchone()[0] == 1
    with pytest.raises(ProfileAccessError):
        store.claim("legacy", "incorrect")
    access = store.claim("legacy", code)
    assert store.load_profile(access) == original
    assert store.list_audit_events(access)[0]["event_type"] == "profile_access_claimed"
    assert store.list_audit_events(access)[1:] == events
    with pytest.raises(ProfileAccessError):
        store.claim("legacy", code)
    with pytest.raises(ProfileAccessError):
        legacy.load_latest("legacy")


def test_profile_foundation_scopes_new_profiles_and_records(tmp_path):
    import io
    from reportlab.pdfgen import canvas
    from orbix.database import ConversationAccessError
    from orbix.evidence import EvidenceService
    from orbix.profile_store import ProfileAccess, ProfileAccessError, ProfileFoundation

    path = tmp_path / "profiles.sqlite3"
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="legacy"))
    conversation = legacy.create_conversation("legacy", "owner", consent=True)
    legacy.append_conversation_message(conversation, 0, "test message", {"ok": True})
    pdf = io.BytesIO()
    document = canvas.Canvas(pdf)
    document.drawString(40, 750, "Synthetic evidence")
    document.save()
    evidence_service = EvidenceService(legacy, tmp_path / "evidence")
    evidence = evidence_service.ingest(
        "sample.pdf", pdf.getvalue(), "legacy", 1,
    ).record
    store = ProfileFoundation(path)
    code = store.migrate("legacy")
    first = store.claim("legacy", code)
    second = store.create_profile("Textile")
    assert store.load_profile(second).profile_id == second.profile_id
    assert store.get_metadata(second).display_name == "Textile"
    assert store.read_conversation(first, conversation)["messages"][0]["text"] == "test message"
    assert store.get_evidence_record(first, evidence.evidence_id)["profile_id"] == "legacy"
    with pytest.raises(ProfileAccessError):
        evidence_service.read_file(evidence)
    with pytest.raises(ProfileAccessError):
        store.load_profile(ProfileAccess(second.profile_id, first.token))
    with pytest.raises(ProfileAccessError):
        store.load_profile(ProfileAccess(first.profile_id, second.token))
    with pytest.raises(ProfileAccessError):
        store.read_conversation(second, conversation)
    with pytest.raises(ProfileAccessError):
        store.get_evidence_record(second, evidence.evidence_id)
    with pytest.raises(ConversationAccessError):
        store.read_conversation(first, conversation.__class__(
            conversation.session_id, conversation.profile_id, conversation.owner_id, "wrong",
        ))


def test_profile_foundation_migration_rolls_back_and_retries(tmp_path, monkeypatch):
    from orbix.profile_store import ProfileFoundation

    path = tmp_path / "profiles.sqlite3"
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="legacy"))
    before = legacy.list_events()
    store = ProfileFoundation(path)
    original = store._migrate_data

    def fail(connection, profile_id, claim_hash):
        original(connection, profile_id, claim_hash)
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(store, "_migrate_data", fail)
    with pytest.raises(RuntimeError, match="injected"):
        store.migrate("legacy")
    assert legacy.list_events() == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM schema_migrations WHERE version=4").fetchone()[0] == 0
        assert connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='profile_registry'"
        ).fetchone()[0] == 0
    monkeypatch.setattr(store, "_migrate_data", original)
    assert store.migrate("legacy")


def test_profile_foundation_rejects_ambiguous_legacy_ownership(tmp_path):
    from orbix.profile_store import ProfileFoundation

    path = tmp_path / "profiles.sqlite3"
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="legacy"))
    legacy.load_or_create(BusinessProfile(profile_id="other"))
    with pytest.raises(ValueError, match="ambiguous"):
        ProfileFoundation(path).migrate("legacy")
    assert legacy.load_latest("other") is not None


def test_profile_foundation_rejects_unattributed_records_without_changing_database(tmp_path):
    from orbix.profile_store import ProfileFoundation

    path = tmp_path / "profiles.sqlite3"
    legacy = ProfileRepository(path)
    legacy.load_or_create(BusinessProfile(profile_id="legacy"))
    with sqlite3.connect(path) as connection:
        connection.execute(
            """INSERT INTO draft_records VALUES (?, ?, ?, ?)""",
            ("unattributed", "test", "{}", "2000-01-01"),
        )
    with pytest.raises(ValueError, match="ownership is ambiguous"):
        ProfileFoundation(path).migrate("legacy")
    assert legacy.load_latest("legacy") is not None
    assert legacy.list_draft_records() == [{}]


def test_profile_foundation_claim_is_atomic(tmp_path):
    from orbix.profile_store import ProfileAccessError, ProfileFoundation

    path = tmp_path / "profiles.sqlite3"
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy"))
    store = ProfileFoundation(path)
    code = store.migrate("legacy")
    barrier = Barrier(2)

    def claim(_):
        barrier.wait()
        try:
            store.claim("legacy", code)
            return "claimed"
        except ProfileAccessError:
            return "denied"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(claim, range(2))) == ["claimed", "denied"]


def test_profile_foundation_rename_rejects_stale_version(tmp_path):
    from orbix.profile_store import ProfileFoundation, ProfileMetadataConflictError

    path = tmp_path / "profiles.sqlite3"
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy"))
    store = ProfileFoundation(path)
    access = store.claim("legacy", store.migrate("legacy"))
    previous = store.get_metadata(access)
    renamed = store.rename_profile(access, "New name", expected_updated_at=previous.updated_at)
    assert renamed.display_name == "New name"
    assert renamed.updated_at != previous.updated_at
    with pytest.raises(ProfileMetadataConflictError):
        store.rename_profile(access, "Stale name", expected_updated_at=previous.updated_at)
    assert store.list_audit_events(access)[0]["event_type"] == "profile_display_name_changed"


def test_profile_foundation_claim_rolls_back_if_audit_fails(tmp_path):
    from orbix.profile_store import ProfileFoundation

    path = tmp_path / "profiles.sqlite3"
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy"))
    store = ProfileFoundation(path)
    code = store.migrate("legacy")
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_claim_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type='profile_access_claimed'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        store.claim("legacy", code)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT claimed_at FROM profile_claims").fetchone()[0] is None
        assert connection.execute("SELECT count(*) FROM profile_grants").fetchone()[0] == 0
        connection.execute("DROP TRIGGER reject_claim_audit")
    assert store.claim("legacy", code).profile_id == "legacy"


def test_repository_rejects_profiles_with_invalid_fact_keys(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    initial = repository.load_or_create(BusinessProfile(profile_id="test"))
    invalid = initial.model_copy(
        update={
            "facts": {
                "key": BusinessFact(
                    field_id="different-key",
                    value="value",
                )
            }
        }
    )

    with pytest.raises(ValidationError, match="does not match"):
        repository.save(invalid, "invalid_profile", {})

    assert repository.load_latest("test") == initial


def test_schema_upgrade_preserves_existing_profile_versions(tmp_path):
    database_path = tmp_path / "orbix.sqlite3"
    repository = ProfileRepository(database_path)
    version_one = repository.load_or_create(
        BusinessProfile(profile_id="migration-test", business_name="Before")
    )
    repository.save(
        version_one.model_copy(update={"business_name": "After"}),
        "business_name_updated",
        {},
    )

    upgraded = ProfileRepository(database_path)
    loaded = upgraded.load_latest("migration-test")
    with sqlite3.connect(database_path) as connection:
        versions = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()

    assert loaded is not None
    assert loaded.profile_version == 2
    assert loaded.business_name == "After"
    assert versions == [(1,), (2,), (3,)]


@pytest.fixture
def version_two_database(tmp_path, register_test_database):
    template = register_test_database(
        tmp_path / "version-two-template.sqlite3", purpose="Construct the version-two migration template",
        expectation="writes",
    )
    repository = ProfileRepository(template)
    original = repository.load_or_create(
        BusinessProfile(profile_id="migration", business_name="Before")
    )
    repository.save(
        original.model_copy(update={"business_name": "After"}),
        "business_name_updated",
        {"field": "business_name"},
    )
    repository.add_evidence_record({
        "evidence_id": "evidence-1", "storage_key": "synthetic.pdf",
        "sha256": "a" * 64, "status": "awaiting_review", "size_bytes": 100,
        "profile_id": "migration", "profile_version": 2,
        "display_name": "Synthetic evidence.pdf", "media_type": "application/pdf",
        "file_extension": ".pdf",
        "linked_fact_ids": ["product_category"],
        "linked_requirement_ids": ["fssai-license-form-b"],
        "linked_checklist_ids": ["processing-unit-layout"],
    })
    with sqlite3.connect(template) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        historical = json.loads(connection.execute(
            "SELECT record_json FROM evidence_documents WHERE evidence_id='evidence-1'"
        ).fetchone()[0])
        historical["linked_requirement_ids"] = ["synthetic-requirement"]
        historical["linked_checklist_ids"] = ["synthetic-checklist"]
        connection.execute(
            "UPDATE evidence_documents SET record_json=? WHERE evidence_id='evidence-1'",
            (json.dumps(historical),),
        )
        connection.execute(
            """CREATE TABLE evidence_links (
                link_id INTEGER PRIMARY KEY,
                evidence_id TEXT NOT NULL REFERENCES evidence_documents(evidence_id),
                profile_id TEXT NOT NULL, profile_version INTEGER NOT NULL,
                FOREIGN KEY (profile_id, profile_version)
                    REFERENCES business_profiles(profile_id, profile_version)
            )"""
        )
        connection.execute(
            "INSERT INTO evidence_links VALUES (1, 'evidence-1', 'migration', 2)"
        )
        connection.execute("CREATE INDEX evidence_links_evidence ON evidence_links(evidence_id)")
        connection.execute("DROP TABLE conversation_messages")
        connection.execute("DROP TABLE conversation_sessions")
        connection.execute("DELETE FROM schema_migrations WHERE version=3")
        # Ensure migration index creation is exercised while preserving other v2 indexes.
        connection.execute("DROP INDEX idx_audit_profile")
        connection.execute("DROP INDEX idx_metrics_operation")
    copy = register_test_database(
        tmp_path / "orbix.sqlite3", purpose="Create the version-two migration test copy",
        expectation="writes",
    )
    with sqlite3.connect(template) as source, sqlite3.connect(copy) as target:
        source.backup(target)
    return copy


def _database_snapshot(path):
    with sqlite3.connect(path) as connection:
        schema = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        tables = [
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        rows = {
            name: connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
            for name in tables
        }
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        metadata = tuple(
            connection.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("schema_version", "user_version", "application_id")
        )
    return schema, rows, foreign_keys, integrity, metadata


@pytest.mark.parametrize(
    ("failure_point", "operation", "object_name"),
    [
        ("before_first_table", sqlite3.SQLITE_CREATE_TABLE, "conversation_sessions"),
        ("after_first_table", sqlite3.SQLITE_CREATE_TABLE, "conversation_messages"),
        ("after_second_table", sqlite3.SQLITE_CREATE_INDEX, "idx_audit_profile"),
        ("after_first_index", sqlite3.SQLITE_CREATE_INDEX, "idx_metrics_operation"),
        ("before_version_insert", sqlite3.SQLITE_INSERT, "schema_migrations"),
        ("during_version_insert", None, None),
    ],
)
def test_migration_failures_rollback_schema_and_data_then_retry(
    version_two_database, monkeypatch, failure_point, operation, object_name,
):
    path = version_two_database
    before = _database_snapshot(path)
    connections = []
    original_connect = ProfileRepository._connect
    injected = []

    def failing_connect(repository):
        connection = original_connect(repository)
        connections.append(connection)
        if failure_point == "during_version_insert":
            connection.execute(
                """CREATE TEMP TRIGGER fail_version_three BEFORE INSERT ON schema_migrations
                   WHEN NEW.version=3
                   BEGIN SELECT RAISE(ABORT, 'injected migration failure'); END"""
            )
        else:
            def authorize(action, name, _arg, _database, _trigger):
                if action == operation and name == object_name:
                    injected.append(name)
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            connection.set_authorizer(authorize)
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(ProfileRepository, "_connect", failing_connect)
        with pytest.raises(sqlite3.DatabaseError):
            ProfileRepository(path)
    if failure_point != "during_version_insert":
        assert injected == [object_name]
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")
    assert _database_snapshot(path) == before
    schema, rows, foreign_keys, integrity, _metadata = before
    assert rows["schema_migrations"] and [row[0] for row in rows["schema_migrations"]] == [1, 2]
    assert not any(row[1] in {"conversation_sessions", "conversation_messages"} for row in schema)
    assert foreign_keys == [] and integrity == "ok"

    ProfileRepository(path)
    after = _database_snapshot(path)
    assert [row[0] for row in after[1]["schema_migrations"]] == [1, 2, 3]
    for table in before[1]:
        if table != "schema_migrations":
            assert after[1][table] == before[1][table]
    assert set(before[0]).issubset(after[0])
    assert after[2:4] == ([], "ok")
    assert after[4][1:] == before[4][1:]
    ProfileRepository(path)
    assert _database_snapshot(path) == after


def test_concurrent_migrations_serialize_and_apply_once(version_two_database, monkeypatch):
    path = version_two_database
    before = _database_snapshot(path)
    first_locked, second_attempted, release_first = Event(), Event(), Event()
    guard = Lock()
    attempts = []
    inserted = []

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                with guard:
                    attempts.append(self)
                    position = len(attempts)
                if position == 2:
                    second_attempted.set()
                result = super().execute(sql, parameters)
                if position == 1:
                    first_locked.set()
                    if not release_first.wait(10):
                        raise TimeoutError("test did not release migration lock")
                return result
            result = super().execute(sql, parameters)
            if sql.lstrip().startswith("INSERT INTO schema_migrations"):
                with guard:
                    inserted.append(result.rowcount)
            return result

    def observed_connect(repository):
        connection = sqlite3.connect(repository.path, factory=ObservedConnection)
        connection.row_factory = sqlite3.Row
        return connection

    monkeypatch.setattr(ProfileRepository, "_connect", observed_connect)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ProfileRepository, path)
        try:
            assert first_locked.wait(10)
            second = pool.submit(ProfileRepository, path)
            assert second_attempted.wait(10)
            assert not second.done()
        finally:
            release_first.set()
        first.result(timeout=10)
        second.result(timeout=10)

    after = _database_snapshot(path)
    assert len(attempts) == 2 and attempts[0] is not attempts[1]
    assert sorted(inserted) == [0, 1]
    assert [row[0] for row in after[1]["schema_migrations"]] == [1, 2, 3]
    assert len([row for row in after[0] if row[1] == "conversation_sessions"]) == 1
    assert len([row for row in after[0] if row[1] == "conversation_messages"]) == 1
    assert set(before[0]).issubset(after[0])
    for table in before[1]:
        if table != "schema_migrations":
            assert after[1][table] == before[1][table]
    assert after[2:4] == ([], "ok")
    assert after[4][1:] == before[4][1:]


def test_migration_preserves_connection_foreign_key_enforcement(
    version_two_database, monkeypatch,
):
    states = []

    class ForeignKeyConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if not sql.startswith("PRAGMA foreign_keys"):
                states.append(super().execute("PRAGMA foreign_keys").fetchone()[0])
            return super().execute(sql, parameters)

    def connect_with_foreign_keys(repository):
        connection = sqlite3.connect(repository.path, factory=ForeignKeyConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    monkeypatch.setattr(ProfileRepository, "_connect", connect_with_foreign_keys)
    ProfileRepository(version_two_database)
    assert states and all(state == 1 for state in states)
    assert _database_snapshot(version_two_database)[2] == []


def test_application_startup_fails_on_migration_error_then_retries(
    version_two_database,
):
    path = version_two_database
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_version_three BEFORE INSERT ON schema_migrations
               WHEN NEW.version=3
               BEGIN SELECT RAISE(ABORT, 'injected startup migration failure'); END"""
        )
    before = _database_snapshot(path)
    environment = os.environ.copy()
    environment.update({
        "ORBIX_DATA_DIR": str(path.parent),
        "ORBIX_HOST": "127.0.0.1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    })
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    environment["ORBIX_PORT"] = str(port)
    main = str(Path(__file__).resolve().parent.parent / "main.py")

    failed = subprocess.run(
        [sys.executable, main], env=environment, capture_output=True, text=True, timeout=30,
    )
    assert failed.returncode != 0
    assert "injected startup migration failure" in failed.stderr
    assert "NiceGUI ready" not in failed.stdout + failed.stderr
    assert _database_snapshot(path) == before

    with sqlite3.connect(path) as connection:
        connection.execute("DROP TRIGGER reject_version_three")
    migration_rows = None
    for startup in range(2):
        if startup:
            with sqlite3.connect(path) as connection:
                connection.execute(
                    """CREATE TRIGGER reject_repeat BEFORE INSERT ON schema_migrations
                       WHEN NEW.version=3
                       BEGIN SELECT RAISE(ABORT, 'version three reapplied'); END"""
                )
        process = subprocess.Popen(
            [sys.executable, main], env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                    pytest.fail(f"Application exited during startup: {stdout}\n{stderr}")
                try:
                    with urlopen(f"http://127.0.0.1:{port}/", timeout=1) as response:
                        assert response.status == 200
                        assert b"ORBIX" in response.read()
                    break
                except (URLError, TimeoutError):
                    if time.monotonic() >= deadline:
                        pytest.fail("Application did not become reachable after migration retry")
                    time.sleep(0.1)
            with sqlite3.connect(path) as connection:
                current_rows = connection.execute(
                    "SELECT version, applied_at FROM schema_migrations ORDER BY version"
                ).fetchall()
            assert [row[0] for row in current_rows] == [1, 2, 3]
            if migration_rows is not None:
                assert current_rows == migration_rows
            migration_rows = current_rows
        finally:
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=10)


@pytest.mark.parametrize("lineage", [False, True])
def test_migrated_application_gates_every_legacy_route(tmp_path, lineage, register_test_database):
    from orbix.profile_admin import upgrade_grant_lineage, upgrade_profile_access
    from orbix.profile_store import ProfileFoundation

    path = register_test_database(
        tmp_path / "orbix.sqlite3",
        purpose="Create and migrate the legacy profile served by the application subprocess",
        expectation="writes",
    )
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="private", business_name="Private Bakery"))
    ProfileFoundation(path).migrate("private")
    if lineage:
        upgrade_profile_access(path)
        upgrade_grant_lineage(path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    environment = os.environ.copy()
    environment.update({
        "ORBIX_DATA_DIR": str(tmp_path), "ORBIX_HOST": "127.0.0.1",
        "ORBIX_PORT": str(port), "PYTHONUNBUFFERED": "1",
    })
    main = str(Path(__file__).resolve().parent.parent / "main.py")
    process = subprocess.Popen(
        [sys.executable, main], env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 30
        while True:
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                pytest.fail(f"Migrated application exited during startup: {stdout}\n{stderr}")
            try:
                with urlopen(base + "/", timeout=1) as response:
                    response.read()
                break
            except (URLError, TimeoutError):
                if time.monotonic() >= deadline:
                    pytest.fail("Migrated application did not become reachable")
                time.sleep(0.1)
        for route in (
            "/", "/identity", "/intelligence", "/nexus", "/evidence", "/voice",
            "/simulate", "/review", "/resolve", "/dossier", "/audit", "/settings",
        ):
            with urlopen(base + route, timeout=10) as response:
                html = response.read().decode("utf-8")
            assert "Profile access" in html
            assert "Private Bakery" not in html
            assert "Source verification review" not in html
            assert "Code redemption requires HTTPS" in html
            assert "One-time setup or recovery code" not in html
    finally:
        process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=10)


def test_source_review_requires_inspected_source_details_and_is_audited(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    source = SourceReference(
        source_id="source-1",
        title="Official source",
        official_url="https://example.gov/source.pdf",
    )
    repository.sync_source_catalog([source])

    with pytest.raises(ValueError, match="section, verification date"):
        repository.record_source_review(
            "source-1",
            {"verification_status": "verified"},
        )
    assert repository.list_source_review_history() == []
    assert repository.list_events() == []

    repository.record_source_review(
        "source-1",
        {
            "verification_status": "verified",
            "verification_date": "2026-12-21",
            "relevant_section": "Page 1, section 2",
            "verification_notes": "Retrieved and inspected.",
            "reviewer": "test reviewer",
        },
    )

    assert repository.list_source_overrides()["source-1"]["verification_status"] == "verified"
    assert repository.list_source_review_history()[0]["source_id"] == "source-1"
    assert repository.list_events()[0]["event_type"] == "source_review_recorded"


def test_synthetic_source_cannot_be_marked_verified_regulatory_authority(tmp_path):
    from orbix.domain import SourceKind

    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    source = SourceReference(
        source_id="demo-source",
        title="Synthetic fixture",
        document_reference="data/demo/sources.json",
        source_kind=SourceKind.SYNTHETIC,
    )
    repository.sync_source_catalog([source])

    with pytest.raises(ValueError, match="Secondary or synthetic"):
        repository.record_source_review(
            "demo-source",
            {
                "verification_status": "verified",
                "verification_date": "2026-12-21",
                "relevant_section": "Fixture record",
                "verification_notes": "Not a regulatory source.",
                "reviewer": "test reviewer",
            },
        )
