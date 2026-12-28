from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from orbix.domain import (
    BusinessFact,
    BusinessProfile,
    CONVERSATION_SOURCE_TYPES,
    FactStatus,
    RequirementEvaluation,
    RequirementStatus,
    SourceKind,
    SourceReference,
    SourceVerificationStatus,
)
from orbix.fact_extraction import fact_values_equivalent, parse_annual_turnover

SYNTHETIC_DEMO_REVIEW_FIELDS = frozenset({
    "business_name",
    "business_constitution",
    "premises_address",
    "premises_count",
    "business_activity",
    "product_description",
    "annual_turnover",
})


class DuplicateTranscriptCandidate(ValueError):
    def __init__(self, field_id: str) -> None:
        super().__init__("This value already exists; review the existing fact instead.")
        self.field_id = field_id


def fact_review_anchor(field_id: str) -> str:
    return f"fact-{field_id.encode('utf-8').hex()}"


class ClarificationIssue(BaseModel):
    issue_id: str = Field(default_factory=lambda: str(uuid4()))
    issue_type: str
    title: str
    description: str
    why_it_matters: str
    related_fact_ids: list[str] = Field(default_factory=list)
    related_requirement_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    recommended_question: str | None = None
    human_intervention_required: bool = True


class ClarificationCase(BaseModel):
    case_id: str = Field(default_factory=lambda: str(uuid4()))
    profile_id: str
    profile_version: int
    status: str = "open"
    title: str
    issue: ClarificationIssue
    draft_request: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MockDraft(BaseModel):
    draft_id: str = Field(default_factory=lambda: str(uuid4()))
    draft_type: str
    profile_id: str
    profile_version: int
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    confirmed_facts: dict[str, object] = Field(default_factory=dict)
    unresolved_facts: list[str] = Field(default_factory=list)
    requirement_findings: list[RequirementEvaluation] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    declaration_placeholders: list[str] = Field(default_factory=list)
    disclaimer: str = "DEMONSTRATION DRAFT — NOT SUBMITTED TO GOVERNMENT."


def prepare_fact_review(
    profile: BusinessProfile,
    field_id: str,
    *,
    confirm: bool,
    reviewer: str = "user",
) -> tuple[BusinessProfile, str, dict[str, Any]]:
    if field_id not in SYNTHETIC_DEMO_REVIEW_FIELDS:
        raise ValueError("Only populated synthetic demo facts can use this review workflow.")
    fact = profile.facts.get(field_id)
    if (
        fact is None
        or fact.value is None
        or fact.source_type != "synthetic_demo"
    ):
        raise ValueError("A populated fact is required for review.")
    if fact.status is FactStatus.CONTRADICTORY or fact.contradicts or fact.pending_transcript \
            or fact.pending_evidence or fact.pending_corrections:
        raise ValueError("Resolve the conflicting fact before confirming or rejecting it.")
    if not reviewer.strip():
        raise ValueError("A reviewer is required.")
    action = "confirmed" if confirm else "rejected"
    facts = dict(profile.facts)
    facts[field_id] = fact.model_copy(update={
        "status": FactStatus.CONFIRMED if confirm else FactStatus.REJECTED,
        "requires_confirmation": not confirm,
        "confirmed_at": datetime.now(timezone.utc) if confirm else None,
        "confirmed_by": reviewer.strip() if confirm else None,
        "recorded_at": datetime.now(timezone.utc),
    })
    return (
        profile.model_copy(update={"facts": facts}),
        f"business_fact_{action}",
        {
            "field_id": field_id,
            "fact_id": fact.fact_id,
            "action": action,
            "reviewer": reviewer.strip(),
            "source_type": fact.source_type,
        },
    )


def prepare_transcript_candidate(
    profile: BusinessProfile, candidate: BusinessFact
) -> tuple[BusinessProfile, str, dict[str, Any]]:
    candidate = BusinessFact.model_validate(candidate.model_dump())
    if (
        candidate.source_type not in CONVERSATION_SOURCE_TYPES
        or candidate.status is not FactStatus.EXTRACTED
        or not candidate.requires_confirmation
        or candidate.value is None
        or (isinstance(candidate.value, str) and not candidate.value.strip())
        or candidate.pending_transcript is not None or candidate.pending_evidence is not None
        or candidate.pending_corrections
        or candidate.contradicts
    ):
        raise ValueError("A populated, unconfirmed transcript candidate is required.")
    old = profile.facts.get(candidate.field_id)
    if old and (old.status is FactStatus.CONTRADICTORY or old.contradicts or old.pending_transcript
                or old.pending_evidence or old.pending_corrections):
        raise ValueError("Resolve the existing fact conflict before adding another candidate.")
    facts = dict(profile.facts)
    if old and old.value is not None and old.status is not FactStatus.REJECTED:
        if fact_values_equivalent(
            candidate.field_id, old.value, candidate.value,
            left_qualifier=old.value_qualifier,
            right_qualifier=candidate.value_qualifier,
        ):
            raise DuplicateTranscriptCandidate(candidate.field_id)
        facts[candidate.field_id] = old.model_copy(update={
            "status": FactStatus.CONTRADICTORY,
            "requires_confirmation": True,
            "pending_transcript": candidate,
            "recorded_at": datetime.now(timezone.utc),
        })
        event_type = "transcript_fact_conflict_detected"
    else:
        facts[candidate.field_id] = candidate.model_copy(update={
            "fact_id": old.fact_id if old else candidate.fact_id,
        })
        event_type = "transcript_fact_candidate_added"
    return (
        profile.model_copy(update={"facts": facts}),
        event_type,
        {"field_id": candidate.field_id, "candidate_id": candidate.fact_id,
         "value_qualifier": candidate.value_qualifier},
    )


def prepare_candidate_review(
    profile: BusinessProfile, field_id: str, *, reviewer: str = "user", confirm: bool = True
) -> tuple[BusinessProfile, str, dict[str, Any]]:
    if type(confirm) is not bool:
        raise ValueError("An explicit review decision is required.")
    fact = profile.facts.get(field_id)
    if (
        fact is None or fact.status is not FactStatus.EXTRACTED
        or fact.value is None or (isinstance(fact.value, str) and not fact.value.strip())
        or fact.source_type == "synthetic_demo"
        or fact.contradicts or fact.pending_transcript or fact.pending_evidence or fact.pending_corrections
    ):
        raise ValueError("Only a populated, unambiguous extracted candidate can be reviewed.")
    if not reviewer.strip():
        raise ValueError("A reviewer is required.")
    value = fact.value
    if confirm and field_id == "annual_turnover":
        value = parse_annual_turnover(value)
    action = "confirmed" if confirm else "rejected"
    facts = dict(profile.facts)
    facts[field_id] = fact.model_copy(update={
        "value": value,
        "status": FactStatus.CONFIRMED if confirm else FactStatus.REJECTED,
        "requires_confirmation": not confirm,
        "confirmed_at": datetime.now(timezone.utc) if confirm else None,
        "confirmed_by": reviewer.strip() if confirm else None,
        "recorded_at": datetime.now(timezone.utc),
    })
    updates: dict[str, Any] = {"facts": facts}
    if confirm and field_id == "business_name" and isinstance(fact.value, str):
        updates["business_name"] = fact.value
    return (
        profile.model_copy(update=updates),
        f"business_fact_{action}",
        {"field_id": field_id, "fact_id": fact.fact_id, "action": action,
         "reviewer": reviewer.strip(), "source_type": fact.source_type,
         "value_qualifier": fact.value_qualifier},
    )


def resolve_transcript_conflict(
    profile: BusinessProfile, field_id: str, *, choose_candidate: bool, reviewer: str = "user"
) -> tuple[BusinessProfile, str, dict[str, Any]]:
    if not isinstance(choose_candidate, bool):
        raise ValueError("Explicitly select the existing value or the transcript candidate.")
    fact = profile.facts.get(field_id)
    if (
        fact is None or fact.status is not FactStatus.CONTRADICTORY
        or fact.pending_transcript is None or fact.contradicts or fact.pending_corrections
    ):
        raise ValueError("No reviewable transcript conflict exists for this fact.")
    if not reviewer.strip():
        raise ValueError("A reviewer is required.")
    candidate = fact.pending_transcript
    chosen = candidate if choose_candidate else fact
    if chosen.value is None or (isinstance(chosen.value, str) and not chosen.value.strip()):
        raise ValueError("The selected transcript value is no longer available for review.")
    if choose_candidate and fact.value_qualifier == "approximate" \
            and chosen.value_qualifier != "approximate":
        raise ValueError("Select the original approximation, then review the exact turnover separately.")
    value = chosen.value
    if field_id == "annual_turnover":
        value = parse_annual_turnover(value)
    facts = dict(profile.facts)
    facts[field_id] = chosen.model_copy(update={
        "fact_id": fact.fact_id,
        "value": value,
        "status": FactStatus.CONFIRMED,
        "requires_confirmation": False,
        "pending_transcript": None,
        "confirmed_at": datetime.now(timezone.utc),
        "confirmed_by": reviewer.strip(),
        "recorded_at": datetime.now(timezone.utc),
    })
    updates: dict[str, Any] = {"facts": facts}
    if field_id == "business_name" and isinstance(chosen.value, str):
        updates["business_name"] = chosen.value
    return (
        profile.model_copy(update=updates),
        "transcript_fact_conflict_resolved",
        {"field_id": field_id, "fact_id": fact.fact_id, "candidate_id": candidate.fact_id,
         "action": "candidate_confirmed" if choose_candidate else "existing_confirmed",
         "reviewer": reviewer.strip(), "value_qualifier": chosen.value_qualifier},
    )


def build_clarification_issues(
    profile: BusinessProfile,
    evaluations: list[RequirementEvaluation],
    sources: list[SourceReference],
) -> list[ClarificationIssue]:
    issues: list[ClarificationIssue] = []
    unresolved_evaluations = [
        item for item in evaluations if item.status is RequirementStatus.UNRESOLVED
    ]
    def actual_field(field_id: str) -> str:
        if field_id in {"schedule_1_matches", "schedule_1_no_central_match"}:
            return "schedule_1_screen"
        return field_id

    active_fields = {
        actual_field(field_id)
        for item in unresolved_evaluations
        for field_id in item.fact_fields
        if not profile.confirmed_value(field_id)[0]
    }
    all_fields = set(profile.facts) | active_fields
    if "schedule_1_screen" in all_fields:
        all_fields.discard("schedule_1_criteria")
    for field_id in sorted(all_fields, key=lambda value: (value not in active_fields, value)):
        fact = profile.facts.get(field_id)
        if field_id not in active_fields and profile.confirmed_value(field_id)[0]:
            continue
        status = fact.status if fact else FactStatus.MISSING
        if fact and (fact.contradicts or fact.pending_transcript or fact.pending_evidence or fact.pending_corrections):
            status = FactStatus.CONTRADICTORY
        issue_type = {
            FactStatus.CONFIRMED: "fact_confirmation",
            FactStatus.EXTRACTED: "fact_confirmation",
            FactStatus.MISSING: "missing_fact",
            FactStatus.AMBIGUOUS: "ambiguous_fact",
            FactStatus.CONTRADICTORY: "conflicting_fact",
            FactStatus.REJECTED: "rejected_fact",
        }[status]
        question = {
            "annual_turnover": (
                "Please confirm the annual turnover relevant to this food business and the period it covers."
            ),
            "application_context": (
                "Is this a new licence/registration application or an existing FBO? The revised turnover bands apply to new applications on or after 2026-04-01; the FAQ does not give existing FBOs a migration deadline."
            ),
            "application_date": (
                "Please provide the intended new-application date in YYYY-MM-DD format."
            ),
            "kind_of_business": (
                "Please confirm the exact FoSCoS manufacturer kind of business after reviewing the operation and product; do not infer it from the synthetic product description."
            ),
            "schedule_1_screen": (
                "Assess each Schedule 1 item against the cited regulation, record supporting evidence or rationale, and confirm the assessment."
            ),
            "production_capacity": (
                "Please provide the production capacity and its unit, or confirm that it is unknown."
            ),
            "product_category": (
                "Please provide the exact product name and description; ingredients and composition; "
                "manufacturing and processing method; intended use and product presentation; and any "
                "other information necessary for classification. Identify any unknown details rather "
                "than estimating them, and request guidance on the appropriate FSSAI food-category "
                "classification. ORBIX has not assigned a food category."
            ),
            "existing_fssai_status": (
                "Please confirm whether the business has an existing FSSAI registration or licence."
            ),
        }.get(field_id, f"Please review and confirm the business fact '{field_id}'.")
        description = f"Fact '{field_id}' is {status.value} and cannot yet support a regulatory conclusion."
        if (
            field_id == "annual_turnover" and fact
            and fact.value_qualifier == "approximate"
            and status is not FactStatus.CONTRADICTORY
        ):
            description = (
                "The provided annual turnover is approximate and cannot support a regulatory conclusion."
            )
            question = (
                "Please provide the exact annual turnover and the period it covers before it is used "
                "in the regulatory assessment."
            )
        if field_id == "schedule_1_screen":
            unresolved = profile.schedule_1_unresolved()
            description += f" Unresolved criteria: {', '.join(unresolved) or 'screen confirmation required'}."
        related = [
            item for item in unresolved_evaluations
            if any(actual_field(name) == field_id for name in item.fact_fields)
        ]
        why_it_matters = (
            "Unconfirmed, missing, ambiguous, contradictory, or rejected information must not be treated as true or false."
        )
        if field_id == "product_category":
            why_it_matters = (
                "The synthetic product description alone does not establish a food category. "
                "Product details are needed for human review; ORBIX has not assigned an FSSAI "
                "category or determined a licensing pathway."
            )
        issues.append(
            ClarificationIssue(
                issue_type=issue_type,
                title=f"Review business fact: {field_id}",
                description=description,
                why_it_matters=why_it_matters,
                related_fact_ids=[fact.fact_id] if fact else [field_id],
                related_requirement_ids=[item.requirement_id for item in related],
                source_ids=list(dict.fromkeys(source for item in related for source in item.source_ids)),
                evidence_ids=fact.evidence_ids if fact else [],
                recommended_question=question,
            )
        )

    relevant_source_ids = {
        source_id for item in unresolved_evaluations for source_id in item.source_ids
    }
    unverified_ids = {
        source.source_id for source in sources
        if source.verification_status is not SourceVerificationStatus.VERIFIED
        and source.source_id in relevant_source_ids
    }
    conflict_issues: dict[str, ClarificationIssue] = {}
    for evaluation in unresolved_evaluations:
        for conflict in evaluation.source_conflicts:
            key = conflict.model_dump_json()
            if key in conflict_issues:
                conflict_issues[key].related_requirement_ids.append(evaluation.requirement_id)
                continue
            claim_descriptions = [
                f"{claim.source_id} (SYNTHETIC DEMO ONLY): "
                f"'{conflict.field_id}' must equal {claim.value!r}"
                for claim in conflict.claims
            ]
            issue = ClarificationIssue(
                issue_type="source_conflict",
                title=f"Conflicting source claims: {conflict.requirement_id}",
                description=f"{'; '.join(claim_descriptions)}. {conflict.reason}",
                why_it_matters=(
                    "Neither synthetic claim is selected. Human review is required; "
                    "these are not regulatory sources."
                ),
                related_fact_ids=[conflict.field_id],
                related_requirement_ids=[evaluation.requirement_id],
                source_ids=[claim.source_id for claim in conflict.claims],
                recommended_question=(
                    "Please provide authoritative clarification of this disagreement "
                    "and identify the appropriate evidence for the affected requirement."
                ),
            )
            conflict_issues[key] = issue
            issues.append(issue)
    for evaluation in unresolved_evaluations:
        has_fact_issue = any(actual_field(field) in active_fields for field in evaluation.fact_fields)
        has_source_issue = any(source_id in unverified_ids for source_id in evaluation.source_ids)
        other_reasons = [
            reason for reason in evaluation.reasons
            if "missing or not confirmed" not in reason
            and "No effective date is recorded" not in reason
            and "supporting sources are missing, unverified" not in reason
            and not reason.startswith("Conflicting source claims:")
            and not (
                evaluation.source_conflicts
                and "cannot be determined until the source conflict affecting" in reason
            )
        ]
        if other_reasons or not (has_fact_issue or has_source_issue or evaluation.source_conflicts):
            issues.append(
                ClarificationIssue(
                    issue_type="unresolved_requirement",
                    title=f"Unresolved requirement: {evaluation.requirement_id}",
                    description="; ".join(evaluation.reasons) or "The requirement cannot be determined.",
                    why_it_matters="A missing fact, unverified source, or unresolved dependency prevents a supported conclusion.",
                    related_fact_ids=evaluation.fact_fields,
                    related_requirement_ids=[evaluation.requirement_id],
                    source_ids=evaluation.source_ids,
                    recommended_question="Review the cited source and provide or confirm the missing information.",
                )
            )

    for source in sources:
        if source.source_id not in unverified_ids:
            continue
        issues.append(
            ClarificationIssue(
                issue_type="source_review",
                title=f"Source requires review: {source.title}",
                description=source.verification_notes or f"Source status is {source.verification_status.value}.",
                why_it_matters="Only verified official material may support an actual regulatory conclusion.",
                source_ids=[source.source_id],
                related_requirement_ids=[
                    item.requirement_id for item in unresolved_evaluations
                    if source.source_id in item.source_ids
                ],
                recommended_question="Review the source content, current version, and relevant provision.",
            )
        )
    return issues


def build_mock_draft(
    profile: BusinessProfile,
    evaluations: list[RequirementEvaluation],
    evidence_ids: list[str],
    sources: list[SourceReference],
    draft_type: str = "clarification",
    issue: ClarificationIssue | None = None,
) -> MockDraft:
    screen_fact = profile.facts.get("schedule_1_screen")
    screen_incomplete = bool(
        screen_fact
        and screen_fact.value is not None
        and profile.schedule_1_unresolved()
    )
    confirmed = {
        field_id: fact.value
        for field_id, fact in profile.facts.items()
        if profile.confirmed_value(field_id)[0]
        and not (field_id == "schedule_1_screen" and screen_incomplete)
    }
    if issue is None:
        relevant_evaluations = evaluations
        unresolved_fields = {
            field_id
            for field_id in profile.facts
            if not profile.confirmed_value(field_id)[0]
        }
        unresolved_fields.update(
            _canonical_fact_field(field_id)
            for item in evaluations
            if item.status is RequirementStatus.UNRESOLVED
            for field_id in item.fact_fields
            if not profile.confirmed_value(field_id)[0]
        )
        relevant_evidence_ids = evidence_ids
    else:
        related_fields = {
            _canonical_fact_field(field_id)
            for field_id in issue.related_fact_ids
            if field_id in profile.facts
        }
        related_fields.update(
            field_id
            for field_id, fact in profile.facts.items()
            if fact.fact_id in issue.related_fact_ids
        )
        related_requirement_ids = set(issue.related_requirement_ids)
        relevant_evaluations = [
            item for item in evaluations
            if item.requirement_id in related_requirement_ids
        ]
        related_fields.update(
            _canonical_fact_field(field_id)
            for item in relevant_evaluations
            for field_id in item.fact_fields
        )
        if "product_category" in related_fields:
            related_fields.add("manufacturing_process")
        unresolved_fields = {
            field_id
            for field_id in related_fields
            if not profile.confirmed_value(field_id)[0]
        }
        if issue.issue_type == "source_conflict":
            disputed_fields = {
                conflict.field_id
                for item in relevant_evaluations
                for conflict in item.source_conflicts
                if {claim.source_id for claim in conflict.claims} == set(issue.source_ids)
            }
            unresolved_fields.update(disputed_fields)
            for field_id in disputed_fields:
                confirmed.pop(field_id, None)
        issue_evidence_ids = set(issue.evidence_ids)
        relevant_evidence_ids = [
            evidence_id for evidence_id in evidence_ids
            if evidence_id in issue_evidence_ids
        ]
    unresolved = sorted(unresolved_fields)
    cited_source_ids = list(
        dict.fromkeys(
            [
                *(issue.source_ids if issue is not None else []),
                *(
                    source_id
                    for evaluation in relevant_evaluations
                    for source_id in evaluation.source_ids
                ),
            ]
        )
    )
    return MockDraft(
        draft_type=draft_type,
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        confirmed_facts=confirmed,
        unresolved_facts=unresolved,
        requirement_findings=relevant_evaluations,
        evidence_ids=relevant_evidence_ids,
        source_ids=cited_source_ids,
        declaration_placeholders=[
            "User review and signature, if required by the receiving authority.",
            "Additional facts and declarations requested by the user or authority.",
        ],
    )


def _canonical_fact_field(field_id: str) -> str:
    if field_id in {"schedule_1_matches", "schedule_1_no_central_match"}:
        return "schedule_1_screen"
    return field_id


def format_inr(value: int | float) -> str:
    amount = Decimal(str(value))
    if not amount.is_finite():
        return str(value)
    absolute = abs(amount)
    whole = int(absolute)
    digits = str(whole)
    if len(digits) > 3:
        groups = [digits[-3:]]
        prefix = digits[:-3]
        while prefix:
            groups.append(prefix[-2:])
            prefix = prefix[:-2]
        formatted = ",".join(reversed(groups))
    else:
        formatted = digits
    decimal_part = format(absolute, "f").partition(".")[2].rstrip("0")
    if decimal_part:
        formatted = f"{formatted}.{decimal_part}"
    if amount < 0:
        formatted = f"-{formatted}"
    result = f"₹{formatted}"
    if absolute >= Decimal("10000000"):
        crore_value = format((absolute / Decimal("10000000")).normalize(), "f")
        result += f" (₹{crore_value} crore)"
    return result


def _display_fact_value(field_id: str, value: object) -> str:
    if (
        field_id == "annual_turnover"
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    ):
        return format_inr(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _fact_label(field_id: str) -> str:
    labels = {
        "annual_turnover": "Annual turnover",
        "business_activity": "Business activity",
        "business_constitution": "Business constitution",
        "business_name": "Business name",
        "manufacturing_process": "Manufacturing and processing method",
        "premises_address": "Premises address",
        "product_category": "Product category",
        "product_description": "Product description",
        "schedule_1_screen": "Schedule 1 screen",
    }
    return labels.get(field_id, field_id.replace("_", " ").capitalize())


def _render_unresolved_fact(profile: BusinessProfile, field_id: str) -> str:
    fact = profile.facts.get(field_id)
    if fact is None or fact.value is None:
        return f"{_fact_label(field_id)}: unknown (not provided)"
    confirmed, value = profile.confirmed_value(field_id)
    if confirmed:
        return f"{_fact_label(field_id)}: {_display_fact_value(field_id, value)}"
    return (
        f"{_fact_label(field_id)}: {_display_fact_value(field_id, fact.value)} "
        f"(unconfirmed; status {fact.status.value}, not relied upon)"
    )


def render_mock_clarification_request(
    profile: BusinessProfile,
    draft: MockDraft,
    issue: ClarificationIssue,
    sources: list[SourceReference],
) -> str:
    lines = [
        "DEMONSTRATION DRAFT — NOT SUBMITTED TO GOVERNMENT.",
        "To: Appropriate authority (contact channel not established).",
        f"Subject: Request for clarification regarding {issue.title}.",
        "No authority contact, legal conclusion, or regulatory determination is inferred.",
        "",
        "Issue context:",
        issue.description,
        issue.why_it_matters,
        "",
        "Question:",
        issue.recommended_question
        or "Please review the issue and provide the missing information or clarification.",
        "",
        "Confirmed business context:",
    ]
    if any(
        profile.facts.get(field_id)
        and profile.facts[field_id].source_type == "synthetic_demo"
        for field_id in draft.confirmed_facts
    ):
        lines.append(
            "Synthetic demonstration inputs are user-confirmed for this scenario only; "
            "they are not authenticated real-world facts."
        )
    if draft.confirmed_facts:
        for field_id, value in draft.confirmed_facts.items():
            fact = profile.facts.get(field_id)
            provenance = f"provenance: {fact.source_type}" if fact else "provenance: unavailable"
            if fact and fact.source_reference:
                provenance += f"; source: {fact.source_reference}"
            lines.append(
                f"- {_fact_label(field_id)}: {_display_fact_value(field_id, value)} "
                f"[{provenance}]"
            )
    else:
        lines.append("None confirmed.")

    lines.extend(["", "Relevant unresolved information:"])
    if draft.unresolved_facts:
        disputed_fields = {
            conflict.field_id
            for item in draft.requirement_findings
            for conflict in item.source_conflicts
        } if issue.issue_type == "source_conflict" else set()
        for field_id in draft.unresolved_facts:
            if field_id in disputed_fields:
                lines.append(
                    f"- {_fact_label(field_id)}: unresolved due to source conflict; "
                    "the profile value is not used for this finding."
                )
            else:
                lines.append(f"- {_render_unresolved_fact(profile, field_id)}")
    else:
        lines.append("None identified for this issue.")

    lines.extend([
        "",
        "Related configured requirement findings (for human review only):",
    ])
    if draft.requirement_findings:
        for finding in draft.requirement_findings:
            lines.append(
                f"- {finding.requirement_id} ({finding.status.value}): {finding.description}"
            )
    else:
        lines.append("No requirement findings are directly linked to this issue.")

    source_by_id = {source.source_id: source for source in sources}
    lines.extend(["", "Relevant source references for human review:"])
    if draft.source_ids:
        for source_id in draft.source_ids:
            source = source_by_id.get(source_id)
            if source is None:
                lines.append(
                    f"- {source_id}: catalog reference unavailable; not relied upon as authority."
                )
                continue
            if source.source_kind is SourceKind.SYNTHETIC:
                reference = (
                    f"- {source.title} ({source.source_id}); SYNTHETIC DEMO ONLY, "
                    f"fixture status: {source.verification_status.value} "
                    "(not regulatory verification)"
                )
            else:
                reference = (
                    f"- {source.title} ({source.source_id}; verification status: "
                    f"{source.verification_status.value})"
                )
            if source.relevant_section:
                reference += f"; relevant section: {source.relevant_section}"
            if source.source_kind is SourceKind.SYNTHETIC and source.document_reference:
                reference += f"; fixture reference: {source.document_reference}"
            if source.official_url:
                reference += f"; URL: {source.official_url}"
            if (source.verification_status is not SourceVerificationStatus.VERIFIED
                    or source.source_kind is SourceKind.SYNTHETIC):
                reference += "; not relied upon as authority."
            lines.append(reference)
    else:
        lines.append(
            "No source references are directly linked to this issue; pending or unrelated "
            "materials are not used as authority."
        )
    lines.extend([
        "",
        "This draft requests human clarification only. No product details have been invented, "
        "and ORBIX has not assigned an FSSAI food category.",
    ])
    return "\n".join(lines)
