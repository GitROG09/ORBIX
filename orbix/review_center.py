from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from orbix.domain import BusinessFact, BusinessProfile, EvidenceStatus, FactStatus
from orbix.evidence import EvidenceRecord
from orbix.workflows import ClarificationIssue


@dataclass(frozen=True)
class ReviewSummary:
    facts: tuple[BusinessFact, ...]
    documents: tuple[EvidenceRecord, ...]
    clarifications: tuple[ClarificationIssue, ...]
    information_waiting: int
    documents_waiting: int
    completed_reviews: int
    needs_attention: int


def recent_correction_decisions(profile_id: str, events: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    return tuple(
        event for event in events
        if event["profile_id"] == profile_id
        and event["event_type"] in {"turnover_correction_resolved", "fact_correction_resolved"}
    )


def group_review_facts(facts: tuple[BusinessFact, ...]) -> dict[str, list[BusinessFact]]:
    groups: dict[str, list[BusinessFact]] = {
        "Business details": [], "Location and premises": [],
        "Business activities": [], "Products and turnover": [],
    }
    fields = {
        "Location and premises": {"operating_location", "premises_address", "premises_count",
                                  "premises_possession_evidence", "layout_plan_availability"},
        "Business activities": {"business_activity", "kind_of_business", "manufacturing_process",
                                "production_capacity", "machinery_list_availability"},
        "Products and turnover": {"product_description", "product_category", "annual_turnover"},
    }
    for fact in facts:
        group = next((name for name, ids in fields.items() if fact.field_id in ids), "Business details")
        groups[group].append(fact)
    return groups


def review_summary(
    profile: BusinessProfile,
    documents: list[EvidenceRecord],
    issues: list[ClarificationIssue],
) -> ReviewSummary:
    facts = tuple(
        fact for field_id, fact in profile.facts.items()
        if field_id != "schedule_1_screen"
        and (fact.status is not FactStatus.REJECTED or fact.pending_corrections)
        and (fact.value is not None or fact.pending_transcript or fact.pending_evidence
             or fact.pending_corrections or fact.contradicts)
        and not profile.confirmed_value(field_id)[0]
    )
    own_documents = tuple(record for record in documents if record.profile_id == profile.profile_id)
    waiting = tuple(
        record for record in own_documents
        if record.status not in {EvidenceStatus.CONFIRMED, EvidenceStatus.REJECTED}
    )
    displayed_ids = {fact.fact_id for fact in facts}
    clarifications = tuple(
        issue for issue in issues
        if not (
            issue.issue_type in {"fact_confirmation", "ambiguous_fact", "conflicting_fact"}
            and displayed_ids.intersection(issue.related_fact_ids)
        )
    )
    completed = sum(
        fact.status in {FactStatus.CONFIRMED, FactStatus.REJECTED}
        and not (fact.pending_transcript or fact.pending_evidence or fact.pending_corrections or fact.contradicts)
        for fact in profile.facts.values()
        if fact.value is not None and fact.field_id != "schedule_1_screen"
    ) + sum(record.status in {EvidenceStatus.CONFIRMED, EvidenceStatus.REJECTED} for record in own_documents)
    return ReviewSummary(
        facts=facts,
        documents=own_documents,
        clarifications=clarifications,
        information_waiting=len(facts),
        documents_waiting=len(waiting),
        completed_reviews=completed,
        needs_attention=len(facts) + len(waiting) + len(clarifications) + len(profile.pending_correction_intents),
    )
