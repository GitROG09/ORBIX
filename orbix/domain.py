from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class FactStatus(StrEnum):
    CONFIRMED = "confirmed"
    EXTRACTED = "extracted"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"
    CONTRADICTORY = "contradictory"


class RequirementStatus(StrEnum):
    APPLICABLE = "applicable"
    CONDITIONAL = "conditional"
    INAPPLICABLE = "inapplicable"
    UNRESOLVED = "unresolved"


class SourceVerificationStatus(StrEnum):
    VERIFIED = "verified"
    PENDING = "pending"
    CONFLICTING = "conflicting"
    OUTDATED = "outdated"
    MISSING = "missing"


class ConditionOperator(StrEnum):
    EQ = "eq"
    NE = "ne"
    IN = "in"
    NOT_IN = "not_in"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    CONTAINS = "contains"


class BusinessFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1)
    value: Any = None
    status: FactStatus = FactStatus.MISSING
    source_type: str = "user"
    source_reference: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    requires_confirmation: bool = False


class BusinessProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(min_length=1)
    profile_version: int = Field(default=1, ge=1)
    business_name: str | None = None
    facts: dict[str, BusinessFact] = Field(default_factory=dict)

    @model_validator(mode="after")
    def fact_keys_match_ids(self) -> BusinessProfile:
        for key, fact in self.facts.items():
            if key != fact.field_id:
                raise ValueError(f"Fact key '{key}' does not match field_id '{fact.field_id}'")
        return self

    def confirmed_value(self, field_id: str) -> tuple[bool, Any]:
        fact = self.facts.get(field_id)
        if fact is None or fact.status is not FactStatus.CONFIRMED or fact.value is None:
            return False, None
        return True, fact.value


class SourceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    issuing_authority: str | None = None
    official_url: str | None = None
    document_reference: str | None = None
    relevant_section: str | None = None
    verification_status: SourceVerificationStatus = SourceVerificationStatus.PENDING


class RuleCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1)
    operator: ConditionOperator
    value: Any = None


class RegulatoryRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str = Field(min_length=1)
    requirement_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    conditions: list[RuleCondition] = Field(default_factory=list)
    condition_logic: str = Field(default="all", pattern="^(all|any)$")
    conditional: bool = False
    dependencies: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    verification_status: SourceVerificationStatus = SourceVerificationStatus.PENDING


class RequirementEvaluation(BaseModel):
    requirement_id: str
    rule_id: str
    description: str
    status: RequirementStatus
    reasons: list[str] = Field(default_factory=list)
    fact_fields: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)


def _compare(actual: Any, condition: RuleCondition) -> bool:
    expected = condition.value
    match condition.operator:
        case ConditionOperator.EQ:
            return actual == expected
        case ConditionOperator.NE:
            return actual != expected
        case ConditionOperator.IN:
            return actual in expected
        case ConditionOperator.NOT_IN:
            return actual not in expected
        case ConditionOperator.GT:
            return actual > expected
        case ConditionOperator.GTE:
            return actual >= expected
        case ConditionOperator.LT:
            return actual < expected
        case ConditionOperator.LTE:
            return actual <= expected
        case ConditionOperator.CONTAINS:
            return expected in actual
    raise ValueError(f"Unsupported condition operator: {condition.operator}")


def evaluate_rules(
    profile: BusinessProfile,
    rules: list[RegulatoryRule],
    sources: list[SourceReference],
) -> list[RequirementEvaluation]:
    """Evaluate only verified, source-backed rules against confirmed profile facts."""
    by_requirement = {rule.requirement_id: rule for rule in rules}
    if len(by_requirement) != len(rules):
        raise ValueError("Each requirement_id must have exactly one rule")
    sources_by_id = {source.source_id: source for source in sources}
    cache: dict[str, RequirementEvaluation] = {}
    evaluating: set[str] = set()

    def evaluate(rule: RegulatoryRule) -> RequirementEvaluation:
        if rule.requirement_id in cache:
            return cache[rule.requirement_id]
        if rule.requirement_id in evaluating:
            return RequirementEvaluation(
                requirement_id=rule.requirement_id,
                rule_id=rule.rule_id,
                description=rule.description,
                status=RequirementStatus.UNRESOLVED,
                reasons=["A circular rule dependency prevents evaluation."],
                source_ids=rule.source_ids,
            )

        evaluating.add(rule.requirement_id)
        fact_fields: list[str] = []
        reasons: list[str] = []
        source_records = [sources_by_id.get(source_id) for source_id in rule.source_ids]

        if rule.verification_status is not SourceVerificationStatus.VERIFIED:
            reasons.append("The rule has not been verified.")
        if not rule.source_ids:
            reasons.append("No supporting source is registered.")
        elif any(
            source is None
            or source.verification_status is not SourceVerificationStatus.VERIFIED
            for source in source_records
        ):
            reasons.append("One or more supporting sources are not verified.")

        if reasons:
            result = RequirementEvaluation(
                requirement_id=rule.requirement_id,
                rule_id=rule.rule_id,
                description=rule.description,
                status=RequirementStatus.UNRESOLVED,
                reasons=reasons,
                source_ids=rule.source_ids,
            )
            evaluating.remove(rule.requirement_id)
            cache[rule.requirement_id] = result
            return result

        dependency_statuses: list[RequirementStatus] = []
        for dependency_id in rule.dependencies:
            dependency = by_requirement.get(dependency_id)
            if dependency is None:
                reasons.append(f"Dependency '{dependency_id}' has no registered rule.")
                continue
            dependency_result = evaluate(dependency)
            dependency_statuses.append(dependency_result.status)
        if reasons:
            status = RequirementStatus.UNRESOLVED
        else:
            condition_results: list[bool | None] = []
            for condition in rule.conditions:
                fact_fields.append(condition.field_id)
                known, actual = profile.confirmed_value(condition.field_id)
                if not known:
                    condition_results.append(None)
                    reasons.append(
                        f"Fact '{condition.field_id}' is missing or not confirmed."
                    )
                    continue
                try:
                    condition_results.append(_compare(actual, condition))
                except (TypeError, ValueError):
                    condition_results.append(None)
                    reasons.append(
                        f"Fact '{condition.field_id}' cannot be compared with this rule."
                    )

            if not condition_results:
                condition_status = RequirementStatus.UNRESOLVED
                reasons.append("The rule has no evaluable conditions.")
            elif rule.condition_logic == "all":
                if False in condition_results:
                    condition_status = RequirementStatus.INAPPLICABLE
                    reasons.append("At least one required condition is not met.")
                elif None in condition_results:
                    condition_status = RequirementStatus.UNRESOLVED
                else:
                    condition_status = RequirementStatus.APPLICABLE
                    reasons.append("All documented conditions are met.")
            else:
                if True in condition_results:
                    condition_status = RequirementStatus.APPLICABLE
                    reasons.append("At least one documented condition is met.")
                elif None in condition_results:
                    condition_status = RequirementStatus.UNRESOLVED
                else:
                    condition_status = RequirementStatus.INAPPLICABLE
                    reasons.append("No documented condition is met.")

            if condition_status is RequirementStatus.INAPPLICABLE:
                status = RequirementStatus.INAPPLICABLE
            elif RequirementStatus.INAPPLICABLE in dependency_statuses:
                status = RequirementStatus.INAPPLICABLE
                reasons.append("A prerequisite requirement is inapplicable.")
            elif condition_status is RequirementStatus.UNRESOLVED:
                status = RequirementStatus.UNRESOLVED
            elif RequirementStatus.UNRESOLVED in dependency_statuses:
                status = RequirementStatus.UNRESOLVED
                reasons.append("A prerequisite requirement is unresolved.")
            elif (
                rule.conditional
                or RequirementStatus.CONDITIONAL in dependency_statuses
            ):
                status = RequirementStatus.CONDITIONAL
                reasons.append("The source identifies this requirement as conditional.")
            else:
                status = RequirementStatus.APPLICABLE

        result = RequirementEvaluation(
            requirement_id=rule.requirement_id,
            rule_id=rule.rule_id,
            description=rule.description,
            status=status,
            reasons=reasons,
            fact_fields=list(dict.fromkeys(fact_fields)),
            source_ids=rule.source_ids,
        )
        evaluating.remove(rule.requirement_id)
        cache[rule.requirement_id] = result
        return result

    return [evaluate(rule) for rule in rules]
