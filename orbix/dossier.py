from pydantic import BaseModel, Field

from orbix.domain import (
    BusinessProfile,
    RequirementEvaluation,
    RequirementStatus,
    RegulatoryRule,
    SourceReference,
    evaluate_rules,
)


class ReadinessDossier(BaseModel):
    profile_id: str
    profile_version: int
    business_name: str | None = None
    requirements: list[RequirementEvaluation] = Field(default_factory=list)
    missing_or_unconfirmed_facts: list[str] = Field(default_factory=list)
    sources: list[SourceReference] = Field(default_factory=list)
    limitations: list[str] = Field(
        default_factory=lambda: [
            "This is a prototype decision-support draft, not an official determination.",
            "No government application is submitted by ORBIX.",
        ]
    )


def build_dossier(
    profile: BusinessProfile,
    rules: list[RegulatoryRule],
    sources: list[SourceReference],
) -> ReadinessDossier:
    evaluations = evaluate_rules(profile, rules, sources)
    unconfirmed = sorted(
        field_id
        for field_id, fact in profile.facts.items()
        if fact.status.value != "confirmed" or fact.value is None
    )
    return ReadinessDossier(
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        business_name=profile.business_name,
        requirements=evaluations,
        missing_or_unconfirmed_facts=unconfirmed,
        sources=sources,
    )
