import sqlite3
import subprocess
import sys

import pytest

from orbix.database import ProfileRepository
from orbix.domain import BusinessProfile, SourceReference, SourceVerificationStatus
from orbix.profile_admin import record_source_review_offline, upgrade_grant_lineage, upgrade_profile_access
from orbix.profile_store import ProfileFoundation


@pytest.fixture
def migrated(tmp_path, register_test_database):
    path = register_test_database(
        tmp_path / "source-admin.sqlite3", purpose="Initialize the offline source-administration fixture",
        expectation="writes",
    )
    repository = ProfileRepository(path)
    repository.load_or_create(BusinessProfile(profile_id="legacy"))
    repository.sync_source_catalog([
        SourceReference(
            source_id="source", title="Test source", document_reference="test-only",
            verification_status=SourceVerificationStatus.PENDING,
        )
    ])
    ProfileFoundation(path).migrate("legacy")
    upgrade_profile_access(path)
    upgrade_grant_lineage(path)
    return path


def test_offline_source_review_persists_history_and_audit(migrated):
    review = {"verification_status": "outdated", "verification_notes": "Inspected"}
    record_source_review_offline(migrated, "source", review)
    with sqlite3.connect(migrated) as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_reviews").fetchone()[0] == 1
        assert connection.execute("SELECT status FROM source_review_history").fetchone()[0] == "outdated"
        assert connection.execute(
            "SELECT count(*) FROM audit_events WHERE event_type='source_review_recorded'"
        ).fetchone()[0] == 1


def test_offline_source_review_failure_rolls_back(migrated):
    with sqlite3.connect(migrated) as connection:
        connection.execute(
            """CREATE TRIGGER reject_source_audit BEFORE INSERT ON audit_events
               WHEN NEW.event_type='source_review_recorded'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        record_source_review_offline(migrated, "source", {"verification_status": "outdated"})
    with sqlite3.connect(migrated) as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_reviews").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM source_review_history").fetchone()[0] == 0


def test_offline_source_review_requires_complete_verified_review(migrated):
    with pytest.raises(ValueError, match="require"):
        record_source_review_offline(migrated, "source", {"verification_status": "verified"}, inspected=True)
    with sqlite3.connect(migrated) as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_reviews").fetchone()[0] == 0


def test_offline_verification_requires_explicit_inspection(migrated):
    review = {
        "verification_status": "verified", "verification_date": "2026-01-01",
        "reviewer": "Reviewer", "relevant_section": "Section", "verification_notes": "Notes",
    }
    with pytest.raises(ValueError, match="inspected"):
        record_source_review_offline(migrated, "source", review)
    record_source_review_offline(migrated, "source", review, inspected=True)


def test_source_review_cli_requires_offline_confirmation(migrated):
    command = [sys.executable, "-m", "orbix.profile_admin", "--database", str(migrated), "review-source"]
    cancelled = subprocess.run(command, input="cancel\n", text=True, capture_output=True, check=False)
    assert cancelled.returncode != 0
    with sqlite3.connect(migrated) as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_reviews").fetchone()[0] == 0
    submitted = subprocess.run(
        command, input="OFFLINE\nsource\noutdated\nReviewer\nSection\nNotes\n\n",
        text=True, capture_output=True, check=True,
    )
    assert "Source review recorded." in submitted.stdout
