import io
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event, current_thread
from uuid import uuid4

import pytest
from reportlab.pdfgen import canvas

from orbix.database import ProfileRepository
from orbix.domain import BusinessProfile
from orbix.evidence import EvidenceService
from orbix.profile_admin import (
    recover_profile_access, upgrade_evidence_storage, upgrade_grant_lineage, upgrade_profile_access,
    upgrade_profile_creation,
)
from orbix.profile_store import ProfileAccessError, ProfileFoundation, TabProfileAccess, TabProfileFoundation, _digest
from orbix.scoped_dossier import ScopedDossierService


@pytest.fixture
def lineage(tmp_path, register_test_database):
    path = register_test_database(
        tmp_path / "lineage.sqlite3", purpose="Initialize the grant-lineage fixture",
        expectation="writes",
    )
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy"))
    ProfileFoundation(path).migrate("legacy")
    upgrade_profile_access(path)
    upgrade_evidence_storage(path)
    upgrade_profile_creation(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    root = store.claim("legacy", recover_profile_access(path, "legacy"))
    return path, store, root


def test_revoking_parent_invalidates_direct_and_indirect_grants(lineage):
    _, store, root = lineage
    child = store.create_profile("Child", access=root, request_id=str(uuid4()))
    grandchild = store.issue_additional_tab(child)
    assert store.load_profile(grandchild).profile_id == child.profile_id
    store.revoke(root)
    for grant in (child, grandchild):
        with pytest.raises(ProfileAccessError):
            store.load_profile(grant)


def test_revoking_child_leaves_parent_and_sibling_and_is_idempotent(lineage):
    path, store, root = lineage
    child = store.issue_additional_tab(root)
    sibling = store.issue_additional_tab(root)
    grandchild = store.issue_additional_tab(child)
    store.revoke(child)
    store.revoke(child)
    assert store.load_profile(root).profile_id == root.profile_id
    assert store.load_profile(sibling).profile_id == root.profile_id
    with pytest.raises(ProfileAccessError):
        store.load_profile(grandchild)
    with pytest.raises(ProfileAccessError):
        store.revoke(TabProfileAccess(child.profile_id, "wrong", child.session_id))
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT count(*) FROM audit_events WHERE event_type='profile_access_revoked'"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT count(*) FROM profile_tab_grants WHERE revoked_at IS NOT NULL"
        ).fetchone()[0] == 1


def test_concurrent_repeated_revocation_records_one_event(lineage):
    path, store, root = lineage
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: store.revoke(root), range(2)))
    assert results == [None, None]
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT count(*) FROM audit_events WHERE event_type='profile_access_revoked'"
        ).fetchone()[0] == 1


def test_ancestor_expiry_and_offline_recovery_do_not_restore_descendants(lineage):
    path, store, root = lineage
    child = store.create_profile("Child", access=root, request_id=str(uuid4()))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE profile_tab_grants SET expires_at=? WHERE profile_id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), root.profile_id),
        )
    with pytest.raises(ProfileAccessError):
        store.load_profile(child)
    renewed = store.claim(root.profile_id, recover_profile_access(path, root.profile_id))
    assert store.load_profile(renewed).profile_id == root.profile_id
    with pytest.raises(ProfileAccessError):
        store.load_profile(child)
    restored_child = store.claim(child.profile_id, recover_profile_access(path, child.profile_id))
    assert store.load_profile(restored_child).profile_id == child.profile_id


def test_offline_recovery_revokes_unexpired_cross_profile_descendants(lineage):
    path, store, root = lineage
    child = store.create_profile("Child", access=root, request_id=str(uuid4()))
    assert store.load_profile(child).profile_id == child.profile_id
    renewed = store.claim(root.profile_id, recover_profile_access(path, root.profile_id))
    assert store.load_profile(renewed).profile_id == root.profile_id
    with pytest.raises(ProfileAccessError):
        store.load_profile(child)


def test_revoked_ancestor_blocks_all_scoped_workflows_and_restart(lineage, tmp_path):
    path, store, root = lineage
    request_id = str(uuid4())
    child = store.create_profile("Child", access=root, request_id=request_id)
    repository = ProfileRepository(path, profile_access=child)
    conversation = repository.create_conversation(child.profile_id, "owner", consent=True)
    evidence = EvidenceService(repository, tmp_path / "evidence")
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    pdf.drawString(40, 750, "Test evidence")
    pdf.save()
    document = evidence.ingest("test.pdf", output.getvalue(), child.profile_id, 1).record
    dossier = ScopedDossierService(path, child)
    store.revoke(root)
    operations = (
        lambda: store.load_profile(child),
        lambda: store.create_profile("Other", access=child, request_id=str(uuid4())),
        lambda: store.create_profile("Child", access=root, request_id=request_id),
        lambda: store.issue_additional_tab(child),
        lambda: repository.read_conversation(conversation),
        evidence.list_records,
        lambda: evidence.get_record(document.evidence_id),
        lambda: evidence.read_file(document),
        dossier.build,
        dossier.export_json,
        lambda: TabProfileFoundation(path).get_metadata(child),
    )
    for operation in operations:
        with pytest.raises(ProfileAccessError):
            operation()


def test_revoke_audit_failure_rolls_back_and_keeps_descendant_authorized(lineage):
    path, store, root = lineage
    child = store.issue_additional_tab(root)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_revocation BEFORE INSERT ON audit_events
               WHEN NEW.event_type='profile_access_revoked'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        store.revoke(root)
    assert store.load_profile(child).profile_id == root.profile_id


@pytest.mark.parametrize("damage", ["orphan", "cycle", "partial"])
def test_invalid_lineage_fails_closed(lineage, damage):
    path, store, root = lineage
    child = store.issue_additional_tab(root)
    with sqlite3.connect(path) as connection:
        if damage == "orphan":
            parent = (root.profile_id, _digest("missing"))
        elif damage == "cycle":
            parent = (child.profile_id, _digest(child.session_id))
        else:
            parent = (root.profile_id, None)
        connection.execute(
            """UPDATE profile_tab_grants SET parent_profile_id=?, parent_session_hash=?
               WHERE profile_id=? AND session_hash=?""",
            (*parent, child.profile_id, _digest(child.session_id)),
        )
    with pytest.raises(ProfileAccessError):
        store.load_profile(child)


def test_concurrent_authorization_uses_consistent_snapshot(lineage, monkeypatch):
    path, store, root = lineage
    child = store.issue_additional_tab(root)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    started, resume = Event(), Event()
    original = TabProfileFoundation._credential_row

    def pause_after_snapshot(connection, access):
        row = original(connection, access)
        if current_thread().name.startswith("lineage-read"):
            started.set()
            assert resume.wait(10)
        return row

    monkeypatch.setattr(TabProfileFoundation, "_credential_row", staticmethod(pause_after_snapshot))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="lineage-read") as executor:
        before = executor.submit(store.load_profile, child)
        try:
            assert started.wait(10)
            store.revoke(root)
        finally:
            resume.set()
        assert before.result().profile_id == child.profile_id
    with pytest.raises(ProfileAccessError):
        store.load_profile(child)


def test_concurrent_write_and_revocation_serialize(lineage, monkeypatch):
    _, store, root = lineage
    child = store.issue_additional_tab(root)
    writing, resume, revoke_started, revoked = Event(), Event(), Event(), Event()
    original = TabProfileFoundation._authorize

    def pause_writer(connection, access):
        original(connection, access)
        if current_thread().name.startswith("lineage-write"):
            writing.set()
            assert resume.wait(10)

    def revoke():
        revoke_started.set()
        store.revoke(root)
        revoked.set()

    monkeypatch.setattr(TabProfileFoundation, "_authorize", staticmethod(pause_writer))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="lineage-write") as writers:
        write = writers.submit(store.add_manual_fact, child, "business_activity: retail", expected_version=1)
        try:
            assert writing.wait(10)
            with ThreadPoolExecutor(max_workers=1) as revokers:
                revoke_result = revokers.submit(revoke)
                try:
                    assert revoke_started.wait(10)
                    assert not revoked.wait(0.1)
                finally:
                    resume.set()
                assert write.result().profile_version == 2
                revoke_result.result()
        finally:
            resume.set()
    assert revoked.is_set()
    with pytest.raises(ProfileAccessError):
        store.add_manual_fact(child, "business_activity: manufacturing", expected_version=2)


@pytest.mark.database_writes(purpose="Create a pre-lineage database and apply the grant-lineage migration")
def test_migration_invalidates_existing_grants_preserves_data_and_retries(tmp_path):
    path = tmp_path / "pre-lineage.sqlite3"
    repository = ProfileRepository(path)
    original = repository.load_or_create(BusinessProfile(profile_id="legacy", business_name="Original"))
    conversation = repository.create_conversation("legacy", "owner", consent=True)
    ProfileFoundation(path).migrate("legacy")
    with pytest.raises(ValueError, match="version 5"):
        upgrade_grant_lineage(path)
    upgrade_profile_access(path)
    upgrade_evidence_storage(path)
    upgrade_profile_creation(path)
    code = recover_profile_access(path, "legacy")
    old = TabProfileAccess("legacy", "test-token", "test-session")
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO profile_tab_grants VALUES (?, ?, ?, ?, ?, NULL)",
            (old.profile_id, _digest(old.session_id), _digest(old.token),
             "2026-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"),
        )
        old_grant = connection.execute("SELECT * FROM profile_tab_grants").fetchone()
        before = {
            table: connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("business_profiles", "conversation_sessions", "conversation_messages",
                          "evidence_documents", "profile_creation_requests", "audit_events")
        }
        connection.execute(
            """CREATE TRIGGER reject_v8 BEFORE INSERT ON schema_migrations
               WHEN NEW.version=8 BEGIN SELECT RAISE(ABORT, 'migration failure'); END"""
        )
    with pytest.raises(ProfileAccessError, match="lineage upgrade"):
        TabProfileFoundation(path).load_profile(old)
    with pytest.raises(ProfileAccessError, match="lineage upgrade"):
        TabProfileFoundation(path).claim("legacy", code)
    with pytest.raises(sqlite3.IntegrityError, match="migration failure"):
        upgrade_grant_lineage(path)
    with sqlite3.connect(path) as connection:
        assert "parent_profile_id" not in {
            row[1] for row in connection.execute("PRAGMA table_info(profile_tab_grants)")
        }
        assert connection.execute("SELECT revoked_at FROM profile_tab_grants").fetchone()[0] is None
        assert connection.execute("SELECT count(*) FROM schema_migrations WHERE version=8").fetchone()[0] == 0
        connection.execute("DROP TRIGGER reject_v8")
    assert upgrade_grant_lineage(path)
    assert not upgrade_grant_lineage(path)
    with sqlite3.connect(path) as connection:
        migrated_grant = connection.execute("SELECT * FROM profile_tab_grants").fetchone()
        assert migrated_grant[:5] == old_grant[:5]
        assert migrated_grant[5] is not None
        for table, rows in before.items():
            saved = connection.execute(f"SELECT * FROM {table}").fetchall()
            assert saved[:len(rows)] == rows
        event = connection.execute(
            "SELECT details_json FROM audit_events WHERE event_type='profile_lineage_grants_invalidated'"
        ).fetchone()[0]
        assert json.loads(event)["grant_count"] == 1
        assert "test-token" not in event and "test-session" not in event
    store = TabProfileFoundation(path)
    with pytest.raises(ProfileAccessError):
        store.load_profile(old)
    fresh = store.claim("legacy", code)
    assert store.load_profile(fresh) == original
    assert store.read_conversation(fresh, conversation)["session_id"] == conversation.session_id


def test_lineage_upgrade_cli_requires_offline_confirmation(tmp_path, register_test_database):
    path = register_test_database(
        tmp_path / "cli.sqlite3",
        purpose="Initialize and migrate a profile using the lineage CLI",
        expectation="writes",
    )
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy"))
    ProfileFoundation(path).migrate("legacy")
    upgrade_profile_access(path)
    command = [sys.executable, "-m", "orbix.profile_admin", "--database", str(path), "upgrade-lineage"]
    cancelled = subprocess.run(command, input="cancel\n", text=True, capture_output=True, check=False)
    assert cancelled.returncode != 0
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=8").fetchone()[0] == 0
    result = subprocess.run(command, input="OFFLINE\n", text=True, capture_output=True, check=True)
    assert "Grant lineage upgraded." in result.stdout
