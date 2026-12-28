from datetime import date, datetime, timezone
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from orbix.domain import (
    AssessmentType,
    BusinessProfile,
    EvidenceApplicability,
    EvidenceRequirement,
    EvidenceStatus,
    RequirementEvaluation,
    RegulatoryRule,
    SourceReference,
    assessment_type_for_date,
    current_assessment_date,
    evaluate_rules,
    resolve_assessment_date,
)

TEST_FIXTURE_WARNING = "TEST DATA — NOT A REAL BUSINESS. Confirmations are test decisions, not real-world verification."


class ChecklistEvidenceStatus(StrEnum):
    MISSING = "missing"
    PENDING_REVIEW = "pending_review"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNREADABLE = "unreadable"
    CONFLICTING = "conflicting"


class ChecklistEvidenceLink(BaseModel):
    evidence_id: str
    status: str
    provenance: str
    profile_version: int | None = None


class DocumentChecklistItem(BaseModel):
    evidence_id: str
    description: str
    applicability: EvidenceApplicability
    source_applicability: EvidenceApplicability
    condition: str | None = None
    requirement_id: str
    source_ids: list[str] = Field(default_factory=list)
    source_sections: dict[str, str] = Field(default_factory=dict)
    missing: bool = False
    evidence_status: ChecklistEvidenceStatus = ChecklistEvidenceStatus.MISSING
    evidence_links: list[ChecklistEvidenceLink] = Field(default_factory=list)
    link_provenance: list[str] = Field(default_factory=list)


class ReadinessDossier(BaseModel):
    profile_id: str
    profile_version: int
    assessment_date: date = Field(default_factory=current_assessment_date)
    assessment_type: AssessmentType = AssessmentType.CURRENT
    assessment_warning: str | None = None
    business_name: str | None = None
    journey: str = "FSSAI food-business registration/licensing (selected demo journey)"
    synthetic_profile: bool = False
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    pathway_status: str = "Unresolved"
    confirmed_facts: dict[str, Any] = Field(default_factory=dict)
    confirmed_synthetic_facts: dict[str, Any] = Field(default_factory=dict)
    fact_statuses: dict[str, str] = Field(default_factory=dict)
    requirements: list[RequirementEvaluation] = Field(default_factory=list)
    missing_or_unconfirmed_facts: list[str] = Field(default_factory=list)
    evidence_inventory: list[dict[str, Any]] = Field(default_factory=list)
    document_checklist: list[DocumentChecklistItem] = Field(default_factory=list)
    missing_documents: list[str] = Field(default_factory=list)
    pending_documents: list[str] = Field(default_factory=list)
    sources: list[SourceReference] = Field(default_factory=list)
    clarification_issues: list[dict[str, Any]] = Field(default_factory=list)
    audit_history: list[dict[str, Any]] = Field(default_factory=list)
    limitations: list[str] = Field(
        default_factory=lambda: [
            "This is a prototype decision-support draft, not an official determination.",
            "No government application is submitted by ORBIX.",
            "Uploaded files are not authenticated by ORBIX.",
        ]
    )


def _has_link(record: dict[str, Any], key: str, identifier: str) -> bool:
    links = record.get(key)
    return isinstance(links, list) and identifier in links


def build_dossier(
    profile: BusinessProfile,
    rules: list[RegulatoryRule],
    sources: list[SourceReference],
    evidence_records: list[dict[str, Any]] | None = None,
    clarification_issues: list[dict[str, Any]] | None = None,
    audit_history: list[dict[str, Any]] | None = None,
    assessment_date: date | str | None = None,
    test_fixture: bool = False,
) -> ReadinessDossier:
    selected_date = resolve_assessment_date(assessment_date)
    assessment_type = assessment_type_for_date(selected_date)
    evaluations = evaluate_rules(
        profile,
        rules,
        sources,
        assessment_date=selected_date,
    )
    unconfirmed = sorted(
        field_id
        for field_id in profile.facts
        if not profile.confirmed_value(field_id)[0]
    )
    confirmed_facts = {
        field_id: fact.value
        for field_id, fact in profile.facts.items()
        if profile.confirmed_value(field_id)[0]
    }
    if not evaluations:
        pathway_status = "Unresolved — no verified regulatory rules are active."
    elif any(item.status.value == "unresolved" for item in evaluations):
        pathway_status = "Unresolved — one or more findings require clarification."
    elif any(item.status.value == "conditional" for item in evaluations):
        pathway_status = "Candidate only — human review is required before relying on a pathway."
    else:
        pathway_status = "Evaluated — review each source-linked finding."
    profile_evidence = [
        item for item in (evidence_records or [])
        if item.get("profile_id") == profile.profile_id
    ]
    regulatory_requirement_ids = {rule.requirement_id for rule in rules}
    document_checklist: list[DocumentChecklistItem] = []
    for evaluation in evaluations:
        if evaluation.status.value == "inapplicable":
            continue
        evidence_requirements = [
            (EvidenceRequirement(
                evidence_id=f"legacy:{evidence}",
                description=evidence,
                applicability=EvidenceApplicability.REQUIRED,
            ), False)
            for evidence in evaluation.required_evidence
        ]
        evidence_requirements.extend((item, True) for item in evaluation.evidence_requirements)
        for requirement, is_catalogue_id in evidence_requirements:
            if evaluation.status.value == "unresolved":
                applicability = EvidenceApplicability.UNRESOLVED
            elif evaluation.status.value == "conditional":
                if requirement.applicability is EvidenceApplicability.REQUIRED:
                    applicability = EvidenceApplicability.CONDITIONAL
                else:
                    applicability = requirement.applicability
            else:
                applicability = requirement.applicability
            links: list[ChecklistEvidenceLink] = []
            legacy_fact = profile.facts.get(requirement.evidence_id)
            for record in profile_evidence:
                if not is_catalogue_id:
                    continue
                record_id = record.get("evidence_id")
                if not isinstance(record_id, str) or not record_id:
                    continue
                provenance = None
                if _has_link(record, "linked_checklist_ids", requirement.evidence_id):
                    provenance = "checklist_id"
                elif (
                    requirement.evidence_id not in regulatory_requirement_ids
                    and _has_link(record, "linked_requirement_ids", requirement.evidence_id)
                ):
                    provenance = "legacy_requirement_id"
                elif legacy_fact and profile.confirmed_value(requirement.evidence_id)[0]:
                    if _has_link(record, "linked_fact_ids", legacy_fact.fact_id):
                        provenance = "legacy_fact_id"
                    elif _has_link(record, "linked_fact_ids", requirement.evidence_id):
                        provenance = "legacy_fact_field_id"
                    elif record_id in legacy_fact.evidence_ids:
                        provenance = "legacy_fact_evidence_id"
                if provenance:
                    status = record.get("status", "unknown")
                    note = record.get("review_note")
                    if status == EvidenceStatus.CONFIRMED and not (
                        isinstance(note, str) and note.strip()
                    ):
                        status = "confirmation_without_review_note"
                    links.append(ChecklistEvidenceLink(
                        evidence_id=record_id,
                        status=status,
                        provenance=provenance,
                        profile_version=record.get("profile_version"),
                    ))
            statuses = {link.status for link in links}
            known_statuses = {status.value for status in EvidenceStatus}
            if EvidenceStatus.CONFLICTING in statuses:
                evidence_status = ChecklistEvidenceStatus.CONFLICTING
            elif EvidenceStatus.CONFIRMED in statuses:
                evidence_status = ChecklistEvidenceStatus.CONFIRMED
            elif statuses - known_statuses or statuses & {
                EvidenceStatus.UPLOADED, EvidenceStatus.PROCESSING,
                EvidenceStatus.EXTRACTED, EvidenceStatus.AWAITING_REVIEW,
            }:
                evidence_status = ChecklistEvidenceStatus.PENDING_REVIEW
            elif EvidenceStatus.UNREADABLE in statuses:
                evidence_status = ChecklistEvidenceStatus.UNREADABLE
            elif EvidenceStatus.REJECTED in statuses:
                evidence_status = ChecklistEvidenceStatus.REJECTED
            else:
                evidence_status = ChecklistEvidenceStatus.MISSING
            document_checklist.append(
                DocumentChecklistItem(
                    evidence_id=requirement.evidence_id,
                    description=requirement.description,
                    applicability=applicability,
                    source_applicability=requirement.applicability,
                    condition=requirement.condition,
                    requirement_id=evaluation.requirement_id,
                    source_ids=evaluation.source_ids,
                    source_sections=evaluation.source_sections,
                    evidence_status=evidence_status,
                    evidence_links=links,
                    link_provenance=list(dict.fromkeys(link.provenance for link in links)),
                    missing=(
                        applicability is EvidenceApplicability.REQUIRED
                        and evidence_status is ChecklistEvidenceStatus.MISSING
                    ),
                )
            )
    missing_documents = list(
        dict.fromkeys(
            item.description
            for item in document_checklist
            if item.missing
        )
    )
    pending_documents = list(dict.fromkeys(
        item.description for item in document_checklist
        if item.applicability is EvidenceApplicability.REQUIRED
        and item.evidence_status is ChecklistEvidenceStatus.PENDING_REVIEW
    ))
    assessment_warning = (
        "Hypothetical future simulation; this result does not predict future legislation."
        if assessment_type is AssessmentType.FUTURE_SIMULATION
        else None
    )
    limitations = [
        "This is a prototype decision-support draft, not an official determination.",
        "No government application is submitted by ORBIX.",
        "Uploaded files are not authenticated by ORBIX.",
    ]
    if test_fixture or any(fact.source_type == "test_fixture" for fact in profile.facts.values()):
        limitations.insert(0, TEST_FIXTURE_WARNING)
    if assessment_warning:
        limitations.append(assessment_warning)
    return ReadinessDossier(
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        assessment_date=selected_date,
        assessment_type=assessment_type,
        assessment_warning=assessment_warning,
        business_name=profile.business_name,
        synthetic_profile=profile.is_synthetic,
        pathway_status=pathway_status,
        confirmed_facts=confirmed_facts,
        confirmed_synthetic_facts={
            field_id: value for field_id, value in confirmed_facts.items()
            if profile.facts[field_id].source_type == "synthetic_demo"
        },
        fact_statuses={
            field_id: fact.status.value
            for field_id, fact in profile.facts.items()
        },
        requirements=evaluations,
        missing_or_unconfirmed_facts=unconfirmed,
        evidence_inventory=profile_evidence,
        document_checklist=document_checklist,
        missing_documents=missing_documents,
        pending_documents=pending_documents,
        sources=sources,
        clarification_issues=clarification_issues or [],
        audit_history=[
            item for item in (audit_history or [])
            if item.get("profile_id") == profile.profile_id
        ],
        limitations=limitations,
    )
