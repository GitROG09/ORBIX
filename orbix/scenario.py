from pydantic import BaseModel, Field

from orbix.domain import (
    BusinessFact,
    BusinessProfile,
    RequirementEvaluation,
    RequirementStatus,
    RegulatoryRule,
    SourceReference,
    evaluate_rules,
)


class RequirementChange(BaseModel):
    requirement_id: str
    before: RequirementStatus
    after: RequirementStatus


class ScenarioResult(BaseModel):
    original_profile_version: int
    proposed_profile: BusinessProfile
    changed_fields: list[str] = Field(default_factory=list)
    requirement_changes: list[RequirementChange] = Field(default_factory=list)
    original_evaluations: list[RequirementEvaluation] = Field(default_factory=list)
    proposed_evaluations: list[RequirementEvaluation] = Field(default_factory=list)


def compare_scenario(
    profile: BusinessProfile,
    proposed_facts: dict[str, BusinessFact],
    rules: list[RegulatoryRule],
    sources: list[SourceReference],
) -> ScenarioResult:
    proposed = profile.model_copy(deep=True)
    changed_fields = sorted(proposed_facts)
    for field_id, fact in proposed_facts.items():
        if fact.field_id != field_id:
            raise ValueError(f"Proposed fact key '{field_id}' does not match its field_id")
        proposed.facts[field_id] = fact

    original_evaluations = evaluate_rules(profile, rules, sources)
    proposed_evaluations = evaluate_rules(proposed, rules, sources)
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
    return ScenarioResult(
        original_profile_version=profile.profile_version,
        proposed_profile=proposed,
        changed_fields=changed_fields,
        requirement_changes=changes,
        original_evaluations=original_evaluations,
        proposed_evaluations=proposed_evaluations,
    )
