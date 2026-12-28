import io
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pymupdf
import pytest
from reportlab.pdfgen import canvas

from orbix.database import ProfileRepository
from orbix.domain import BusinessProfile, EvidenceStatus, RegulatoryRule, RuleCondition, SourceReference
from orbix.evidence import EvidenceService
from orbix.profile_admin import (
    recover_profile_access, upgrade_evidence_storage, upgrade_grant_lineage, upgrade_profile_access,
    upgrade_profile_creation,
)
from orbix.profile_store import ProfileAccessError, ProfileFoundation, TabProfileAccess, TabProfileFoundation
from orbix.scoped_dossier import ScopedDossierService


@pytest.fixture
def scoped(tmp_path, register_test_database):
    path = register_test_database(
        tmp_path / "scoped.sqlite3", purpose="Initialize the scoped dossier fixture",
        expectation="writes",
    )
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy", business_name="Original"))
    ProfileFoundation(path).migrate("legacy")
    upgrade_profile_access(path)
    upgrade_evidence_storage(path)
    upgrade_profile_creation(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim("legacy", recover_profile_access(path, "legacy"))
    return path, store, access


def create(store, access, name, request_id=None):
    return store.create_profile(name, access=access, request_id=request_id or str(uuid4()))


def pdf_bytes(text):
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    pdf.drawString(50, 750, text)
    pdf.save()
    return output.getvalue()


def test_creation_is_authorized_idempotent_and_preserves_original(scoped):
    path, store, access = scoped
    before = store.load_profile(access)
    request_id = str(uuid4())
    child = create(store, access, "Bakery", request_id)
    assert create(store, access, "Bakery", request_id) == child
    assert create(store, access, "Bakery").profile_id != child.profile_id
    assert store.load_profile(child).business_name == "Bakery"
    assert store.load_profile(access) == before
    with pytest.raises(ValueError, match="different"):
        create(store, access, "Different", request_id)
    with pytest.raises(ProfileAccessError):
        create(store, TabProfileAccess(access.profile_id, "wrong", access.session_id), "Unauthorized")
    with pytest.raises(ProfileAccessError):
        store.create_profile("Missing", request_id=str(uuid4()))
    with sqlite3.connect(path) as connection:
        grants = repr(connection.execute("SELECT * FROM profile_tab_grants").fetchall())
        assert child.token not in grants and child.session_id not in grants
        expiry = connection.execute(
            "SELECT expires_at FROM profile_tab_grants WHERE profile_id=?", (child.profile_id,)
        ).fetchone()[0]
        parent_expiry = connection.execute(
            "SELECT expires_at FROM profile_tab_grants WHERE profile_id=?", (access.profile_id,)
        ).fetchone()[0]
        assert expiry == parent_expiry


def test_concurrent_duplicate_creations_return_one_profile(scoped):
    path, store, access = scoped
    request_id = str(uuid4())
    barrier = Barrier(2)

    def run(_):
        barrier.wait()
        return create(store, access, "Concurrent", request_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(run, range(2))
    assert first == second
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM profile_creation_requests").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM profile_registry").fetchone()[0] == 2


def test_creation_rejects_revoked_and_expired_grants(scoped):
    path, store, access = scoped
    store.revoke(access)
    with pytest.raises(ProfileAccessError):
        create(store, access, "Revoked")
    renewed = store.claim(access.profile_id, recover_profile_access(path, access.profile_id))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE profile_tab_grants SET expires_at=? WHERE profile_id=? AND revoked_at IS NULL",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), renewed.profile_id),
        )
    with pytest.raises(ProfileAccessError):
        create(store, renewed, "Expired")


def test_creation_audit_failure_rolls_back_everything(scoped):
    path, store, access = scoped
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_initialization BEFORE INSERT ON audit_events
               WHEN NEW.event_type='profile_initialized'
               BEGIN SELECT RAISE(ABORT, 'audit failure'); END"""
        )
    request_id = str(uuid4())
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        create(store, access, "Failed", request_id)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM profile_registry").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM business_profiles").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM profile_tab_grants").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM profile_creation_requests").fetchone()[0] == 0
        connection.execute("DROP TRIGGER reject_initialization")
    assert store.load_profile(create(store, access, "Failed", request_id)).business_name == "Failed"


@pytest.mark.database_writes(purpose="Create a database and apply the profile-creation migration")
def test_creation_migration_requires_v6_and_is_idempotent(tmp_path):
    path = tmp_path / "migration.sqlite3"
    ProfileRepository(path).load_or_create(BusinessProfile(profile_id="legacy"))
    ProfileFoundation(path).migrate("legacy")
    upgrade_profile_access(path)
    with pytest.raises(ValueError, match="version 6"):
        upgrade_profile_creation(path)
    upgrade_evidence_storage(path)
    upgrade_grant_lineage(path)
    store = TabProfileFoundation(path)
    access = store.claim("legacy", recover_profile_access(path, "legacy"))
    with sqlite3.connect(path) as connection:
        before = {
            table: connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("business_profiles", "profile_registry", "profile_tab_grants", "audit_events")
        }
    assert upgrade_profile_creation(path)
    assert not upgrade_profile_creation(path)
    with sqlite3.connect(path) as connection:
        for table, records in before.items():
            assert connection.execute(f"SELECT * FROM {table}").fetchall() == records
    assert store.load_profile(access).profile_id == "legacy"


def test_creation_migration_failure_rolls_back_and_retries(scoped, tmp_path, register_test_database):
    source, _, _ = scoped
    path = register_test_database(
        tmp_path / "before-v7.sqlite3",
        purpose="Copy a scoped profile database and exercise creation-migration rollback",
        expectation="writes",
    )
    with sqlite3.connect(source) as source_db, sqlite3.connect(path) as target_db:
        source_db.backup(target_db)
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE profile_creation_requests")
        connection.execute("DELETE FROM schema_migrations WHERE version=7")
        connection.execute(
            """CREATE TRIGGER reject_v7 BEFORE INSERT ON schema_migrations
               WHEN NEW.version=7 BEGIN SELECT RAISE(ABORT, 'migration failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="migration failure"):
        upgrade_profile_creation(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='profile_creation_requests'"
        ).fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM schema_migrations WHERE version=7").fetchone()[0] == 0
        connection.execute("DROP TRIGGER reject_v7")
    assert upgrade_profile_creation(path)


def test_dossiers_and_exports_are_isolated(scoped, tmp_path):
    path, store, food = scoped
    textile = create(store, food, "Textile")
    store.add_manual_fact(food, "product_description: food-only-marker", expected_version=1)
    store.review_manual_fact(food, "product_description", confirm=True, reviewer="Food reviewer", expected_version=2)
    store.add_manual_fact(textile, "product_description: textile-only-marker", expected_version=1)
    store.review_manual_fact(textile, "product_description", confirm=True, reviewer="Textile reviewer", expected_version=2)
    textile_evidence = EvidenceService(
        ProfileRepository(path, profile_access=textile), tmp_path / "evidence",
    ).ingest("textile-secret.pdf", pdf_bytes("textile-content-secret"), textile.profile_id, 3).record
    food_evidence = EvidenceService(
        ProfileRepository(path, profile_access=food), tmp_path / "evidence",
    ).ingest("food-only.pdf", pdf_bytes("food-only"), food.profile_id, 3).record
    with sqlite3.connect(path) as connection:
        connection.executemany(
            """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
               VALUES (?, ?, 3, '{}', ?)""",
            [("food-audit-marker", food.profile_id, "2026-01-01"),
             ("textile-audit-marker", textile.profile_id, "2026-01-01")],
        )
    food_service = ScopedDossierService(path, food)
    textile_service = ScopedDossierService(path, textile)
    for service, own, other, own_doc, other_doc in (
        (food_service, "food-only-marker", "textile-only-marker", food_evidence, textile_evidence),
        (textile_service, "textile-only-marker", "food-only-marker", textile_evidence, food_evidence),
    ):
        dossier = service.build()
        assert dossier.confirmed_facts["product_description"] == own
        assert [item["evidence_id"] for item in dossier.evidence_inventory] == [own_doc.evidence_id]
        assert dossier.audit_history and all(item["profile_id"] == dossier.profile_id for item in dossier.audit_history)
        json_output = service.export_json()
        assert own.encode() in json_output and other.encode() not in json_output
        assert own_doc.display_name.encode() in json_output and other_doc.display_name.encode() not in json_output
        assert other_doc.evidence_id.encode() not in json_output
        other_audit = "textile-audit-marker" if service is food_service else "food-audit-marker"
        assert other_audit.encode() not in json_output
        with pymupdf.open(stream=service.export_pdf(), filetype="pdf") as pdf:
            text = "\n".join(page.get_text() for page in pdf)
            assert own in text and other not in text
            assert own_doc.display_name in text and other_doc.display_name not in text
            assert all(other not in str(value) for value in pdf.metadata.values())


def test_linked_evidence_status_does_not_cross_scoped_dossiers(scoped, tmp_path, monkeypatch):
    path, store, food = scoped
    textile = create(store, food, "Textile")
    for access in (food, textile):
        store.add_manual_fact(access, "business_activity: manufacturing", expected_version=1)
        store.review_manual_fact(access, "business_activity", confirm=True, reviewer="Reviewer", expected_version=2)
    rule = RegulatoryRule(
        rule_id="fixture-rule", requirement_id="fixture-requirement", description="Fixture requirement",
        conditions=[RuleCondition(field_id="business_activity", operator="eq", value="manufacturing")],
        source_ids=["fixture-source"], verification_status="verified",
        evidence_requirements=[{
            "evidence_id": "fssai-license-form-b", "description": "Fixture form", "applicability": "required",
        }],
    )
    source = SourceReference(
        source_id="fixture-source", title="Fixture source", document_reference="fixture", verification_status="verified",
    )
    monkeypatch.setattr("orbix.scoped_dossier.load_catalog", lambda: ([rule], [source]))
    service = EvidenceService(ProfileRepository(path, profile_access=food), tmp_path / "evidence")
    record = service.ingest("food.pdf", pdf_bytes("food"), food.profile_id, 3).record
    linked = service.link_requirement(record.evidence_id, "fssai-license-form-b")

    def status(access):
        return ScopedDossierService(path, access).build().document_checklist[0].evidence_status

    assert status(food) == "pending_review"
    assert status(textile) == "missing"
    rejected = service.update_review(
        record.evidence_id, EvidenceStatus.REJECTED, "Not suitable",
        expected_updated_at=linked.updated_at, reviewer="Reviewer",
    )
    assert status(food) == "rejected"
    confirmed = service.update_review(
        record.evidence_id, EvidenceStatus.CONFIRMED, "Reviewed",
        expected_updated_at=rejected.updated_at, reviewer="Reviewer",
    )
    assert confirmed.status == EvidenceStatus.CONFIRMED
    assert status(food) == "confirmed"
    assert status(textile) == "missing"


def test_dossier_and_exports_reject_missing_expired_and_revoked_grants(scoped):
    path, store, access = scoped
    with pytest.raises(ProfileAccessError):
        ScopedDossierService(path, None).build()
    with pytest.raises(ProfileAccessError):
        ScopedDossierService(path, TabProfileAccess("other", access.token, access.session_id))
    service = ScopedDossierService(path, access)
    store.revoke(access)
    for operation in (service.build, service.export_json, service.export_pdf):
        with pytest.raises(ProfileAccessError):
            operation()
    renewed = store.claim(access.profile_id, recover_profile_access(path, access.profile_id))
    expired = ScopedDossierService(path, renewed)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE profile_tab_grants SET expires_at=? WHERE profile_id=? AND revoked_at IS NULL",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), renewed.profile_id),
        )
    with pytest.raises(ProfileAccessError):
        expired.export_json()


def test_unconfirmed_facts_do_not_become_dossier_conclusions(scoped):
    path, store, access = scoped
    store.add_manual_fact(access, "annual_turnover: 8000000", expected_version=1)
    dossier = ScopedDossierService(path, access).build()
    assert "annual_turnover" not in dossier.confirmed_facts
    assert "annual_turnover" in dossier.missing_or_unconfirmed_facts


def test_global_source_reviews_only_restrict_and_do_not_leak_notes(scoped, monkeypatch):
    from orbix.domain import SourceReference, SourceVerificationStatus
    from orbix import scoped_dossier

    path, _, access = scoped
    sources = [
        SourceReference(
            source_id="reviewed", title="Test source", document_reference="test-only",
            verification_status=SourceVerificationStatus.PENDING,
        ),
        SourceReference(
            source_id="restricted", title="Test source", document_reference="test-only",
            verification_status=SourceVerificationStatus.VERIFIED,
        ),
    ]
    monkeypatch.setattr(scoped_dossier, "load_catalog", lambda: ([], sources))
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "INSERT INTO source_reviews(source_id, review_json, updated_at) VALUES (?, ?, ?)",
            [("reviewed", json.dumps({"verification_status": "verified",
                                      "verification_notes": "private-review-marker"}), "2026-01-01"),
             ("restricted", json.dumps({"verification_status": "outdated",
                                        "verification_notes": "private-review-marker"}), "2026-01-01")],
        )
    service = ScopedDossierService(path, access)
    dossier = service.build()
    assert [source.verification_status for source in dossier.sources] == [
        SourceVerificationStatus.PENDING, SourceVerificationStatus.OUTDATED,
    ]
    assert b"private-review-marker" not in service.export_json()
