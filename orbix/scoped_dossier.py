from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from orbix.catalog import load_catalog
from orbix.database import ProfileRepository
from orbix.domain import BusinessProfile, SourceVerificationStatus, evaluate_rules, resolve_assessment_date
from orbix.dossier import ReadinessDossier, build_dossier
from orbix.exports import dossier_json_bytes, dossier_pdf_bytes
from orbix.profile_store import ProfileAccessError, TabProfileAccess
from orbix.workflows import build_clarification_issues


class ScopedDossierService:
    """Generate dossiers and exports from a freshly authorized database snapshot."""

    def __init__(self, path: Path, access: TabProfileAccess | None) -> None:
        if not isinstance(access, TabProfileAccess):
            raise ProfileAccessError("Scoped profile access is required.")
        self._repository = ProfileRepository(path, profile_access=access)
        self._profile_id = access.profile_id

    def build(self, assessment_date: date | str | None = None) -> ReadinessDossier:
        with self._repository._authorized_transaction() as connection:
            self._repository._require_scoped_evidence(connection)
            row = connection.execute(
                """SELECT profile_json FROM business_profiles WHERE profile_id=?
                   ORDER BY profile_version DESC LIMIT 1""", (self._profile_id,),
            ).fetchone()
            if row is None:
                raise ProfileAccessError("Profile access is unavailable.")
            profile = BusinessProfile.model_validate_json(row["profile_json"])
            if profile.profile_id != self._profile_id:
                raise ProfileAccessError("Profile ownership is inconsistent.")
            evidence = [
                json.loads(item["record_json"]) for item in connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE profile_id=? ORDER BY created_at DESC",
                    (self._profile_id,),
                )
            ]
            events = [
                {"event_type": item["event_type"], "profile_id": item["profile_id"],
                 "profile_version": item["profile_version"], "details": json.loads(item["details_json"]),
                 "created_at": item["created_at"]}
                for item in connection.execute(
                    """SELECT event_type, profile_id, profile_version, details_json, created_at
                       FROM audit_events WHERE profile_id=? ORDER BY event_id DESC""",
                    (self._profile_id,),
                )
            ]
            reviews = {
                item["source_id"]: json.loads(item["review_json"])
                for item in connection.execute("SELECT source_id, review_json FROM source_reviews")
            }
        rules, sources = load_catalog()
        for source in sources:
            if source.source_id in reviews:
                review = reviews[source.source_id]
                if not isinstance(review, dict):
                    raise ValueError("A global source review is invalid.")
                status = SourceVerificationStatus(review.get("verification_status", "pending"))
                if status is not SourceVerificationStatus.VERIFIED:
                    source.verification_status = status
        selected_date = resolve_assessment_date(assessment_date)
        evaluations = evaluate_rules(profile, rules, sources, assessment_date=selected_date)
        issues = build_clarification_issues(profile, evaluations, sources)
        dossier = build_dossier(
            profile, rules, sources, evidence_records=evidence,
            clarification_issues=[issue.model_dump(mode="json") for issue in issues],
            audit_history=events, assessment_date=selected_date,
        )
        dossier.limitations.append(
            "Global source reviews can restrict verification, but cannot establish it in this scoped dossier."
        )
        return dossier

    def export_json(self, assessment_date: date | str | None = None) -> bytes:
        return dossier_json_bytes(self.build(assessment_date))

    def export_pdf(self, assessment_date: date | str | None = None) -> bytes:
        return dossier_pdf_bytes(self.build(assessment_date))
