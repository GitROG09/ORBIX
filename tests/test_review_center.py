from orbix.domain import BusinessFact, BusinessProfile, EvidenceStatus, FactStatus, PendingCorrection
from orbix.evidence import EvidenceRecord
from orbix.workflows import ClarificationIssue


def test_review_summary_counts_unique_actions_and_current_profile():
    from orbix.review_center import review_summary

    pending = BusinessFact(
        field_id="annual_turnover", value=100, status=FactStatus.EXTRACTED,
        requires_confirmation=True, source_type="browser_speech_transcript",
    )
    confirmed = BusinessFact(field_id="business_name", value="A", status=FactStatus.CONFIRMED)
    profile = BusinessProfile(profile_id="p", facts={
        "annual_turnover": pending, "business_name": confirmed,
    })
    def document(identifier, profile_id, status):
        return EvidenceRecord(
            evidence_id=identifier, profile_id=profile_id, profile_version=1,
            display_name=identifier, storage_key=identifier, media_type="application/pdf",
            file_extension=".pdf", sha256="a" * 64, size_bytes=1, status=status,
        )
    documents = [
        document("pending", "p", EvidenceStatus.AWAITING_REVIEW),
        document("reviewed", "p", EvidenceStatus.CONFIRMED),
        document("other", "other", EvidenceStatus.AWAITING_REVIEW),
    ]
    issues = [
        ClarificationIssue(issue_type="fact_confirmation", title="Turnover",
                           description="Review", why_it_matters="Review",
                           related_fact_ids=[pending.fact_id]),
        ClarificationIssue(issue_type="missing_fact", title="Address",
                           description="Missing", why_it_matters="Needed"),
    ]
    summary = review_summary(profile, documents, issues)
    assert summary.information_waiting == 1
    assert summary.documents_waiting == 1
    assert summary.completed_reviews == 2
    assert summary.needs_attention == 3
    assert [issue.title for issue in summary.clarifications] == ["Address"]


def test_review_summary_keeps_correction_on_rejected_fact_visible():
    from orbix.review_center import review_summary

    pending = BusinessFact(
        field_id="annual_turnover", value=100, status=FactStatus.REJECTED,
        pending_corrections=[PendingCorrection(
            field_id="annual_turnover", channel="conversation", session_id="s",
            message_id="m", value=200, qualifier="exact",
        )],
    )
    profile = BusinessProfile(profile_id="p", facts={"annual_turnover": pending})
    summary = review_summary(profile, [], [])
    assert summary.facts == (pending,)
    assert summary.information_waiting == 1
    assert summary.completed_reviews == 0


def test_group_review_facts_preserves_each_record_and_groups_related_fields():
    from orbix.review_center import group_review_facts

    facts = tuple(BusinessFact(field_id=field, value="example", status=FactStatus.EXTRACTED)
                  for field in ("business_name", "premises_address", "business_activity",
                                "product_description", "other_field"))
    groups = group_review_facts(facts)
    assert [fact.field_id for fact in groups["Business details"]] == ["business_name", "other_field"]
    assert [fact.field_id for fact in groups["Location and premises"]] == ["premises_address"]
    assert [fact.field_id for fact in groups["Business activities"]] == ["business_activity"]
    assert [fact.field_id for fact in groups["Products and turnover"]] == ["product_description"]
    assert sum(map(len, groups.values())) == len(facts)


def test_recent_correction_decisions_are_scoped_to_profile():
    from orbix.review_center import recent_correction_decisions

    events = [
        {"profile_id": "p", "event_type": "turnover_correction_resolved"},
        {"profile_id": "other", "event_type": "turnover_correction_resolved"},
        {"profile_id": "p", "event_type": "fact_correction_resolved"},
        {"profile_id": "p", "event_type": "turnover_correction_pending"},
    ]
    assert recent_correction_decisions("p", events) == (events[0], events[2])
