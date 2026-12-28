from __future__ import annotations

import math
import re
from datetime import date, datetime, timezone
from enum import StrEnum
from itertools import combinations
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

TRANSCRIPT_SOURCE_TYPES = frozenset({
    "typed_transcript", "browser_speech_transcript", "edited_browser_speech_transcript",
    "simulated_speech_transcript",
})
CONVERSATION_SOURCE_TYPES = TRANSCRIPT_SOURCE_TYPES | {"quick_reply"}


class FactStatus(StrEnum):
    CONFIRMED = "confirmed"
    EXTRACTED = "extracted"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"
    CONTRADICTORY = "contradictory"
    REJECTED = "rejected"


class RequirementStatus(StrEnum):
    APPLICABLE = "applicable"
    CONDITIONAL = "conditional"
    INAPPLICABLE = "inapplicable"
    UNRESOLVED = "unresolved"


class ConditionEvaluationStatus(StrEnum):
    MET = "met"
    NOT_MET = "not_met"
    MISSING = "missing"
    UNCONFIRMED = "unconfirmed"
    AMBIGUOUS = "ambiguous"
    CONTRADICTORY = "contradictory"
    REJECTED = "rejected"
    INVALID = "invalid"


class AssessmentType(StrEnum):
    CURRENT = "current"
    HISTORICAL = "historical"
    FUTURE_SIMULATION = "future_simulation"


class SourceVerificationStatus(StrEnum):
    VERIFIED = "verified"
    PENDING = "pending"
    CONFLICTING = "conflicting"
    OUTDATED = "outdated"
    SUPERSEDED = "superseded"
    MISSING = "missing"


class SourceKind(StrEnum):
    OFFICIAL_PRIMARY = "official_primary"
    OFFICIAL_GUIDANCE = "official_guidance"
    SECONDARY = "secondary"
    SYNTHETIC = "synthetic"


class EvidenceStatus(StrEnum):
    UPLOADED = "uploaded"
    PROCESSING = "processing"
    EXTRACTED = "extracted"
    AWAITING_REVIEW = "awaiting_review"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNREADABLE = "unreadable"
    CONFLICTING = "conflicting"


class EvidenceApplicability(StrEnum):
    REQUIRED = "required"
    CONDITIONAL = "conditional"
    OPTIONAL = "optional"
    UNRESOLVED = "unresolved"


class ApplicationContext(StrEnum):
    NEW_APPLICATION = "new_application"
    EXISTING_FBO = "existing_fbo"


class Schedule1Criterion(StrEnum):
    DAIRY = "I"
    VEGETABLE_OIL = "II"
    SLAUGHTER_HOUSE = "III"
    MEAT_PROCESSING = "IV"
    HIGH_CAPACITY_FOOD_PROCESSING = "V"
    EXPORT_ORIENTED_UNIT = "VI"
    COMMERCIAL_IMPORTER = "VII"
    NON_SPECIFIED_FOOD_OR_PROCESS = "VIII"
    MULTI_STATE_FBO = "IX"
    CENTRAL_GOVERNMENT_CATERING = "X"


class Schedule1State(StrEnum):
    UNREVIEWED = "unreviewed"
    APPLICABLE = "applicable"
    NOT_APPLICABLE = "not_applicable"
    REQUIRES_HUMAN_REVIEW = "requires_human_review"


class Schedule1Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Schedule1State = Schedule1State.UNREVIEWED
    reviewed_by: str | None = None
    support: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)

    @field_validator("evidence_ids")
    @classmethod
    def evidence_ids_are_nonempty(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("Evidence IDs must not be blank.")
        return values

    @property
    def resolved(self) -> bool:
        return (
            self.state in {Schedule1State.APPLICABLE, Schedule1State.NOT_APPLICABLE}
            and bool(self.reviewed_by and self.reviewed_by.strip())
            and bool((self.support and self.support.strip()) or self.evidence_ids)
        )


class Schedule1Screen(BaseModel):
    model_config = ConfigDict(extra="forbid")

    criteria: dict[Schedule1Criterion, Schedule1Assessment] = Field(default_factory=dict)

    @model_validator(mode="after")
    def include_unreviewed_criteria(self) -> Schedule1Screen:
        for criterion in Schedule1Criterion:
            self.criteria.setdefault(criterion, Schedule1Assessment())
        return self

    @property
    def unresolved(self) -> list[str]:
        return [
            criterion.value for criterion in Schedule1Criterion
            if not self.criteria.get(criterion, Schedule1Assessment()).resolved
        ]

    @property
    def matches(self) -> list[str]:
        return [
            criterion.value for criterion in Schedule1Criterion
            if (assessment := self.criteria.get(criterion)) is not None
            and assessment.resolved
            and assessment.state is Schedule1State.APPLICABLE
        ]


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


def current_assessment_date() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _parse_iso_calendar_date(value: str, field_name: str) -> date:
    if (
        not isinstance(value, str)
        or len(value) != 10
        or value[4] != "-"
        or value[7] != "-"
    ):
        raise ValueError(f"{field_name} must use YYYY-MM-DD format.")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{field_name} must be a valid YYYY-MM-DD date.") from error


def resolve_assessment_date(value: date | str | None = None) -> date:
    if value is None:
        return current_assessment_date()
    if isinstance(value, datetime):
        raise ValueError("Assessment dates must be calendar dates, not timestamps.")
    if isinstance(value, date):
        return value
    return _parse_iso_calendar_date(value, "Assessment date")


def assessment_type_for_date(
    assessment_date: date | str,
    *,
    today: date | None = None,
) -> AssessmentType:
    selected_date = resolve_assessment_date(assessment_date)
    comparison_date = today or current_assessment_date()
    if selected_date < comparison_date:
        return AssessmentType.HISTORICAL
    if selected_date > comparison_date:
        return AssessmentType.FUTURE_SIMULATION
    return AssessmentType.CURRENT


def assessment_type_label(assessment_type: AssessmentType) -> str:
    return {
        AssessmentType.CURRENT: "Current assessment",
        AssessmentType.HISTORICAL: "Historical assessment",
        AssessmentType.FUTURE_SIMULATION: "Future simulation",
    }[assessment_type]


class PendingCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(default="annual_turnover", min_length=1)
    channel: Literal["conversation", "voice"] = "conversation"
    session_id: str | None = None
    message_id: str = Field(min_length=1)
    original_utterance: str | None = None
    correction_utterance: str | None = None
    value: int | float | str | None = None
    qualifier: Literal["exact", "approximate"] | None = None
    source_type: str = "typed_transcript"

    @field_validator("value", mode="before")
    @classmethod
    def reject_boolean_value(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("A correction value cannot be boolean.")
        return value

    @model_validator(mode="after")
    def validate_origin(self) -> PendingCorrection:
        if self.channel == "conversation" and not self.session_id:
            raise ValueError("Conversation corrections require a session ID.")
        if self.channel == "voice" and (
            self.session_id is not None
            or self.original_utterance is None
            or self.correction_utterance is None
        ):
            raise ValueError("Voice corrections require both utterance segments.")
        if self.source_type not in (
            CONVERSATION_SOURCE_TYPES if self.channel == "conversation" else TRANSCRIPT_SOURCE_TYPES
        ):
            raise ValueError("A correction must retain its transcript source type.")
        if self.value is None and self.qualifier is not None:
            raise ValueError("An incomplete correction cannot have a precision qualifier.")
        if self.value is not None:
            if self.field_id == "annual_turnover":
                if (
                    isinstance(self.value, bool) or not isinstance(self.value, (int, float))
                    or not math.isfinite(self.value) or self.value < 0 or self.qualifier is None
                ):
                    raise ValueError("A turnover correction requires a numeric value and precision.")
            elif not isinstance(self.value, str) or not self.value.strip() or self.qualifier is not None:
                raise ValueError("A text correction requires a non-empty value without a precision qualifier.")
        return self


class BusinessFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fact_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    field_id: str = Field(min_length=1)
    value: Any = None
    value_qualifier: Literal["exact", "approximate"] | None = None
    status: FactStatus = FactStatus.MISSING
    source_type: str = "user"
    source_reference: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    requires_confirmation: bool = False
    evidence_ids: list[str] = Field(default_factory=list)
    extraction_method: str | None = None
    profile_version: int | None = Field(default=None, ge=1)
    contradicts: list[str] = Field(default_factory=list)
    pending_transcript: BusinessFact | None = None
    pending_evidence: BusinessFact | None = None
    pending_corrections: list[PendingCorrection] = Field(default_factory=list)
    source_utterance: str | None = None
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    confirmed_at: datetime | None = None
    confirmed_by: str | None = None

    @model_validator(mode="after")
    def validate_catalog_fact_values(self) -> BusinessFact:
        if any(correction.field_id != self.field_id for correction in self.pending_corrections):
            raise ValueError("A pending correction target must match its fact field.")
        if self.pending_transcript is not None:
            candidate = self.pending_transcript
            if (
                self.status is not FactStatus.CONTRADICTORY
                or not self.requires_confirmation
                or candidate.field_id != self.field_id
                or candidate.status is not FactStatus.EXTRACTED
                or not candidate.requires_confirmation
                or candidate.source_type not in CONVERSATION_SOURCE_TYPES
                or candidate.pending_transcript is not None
                or candidate.pending_evidence is not None
                or candidate.pending_corrections
            ):
                raise ValueError("Invalid pending transcript conflict.")
        if self.pending_evidence is not None:
            candidate = self.pending_evidence
            if (
                self.status is not FactStatus.CONTRADICTORY
                or not self.requires_confirmation
                or candidate.field_id != self.field_id
                or candidate.status is not FactStatus.EXTRACTED
                or not candidate.requires_confirmation
                or candidate.source_type != "document_candidate"
                or candidate.pending_transcript is not None
                or candidate.pending_evidence is not None
                or candidate.pending_corrections
                or candidate.contradicts
                or self.pending_transcript is not None
            ):
                raise ValueError("Invalid pending evidence conflict.")
        if self.value is None:
            if self.value_qualifier == "approximate":
                raise ValueError("An approximate fact must include its proposed value.")
            return self
        if self.value_qualifier is not None and self.field_id != "annual_turnover":
            raise ValueError("Only annual_turnover may carry a precision qualifier.")
        if self.value_qualifier == "approximate" and (
            isinstance(self.value, bool)
            or not isinstance(self.value, (int, float, str))
            or (isinstance(self.value, str) and not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", self.value.strip()))
            or (isinstance(self.value, (int, float)) and (not math.isfinite(self.value) or self.value < 0))
        ):
            raise ValueError("An approximate turnover must be a non-negative numeric value.")
        if self.field_id == "application_date":
            if not isinstance(self.value, str):
                raise ValueError("application_date must use YYYY-MM-DD format.")
            _parse_iso_calendar_date(self.value, "application_date")
        elif self.field_id == "application_context":
            if (
                not isinstance(self.value, str)
                or self.value not in {context.value for context in ApplicationContext}
            ):
                raise ValueError(
                    "application_context must be 'new_application' or 'existing_fbo'."
                )
        elif self.field_id == "schedule_1_criteria":
            if not isinstance(self.value, list):
                raise ValueError("schedule_1_criteria must be a list of Schedule 1 items.")
            allowed = {criterion.value for criterion in Schedule1Criterion}
            if any(not isinstance(item, str) or item not in allowed for item in self.value):
                raise ValueError("schedule_1_criteria contains an unknown Schedule 1 item.")
            if len(self.value) != len(set(self.value)):
                raise ValueError("schedule_1_criteria cannot contain duplicate items.")
        elif self.field_id == "schedule_1_screen":
            Schedule1Screen.model_validate({"criteria": self.value})
        return self


class PendingCorrectionIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)


class BusinessProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(min_length=1)
    profile_version: int = Field(default=1, ge=1)
    business_name: str | None = None
    is_synthetic: bool = False
    facts: dict[str, BusinessFact] = Field(default_factory=dict)
    pending_correction_intents: list[PendingCorrectionIntent] = Field(default_factory=list)

    @model_validator(mode="after")
    def fact_keys_match_ids(self) -> BusinessProfile:
        for key, fact in self.facts.items():
            if key != fact.field_id:
                raise ValueError(f"Fact key '{key}' does not match field_id '{fact.field_id}'")
        return self

    def schedule_1_unresolved(self) -> list[str]:
        fact = self.facts.get("schedule_1_screen")
        if (
            fact is None or fact.status is not FactStatus.CONFIRMED
            or fact.requires_confirmation or fact.value is None or fact.contradicts
            or fact.pending_transcript or fact.pending_evidence or fact.pending_corrections
        ):
            return [criterion.value for criterion in Schedule1Criterion]
        screen = Schedule1Screen.model_validate({"criteria": fact.value})
        unresolved = set(screen.unresolved)
        legacy = self.facts.get("schedule_1_criteria")
        if legacy and (legacy.status is FactStatus.CONTRADICTORY or legacy.contradicts):
            return [criterion.value for criterion in Schedule1Criterion]
        if legacy and legacy.status is FactStatus.CONFIRMED and not legacy.requires_confirmation and legacy.value is not None:
            legacy_matches = set(legacy.value)
            for criterion, assessment in screen.criteria.items():
                if assessment.resolved and (
                    (criterion.value in legacy_matches)
                    != (assessment.state is Schedule1State.APPLICABLE)
                ):
                    unresolved.add(criterion.value)
        return [criterion.value for criterion in Schedule1Criterion if criterion.value in unresolved]

    def confirmed_value(self, field_id: str) -> tuple[bool, Any]:
        if field_id in {"schedule_1_matches", "schedule_1_no_central_match"}:
            fact = self.facts.get("schedule_1_screen")
            if (
                fact is None or fact.status is not FactStatus.CONFIRMED
                or fact.requires_confirmation or fact.value is None or fact.contradicts
                or fact.pending_transcript or fact.pending_evidence or fact.pending_corrections
            ):
                return False, None
            screen = Schedule1Screen.model_validate({"criteria": fact.value})
            if screen.matches:
                return True, screen.matches if field_id == "schedule_1_matches" else False
            if self.schedule_1_unresolved():
                return False, None
            return True, [] if field_id == "schedule_1_matches" else True
        fact = self.facts.get(field_id)
        if (
            fact is None
            or fact.field_id != field_id
            or fact.status is not FactStatus.CONFIRMED
            or fact.requires_confirmation
            or fact.contradicts
            or fact.pending_transcript is not None
            or fact.pending_evidence is not None
            or fact.pending_corrections
            or fact.value_qualifier == "approximate"
            or fact.value is None
        ):
            return False, None
        return True, fact.value


class SyntheticSourceClaim(BaseModel):
    """A demo source's claim that a single-valued fact must equal a string."""

    model_config = ConfigDict(extra="forbid")

    requirement_id: str = Field(min_length=1)
    field_id: str = Field(min_length=1)
    value: str = Field(min_length=1)


class SourceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    issuing_authority: str | None = None
    official_url: str | None = None
    document_reference: str | None = None
    document_type: str | None = None
    source_kind: SourceKind = SourceKind.OFFICIAL_PRIMARY
    publication_date: str | None = None
    effective_date: str | None = None
    retrieval_date: str | None = None
    verification_date: str | None = None
    version: str | None = None
    superseded_by: str | None = None
    relevant_section: str | None = None
    applicable_requirement_ids: list[str] = Field(default_factory=list)
    content_hash: str | None = None
    verification_notes: str | None = None
    verification_status: SourceVerificationStatus = SourceVerificationStatus.PENDING
    synthetic_claims: list[SyntheticSourceClaim] = Field(default_factory=list)

    @model_validator(mode="after")
    def verified_source_has_locator(self) -> SourceReference:
        if self.synthetic_claims and self.source_kind is not SourceKind.SYNTHETIC:
            raise ValueError("Synthetic claims can only be attached to synthetic sources.")
        if (
            self.verification_status is SourceVerificationStatus.VERIFIED
            and not (self.official_url and self.official_url.strip())
            and not (self.document_reference and self.document_reference.strip())
        ):
            raise ValueError(
                "A verified source must include an official_url or document_reference."
            )
        return self


class RuleCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1)
    operator: ConditionOperator
    value: Any = None


class ConditionEvaluation(BaseModel):
    field_id: str
    operator: ConditionOperator
    expected_value: Any = None
    actual_value: Any = None
    status: ConditionEvaluationStatus
    explanation: str


class EvidenceRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    applicability: EvidenceApplicability
    condition: str | None = None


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
    source_sections: dict[str, str] = Field(default_factory=dict)
    effective_date: str | None = None
    required_evidence: list[str] = Field(default_factory=list)
    evidence_requirements: list[EvidenceRequirement] = Field(default_factory=list)
    human_review_required: bool = False
    synthetic: bool = False
    verification_status: SourceVerificationStatus = SourceVerificationStatus.PENDING

    @field_validator("effective_date")
    @classmethod
    def effective_date_is_iso_calendar_date(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_iso_calendar_date(value, "Rule effective_date")
        return value


class SourceConflictClaim(BaseModel):
    source_id: str
    source_title: str
    source_kind: SourceKind
    value: str


class SourceConflict(BaseModel):
    requirement_id: str
    field_id: str
    claims: list[SourceConflictClaim]
    reason: str


class RequirementEvaluation(BaseModel):
    requirement_id: str
    rule_id: str
    description: str
    status: RequirementStatus
    reasons: list[str] = Field(default_factory=list)
    fact_fields: list[str] = Field(default_factory=list)
    condition_evaluations: list[ConditionEvaluation] = Field(default_factory=list)
    source_conflicts: list[SourceConflict] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    source_sections: dict[str, str] = Field(default_factory=dict)
    uncertainty_reason: str | None = None
    human_review_required: bool = False
    required_evidence: list[str] = Field(default_factory=list)
    evidence_requirements: list[EvidenceRequirement] = Field(default_factory=list)
    assessment_date: date = Field(default_factory=current_assessment_date)
    assessment_type: AssessmentType = AssessmentType.CURRENT
    rule_effective_date: date | None = None


def _compare(actual: Any, condition: RuleCondition) -> bool:
    expected = condition.value

    def compatible_types(left: Any, right: Any) -> bool:
        if isinstance(left, bool) or isinstance(right, bool):
            return isinstance(left, bool) and isinstance(right, bool)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return True
        return type(left) is type(right)

    def require_compatible_types(left: Any, right: Any) -> None:
        if not compatible_types(left, right):
            raise TypeError("Condition and fact values have incompatible types.")

    match condition.operator:
        case ConditionOperator.EQ:
            require_compatible_types(actual, expected)
            return actual == expected
        case ConditionOperator.NE:
            require_compatible_types(actual, expected)
            return actual != expected
        case ConditionOperator.IN:
            if isinstance(expected, str):
                require_compatible_types(actual, expected)
                return actual in expected
            if isinstance(expected, dict):
                candidates = list(expected)
            elif isinstance(expected, (list, tuple, set, frozenset)):
                candidates = list(expected)
            else:
                raise TypeError("The 'in' operator requires a collection condition value.")
            compatible = [candidate for candidate in candidates if compatible_types(actual, candidate)]
            if candidates and not compatible:
                raise TypeError("No collection value is compatible with the fact type.")
            return any(actual == candidate for candidate in compatible)
        case ConditionOperator.NOT_IN:
            return not _compare(
                actual,
                condition.model_copy(update={"operator": ConditionOperator.IN}),
            )
        case ConditionOperator.GT:
            require_compatible_types(actual, expected)
            return actual > expected
        case ConditionOperator.GTE:
            require_compatible_types(actual, expected)
            return actual >= expected
        case ConditionOperator.LT:
            require_compatible_types(actual, expected)
            return actual < expected
        case ConditionOperator.LTE:
            require_compatible_types(actual, expected)
            return actual <= expected
        case ConditionOperator.CONTAINS:
            if isinstance(actual, str):
                require_compatible_types(expected, actual)
                return expected in actual
            if isinstance(actual, dict):
                candidates = list(actual)
            elif isinstance(actual, (list, tuple, set, frozenset)):
                candidates = list(actual)
            else:
                raise TypeError("The 'contains' operator requires a collection fact value.")
            compatible = [candidate for candidate in candidates if compatible_types(expected, candidate)]
            if candidates and not compatible:
                raise TypeError("No collection value is compatible with the condition type.")
            return any(expected == candidate for candidate in compatible)
    raise ValueError(f"Unsupported condition operator: {condition.operator}")


def _condition_value_text(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return repr(value)


def _unmet_condition_explanation(
    actual: Any,
    condition: RuleCondition,
) -> str:
    comparisons = {
        ConditionOperator.EQ: "does not equal the required value",
        ConditionOperator.NE: "equals the value it is required to differ from",
        ConditionOperator.IN: "is not one of the required values",
        ConditionOperator.NOT_IN: "is one of the values that must be excluded",
        ConditionOperator.GT: "is not greater than the required value",
        ConditionOperator.GTE: "is below the required minimum",
        ConditionOperator.LT: "is not less than the required value",
        ConditionOperator.LTE: "exceeds the allowed maximum",
        ConditionOperator.CONTAINS: "does not contain the required value",
    }
    return (
        f"The confirmed value {_condition_value_text(actual)} "
        f"{comparisons[condition.operator]} {_condition_value_text(condition.value)}; "
        "the required condition is not met."
    )


def _unavailable_condition_status(
    profile: BusinessProfile,
    field_id: str,
) -> ConditionEvaluationStatus:
    fact = profile.facts.get(field_id)
    if fact is None or fact.value is None:
        return ConditionEvaluationStatus.MISSING
    if fact.contradicts or fact.pending_corrections or fact.status is FactStatus.CONTRADICTORY:
        return ConditionEvaluationStatus.CONTRADICTORY
    if fact.status is FactStatus.MISSING:
        return ConditionEvaluationStatus.MISSING
    return {
        FactStatus.AMBIGUOUS: ConditionEvaluationStatus.AMBIGUOUS,
        FactStatus.REJECTED: ConditionEvaluationStatus.REJECTED,
    }.get(fact.status, ConditionEvaluationStatus.UNCONFIRMED)


def _unavailable_condition_explanation(
    field_id: str,
    status: ConditionEvaluationStatus,
    *,
    approximate: bool = False,
) -> str:
    if approximate:
        return (
            f"Fact '{field_id}' is approximate. This requirement cannot be evaluated "
            "until an exact value is supplied and confirmed."
        )
    explanations = {
        ConditionEvaluationStatus.MISSING: (
            f"Fact '{field_id}' is missing. This requirement cannot be evaluated until the fact is supplied."
        ),
        ConditionEvaluationStatus.UNCONFIRMED: (
            f"Fact '{field_id}' is unconfirmed. This requirement cannot be evaluated until the fact is reviewed and confirmed."
        ),
        ConditionEvaluationStatus.AMBIGUOUS: (
            f"Fact '{field_id}' is ambiguous. This requirement cannot be evaluated until the ambiguity is clarified."
        ),
        ConditionEvaluationStatus.CONTRADICTORY: (
            f"Fact '{field_id}' is contradictory. This requirement cannot be evaluated until the conflict is resolved."
        ),
        ConditionEvaluationStatus.REJECTED: (
            f"Fact '{field_id}' was rejected. This requirement cannot be evaluated until the fact is corrected or reviewed."
        ),
    }
    return explanations[status]


class AssessmentOnHoldError(ValueError):
    pass


def evaluate_rules(
    profile: BusinessProfile,
    rules: list[RegulatoryRule],
    sources: list[SourceReference],
    *,
    allow_synthetic: bool = False,
    assessment_date: date | str | None = None,
) -> list[RequirementEvaluation]:
    """Evaluate verified rules against confirmed facts; synthetic rules are opt-in only."""
    if profile.pending_correction_intents:
        raise AssessmentOnHoldError(
            "A correction target must be identified or the correction cancelled before assessment."
        )
    today = current_assessment_date()
    selected_date = (
        today
        if assessment_date is None
        else resolve_assessment_date(assessment_date)
    )
    assessment_type = assessment_type_for_date(selected_date, today=today)
    by_requirement = {rule.requirement_id: rule for rule in rules}
    if len(by_requirement) != len(rules):
        raise ValueError("Each requirement_id must have exactly one rule")
    if len({rule.rule_id for rule in rules}) != len(rules):
        raise ValueError("Each rule_id must be unique")
    effective_dates = {
        rule.requirement_id: (
            _parse_iso_calendar_date(rule.effective_date, "Rule effective_date")
            if rule.effective_date is not None
            else None
        )
        for rule in rules
    }
    sources_by_id = {source.source_id: source for source in sources}
    if len(sources_by_id) != len(sources):
        raise ValueError("Each source_id must have exactly one source")
    conflicts_by_requirement: dict[str, list[SourceConflict]] = {}
    demo_conflicts_by_field: dict[str, list[SourceConflict]] = {}
    for rule in rules:
        claims_by_field: dict[str, list[SourceConflictClaim]] = {}
        rule_fields = {condition.field_id for condition in rule.conditions}
        for source_id in rule.source_ids:
            source = sources_by_id.get(source_id)
            if source is None or source.source_kind is not SourceKind.SYNTHETIC:
                continue
            for claim in source.synthetic_claims:
                if claim.requirement_id == rule.requirement_id and claim.field_id in rule_fields:
                    claims_by_field.setdefault(claim.field_id, []).append(
                        SourceConflictClaim(
                            source_id=source.source_id,
                            source_title=source.title,
                            source_kind=source.source_kind,
                            value=claim.value,
                        )
                    )
        for field_id, claims in claims_by_field.items():
            for first, second in combinations(claims, 2):
                if first.source_id == second.source_id or first.value == second.value:
                    continue
                reason = (
                    f"Sources {first.source_id} and {second.source_id} claim that "
                    f"the single-valued fact '{field_id}' must equal "
                    f"{first.value!r} and {second.value!r}, respectively; "
                    "the claims cannot both be true. Human review is required."
                )
                conflict = SourceConflict(
                    requirement_id=rule.requirement_id,
                    field_id=field_id,
                    claims=[first, second],
                    reason=reason,
                )
                conflicts_by_requirement.setdefault(rule.requirement_id, []).append(conflict)
                if rule.synthetic:
                    demo_conflicts_by_field.setdefault(field_id, []).append(conflict)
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
                source_sections=rule.source_sections,
                human_review_required=True,
                assessment_date=selected_date,
                assessment_type=assessment_type,
                rule_effective_date=effective_dates[rule.requirement_id],
                required_evidence=rule.required_evidence,
                evidence_requirements=rule.evidence_requirements,
            )

        evaluating.add(rule.requirement_id)
        fact_fields: list[str] = []
        condition_evaluations: list[ConditionEvaluation] = []
        reasons: list[str] = []
        effective_date = effective_dates[rule.requirement_id]
        date_notes = (
            ["No effective date is recorded for this rule."]
            if effective_date is None
            else []
        )
        if effective_date is not None and effective_date > selected_date:
            reasons.append(
                f"Rule effective date {effective_date.isoformat()} is after "
                f"assessment date {selected_date.isoformat()}; it is not treated "
                "as currently applicable."
            )
        source_records = [sources_by_id.get(source_id) for source_id in rule.source_ids]
        source_conflicts = list(conflicts_by_requirement.get(rule.requirement_id, []))
        if allow_synthetic and rule.synthetic:
            for condition in rule.conditions:
                for conflict in demo_conflicts_by_field.get(condition.field_id, []):
                    if conflict not in source_conflicts:
                        source_conflicts.append(conflict)
        for conflict in source_conflicts:
            reasons.append(f"Conflicting source claims: {conflict.reason}")
        for field_id in dict.fromkeys(conflict.field_id for conflict in source_conflicts):
            reasons.append(
                f"Requirement '{rule.requirement_id}' cannot be determined until "
                f"the source conflict affecting '{field_id}' is resolved."
            )

        if rule.synthetic and not allow_synthetic:
            reasons.append("Synthetic demo rules cannot support regulatory conclusions.")
        if rule.verification_status is not SourceVerificationStatus.VERIFIED:
            reasons.append("The rule has not been verified.")
        if not rule.source_ids:
            reasons.append("No supporting source is registered.")
        elif any(
            source is None
            or source.verification_status is not SourceVerificationStatus.VERIFIED
            or (
                source.source_kind is SourceKind.SYNTHETIC
                and not allow_synthetic
            )
            or source.source_kind is SourceKind.SECONDARY
            for source in source_records
        ):
            reasons.append(
                "One or more supporting sources are missing, unverified, "
                "synthetic, or not an authoritative source."
            )

        if reasons:
            reasons.extend(date_notes)
            result = RequirementEvaluation(
                requirement_id=rule.requirement_id,
                rule_id=rule.rule_id,
                description=rule.description,
                status=RequirementStatus.UNRESOLVED,
                reasons=reasons,
                source_conflicts=source_conflicts,
                source_ids=rule.source_ids,
                source_sections=rule.source_sections,
                uncertainty_reason="; ".join(reasons),
                human_review_required=True,
                required_evidence=rule.required_evidence,
                evidence_requirements=rule.evidence_requirements,
                assessment_date=selected_date,
                assessment_type=assessment_type,
                rule_effective_date=effective_date,
            )
            evaluating.remove(rule.requirement_id)
            cache[rule.requirement_id] = result
            return result

        dependency_statuses: list[RequirementStatus] = []
        dependency_reasons: list[str] = []
        for dependency_id in rule.dependencies:
            dependency = by_requirement.get(dependency_id)
            if dependency is None:
                reasons.append(f"Dependency '{dependency_id}' has no registered rule.")
                continue
            dependency_result = evaluate(dependency)
            dependency_statuses.append(dependency_result.status)
            if dependency_result.status is RequirementStatus.UNRESOLVED:
                dependency_reasons.extend(
                    f"Dependency '{dependency_id}': {reason}"
                    for reason in dependency_result.reasons
                )
        if reasons:
            status = RequirementStatus.UNRESOLVED
        else:
            condition_results: list[bool | None] = []
            for condition in rule.conditions:
                fact_fields.append(condition.field_id)
                known, actual = profile.confirmed_value(condition.field_id)
                if not known:
                    condition_results.append(None)
                    fact = profile.facts.get(condition.field_id)
                    approximate = bool(
                        fact and fact.value_qualifier == "approximate"
                        and not fact.pending_transcript
                        and not fact.contradicts and fact.value is not None
                        and fact.status in {FactStatus.EXTRACTED, FactStatus.CONFIRMED}
                    )
                    condition_status = _unavailable_condition_status(
                        profile,
                        condition.field_id,
                    )
                    condition_evaluations.append(
                        ConditionEvaluation(
                            field_id=condition.field_id,
                            operator=condition.operator,
                            expected_value=condition.value,
                            status=condition_status,
                            explanation=_unavailable_condition_explanation(
                                condition.field_id,
                                condition_status,
                                approximate=approximate,
                            ),
                        )
                    )
                    reasons.append(
                        f"Fact '{condition.field_id}' is approximate; an exact value is not confirmed."
                        if approximate else
                        f"Fact '{condition.field_id}' is missing or not confirmed."
                    )
                    continue
                try:
                    condition_met = _compare(actual, condition)
                except (TypeError, ValueError):
                    condition_results.append(None)
                    condition_evaluations.append(
                        ConditionEvaluation(
                            field_id=condition.field_id,
                            operator=condition.operator,
                            expected_value=condition.value,
                            actual_value=actual,
                            status=ConditionEvaluationStatus.INVALID,
                            explanation=(
                                f"The confirmed value for '{condition.field_id}' cannot be compared "
                                "with the configured condition."
                            ),
                        )
                    )
                    reasons.append(
                        f"Fact '{condition.field_id}' cannot be compared with this rule."
                    )
                else:
                    condition_results.append(condition_met)
                    if condition_met:
                        explanation = (
                            f"The confirmed value {_condition_value_text(actual)} satisfies "
                            f"the required condition for '{condition.field_id}'."
                        )
                        condition_status = ConditionEvaluationStatus.MET
                    else:
                        explanation = _unmet_condition_explanation(actual, condition)
                        condition_status = ConditionEvaluationStatus.NOT_MET
                    condition_evaluations.append(
                        ConditionEvaluation(
                            field_id=condition.field_id,
                            operator=condition.operator,
                            expected_value=condition.value,
                            actual_value=actual,
                            status=condition_status,
                            explanation=explanation,
                        )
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

            if RequirementStatus.UNRESOLVED in dependency_statuses:
                status = RequirementStatus.UNRESOLVED
                reasons.append("A mandatory prerequisite is unresolved.")
            elif condition_status is RequirementStatus.INAPPLICABLE:
                status = RequirementStatus.INAPPLICABLE
            elif RequirementStatus.INAPPLICABLE in dependency_statuses:
                status = RequirementStatus.INAPPLICABLE
                reasons.append("A prerequisite requirement is inapplicable.")
            elif condition_status is RequirementStatus.UNRESOLVED:
                status = RequirementStatus.UNRESOLVED
            elif (
                rule.conditional
                or RequirementStatus.CONDITIONAL in dependency_statuses
            ):
                status = RequirementStatus.CONDITIONAL
                reasons.append("The source identifies this requirement as conditional.")
            else:
                status = RequirementStatus.APPLICABLE

        if status is RequirementStatus.UNRESOLVED:
            reasons.extend(dependency_reasons)
        reasons.extend(date_notes)

        result = RequirementEvaluation(
            requirement_id=rule.requirement_id,
            rule_id=rule.rule_id,
            description=rule.description,
            status=status,
            reasons=reasons,
            fact_fields=list(dict.fromkeys(fact_fields)),
            condition_evaluations=condition_evaluations,
            source_ids=rule.source_ids,
            source_sections=rule.source_sections,
            uncertainty_reason=(
                "; ".join(
                    reason
                    for reason in reasons
                    if "missing" in reason.lower() or "cannot" in reason.lower()
                )
                if status is RequirementStatus.UNRESOLVED
                else None
            ),
            human_review_required=(
                rule.human_review_required or status is RequirementStatus.UNRESOLVED
            ),
            required_evidence=rule.required_evidence,
            evidence_requirements=rule.evidence_requirements,
            assessment_date=selected_date,
            assessment_type=assessment_type,
            rule_effective_date=effective_date,
        )
        evaluating.remove(rule.requirement_id)
        cache[rule.requirement_id] = result
        return result

    return [evaluate(rule) for rule in rules]
