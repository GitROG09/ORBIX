from datetime import date

from pydantic import BaseModel, Field

from orbix.domain import (
    AssessmentType,
    BusinessFact,
    BusinessProfile,
    RequirementEvaluation,
    RequirementStatus,
    RegulatoryRule,
    SourceReference,
    assessment_type_for_date,
    current_assessment_date,
    evaluate_rules,
    resolve_assessment_date,
)


class RequirementChange(BaseModel):
    requirement_id: str
    before: RequirementStatus
    after: RequirementStatus


class ScenarioResult(BaseModel):
    original_profile_version: int
    proposed_profile: BusinessProfile
    assessment_date: date = Field(default_factory=current_assessment_date)
    assessment_type: AssessmentType = AssessmentType.CURRENT
    changed_fields: list[str] = Field(default_factory=list)
    requirement_changes: list[RequirementChange] = Field(default_factory=list)
    unchanged_requirements: list[str] = Field(default_factory=list)
    newly_unresolved_requirements: list[str] = Field(default_factory=list)
    original_evaluations: list[RequirementEvaluation] = Field(default_factory=list)
    proposed_evaluations: list[RequirementEvaluation] = Field(default_factory=list)


def compare_scenario(
    profile: BusinessProfile,
    proposed_facts: dict[str, BusinessFact],
    rules: list[RegulatoryRule],
    sources: list[SourceReference],
    *,
    allow_synthetic: bool = False,
    assessment_date: date | str | None = None,
) -> ScenarioResult:
    selected_date = resolve_assessment_date(assessment_date)
    assessment_type = assessment_type_for_date(selected_date)
    proposed = profile.model_copy(deep=True)
    blocked_fields = {
        field_id for field_id, fact in profile.facts.items()
        if fact.contradicts or fact.pending_transcript or fact.pending_evidence
        or fact.pending_corrections or fact.status.value == "contradictory"
        or fact.value_qualifier == "approximate"
    }
    changed_fields = sorted(
        field_id
        for field_id, fact in proposed_facts.items()
        if field_id not in profile.facts
        or profile.facts[field_id].model_dump_json() != fact.model_dump_json()
    )
    for field_id, fact in proposed_facts.items():
        if fact.field_id != field_id:
            raise ValueError(f"Proposed fact key '{field_id}' does not match its field_id")
        if (
            field_id in blocked_fields
            and profile.facts[field_id].model_dump_json() != fact.model_dump_json()
        ):
            raise ValueError(
                f"Scenario proposals cannot replace unresolved fact '{field_id}'. Resolve it first."
            )
        proposed.facts[field_id] = fact

    original_evaluations = evaluate_rules(
        profile,
        rules,
        sources,
        allow_synthetic=allow_synthetic,
        assessment_date=selected_date,
    )
    proposed_evaluations = evaluate_rules(
        proposed,
        rules,
        sources,
        allow_synthetic=allow_synthetic,
        assessment_date=selected_date,
    )
    original_by_id = {item.requirement_id: item for item in original_evaluations}
    changes = [
        RequirementChange(
            requirement_id=item.requirement_id,
            before=original_by_id[item.requirement_id].status,
            after=item.status,
        )
        for item in proposed_evaluations
        if original_by_id[item.requirement_id].status != item.status
    ]
    changed_ids = {item.requirement_id for item in changes}
    newly_unresolved = [
        item.requirement_id
        for item in proposed_evaluations
        if item.status is RequirementStatus.UNRESOLVED
        and original_by_id[item.requirement_id].status is not RequirementStatus.UNRESOLVED
    ]
    return ScenarioResult(
        original_profile_version=profile.profile_version,
        proposed_profile=proposed,
        assessment_date=selected_date,
        assessment_type=assessment_type,
        changed_fields=changed_fields,
        requirement_changes=changes,
        unchanged_requirements=[
            item.requirement_id
            for item in proposed_evaluations
            if item.requirement_id not in changed_ids
        ],
        newly_unresolved_requirements=newly_unresolved,
        original_evaluations=original_evaluations,
        proposed_evaluations=proposed_evaluations,
    )
