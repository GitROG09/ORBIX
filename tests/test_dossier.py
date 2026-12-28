from datetime import timedelta

from orbix.catalog import load_catalog, load_demo_profile
from orbix.domain import (
    AssessmentType,
    BusinessFact,
    BusinessProfile,
    ConditionOperator,
    EvidenceApplicability,
    FactStatus,
    RegulatoryRule,
    RequirementStatus,
    RuleCondition,
    SourceReference,
    SourceVerificationStatus,
    current_assessment_date,
)
from orbix.dossier import build_dossier


def test_confirmation_required_fact_is_reported_as_unconfirmed():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-1": BusinessFact(
                field_id="fact-1",
                value=True,
                status=FactStatus.CONFIRMED,
                requires_confirmation=True,
            )
        },
    )

    dossier = build_dossier(profile, [], [])

    assert dossier.missing_or_unconfirmed_facts == ["fact-1"]


def test_empty_catalogue_produces_no_requirement_findings():
    dossier = build_dossier(BusinessProfile(profile_id="test"), [], [])

    assert dossier.requirements == []
    assert dossier.assessment_date == current_assessment_date()
    assert dossier.assessment_type is AssessmentType.CURRENT
    assert dossier.limitations


def test_dossier_and_export_exclude_other_profiles_audit_events():
    from orbix.exports import dossier_json_bytes

    events = [
        {"profile_id": "food", "event_type": "food_review"},
        {"profile_id": "textile", "event_type": "textile_review"},
        {"event_type": "unattributed"},
    ]
    dossier = build_dossier(BusinessProfile(profile_id="food"), [], [], audit_history=events)
    assert dossier.audit_history == [events[0]]
    exported = dossier_json_bytes(dossier)
    assert b"food_review" in exported
    assert b"textile_review" not in exported
    assert b"unattributed" not in exported


def test_populated_catalogue_produces_source_linked_findings():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-1": BusinessFact(
                field_id="fact-1",
                value=True,
                status=FactStatus.CONFIRMED,
            )
        },
    )
    source = SourceReference(
        source_id="source-1",
        title="Verified test source",
        document_reference="task-pack.pdf",
        verification_status=SourceVerificationStatus.VERIFIED,
    )
    rule = RegulatoryRule(
        rule_id="rule-1",
        requirement_id="requirement-1",
        description="Test requirement",
        conditions=[
            RuleCondition(
                field_id="fact-1",
                operator=ConditionOperator.EQ,
                value=True,
            )
        ],
        source_ids=["source-1"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )

    dossier = build_dossier(profile, [rule], [source])

    assert len(dossier.requirements) == 1
    assert dossier.requirements[0].status is RequirementStatus.APPLICABLE
    assert dossier.requirements[0].source_ids == ["source-1"]


def test_dossier_records_future_assessment_and_warning_without_mutating_profile():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-1": BusinessFact(
                field_id="fact-1",
                value=True,
                status=FactStatus.CONFIRMED,
            )
        },
    )
    original_profile = profile.model_dump(mode="json")
    future_date = current_assessment_date() + timedelta(days=30)

    dossier = build_dossier(
        profile,
        [],
        [],
        assessment_date=future_date,
    )

    assert dossier.assessment_date == future_date
    assert dossier.assessment_type is AssessmentType.FUTURE_SIMULATION
    assert dossier.assessment_warning is not None
    assert "does not predict future legislation" in dossier.assessment_warning
    assert profile.model_dump(mode="json") == original_profile


def _confirmed_fact(field_id, value):
    return BusinessFact(
        field_id=field_id,
        value=value,
        status=FactStatus.CONFIRMED,
    )


def test_unresolved_licence_path_does_not_make_documents_mandatory():
    rules, sources = load_catalog()
    dossier = build_dossier(load_demo_profile(), rules, sources)

    checklist = {
        item.evidence_id: item
        for item in dossier.document_checklist
    }

    assert checklist["fssai-license-form-b"].applicability is EvidenceApplicability.UNRESOLVED
    assert (
        checklist["fssai-license-form-b"].source_applicability
        is EvidenceApplicability.REQUIRED
    )
    assert checklist["water-ingredient-analysis"].applicability is EvidenceApplicability.UNRESOLVED
    assert dossier.missing_documents == []


def test_conditional_document_checklist_preserves_required_conditional_and_optional_types():
    rules, sources = load_catalog()
    profile = BusinessProfile(
        profile_id="confirmed-application-context",
        facts={
            "application_context": _confirmed_fact("application_context", "new_application"),
            "application_date": _confirmed_fact("application_date", "2026-04-01"),
            "kind_of_business": _confirmed_fact("kind_of_business", "general_manufacturing"),
            "schedule_1_criteria": _confirmed_fact("schedule_1_criteria", []),
            "schedule_1_screen": _confirmed_fact("schedule_1_screen", {
                code: {"state": "not_applicable", "reviewed_by": "reviewer", "support": "Reviewed"}
                for code in ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
            }),
            "annual_turnover": _confirmed_fact("annual_turnover", 10_000_000),
        },
    )

    dossier = build_dossier(
        profile,
        rules,
        sources,
        assessment_date="2026-12-21",
    )
    checklist = {
        item.evidence_id: item
        for item in dossier.document_checklist
    }

    assert checklist["fssai-license-form-b"].applicability is EvidenceApplicability.CONDITIONAL
    assert (
        checklist["fssai-license-form-b"].source_applicability
        is EvidenceApplicability.REQUIRED
    )
    assert checklist["water-ingredient-analysis"].applicability is EvidenceApplicability.CONDITIONAL
    assert checklist["food-safety-management-plan"].applicability is EvidenceApplicability.OPTIONAL
    assert checklist["business-constitution-document"].applicability is EvidenceApplicability.UNRESOLVED
    assert checklist["fssai-license-form-b"].source_sections[
        "FSSAI-LR-CONSOLIDATED-2026-12-04"
    ].endswith("p. 18. Renewal/transfer material on p. 19 is excluded.")
    assert dossier.missing_documents == []
    assert dossier.pathway_status.startswith("Candidate only")


def test_confirmed_legacy_required_evidence_remains_a_missing_document():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-1": _confirmed_fact("fact-1", True),
        },
    )
    source = SourceReference(
        source_id="source-1",
        title="Verified test source",
        document_reference="task-pack.pdf",
        verification_status=SourceVerificationStatus.VERIFIED,
    )
    rule = RegulatoryRule(
        rule_id="rule-1",
        requirement_id="requirement-1",
        description="Test requirement",
        conditions=[
            RuleCondition(
                field_id="fact-1",
                operator=ConditionOperator.EQ,
                value=True,
            )
        ],
        source_ids=["source-1"],
        required_evidence=["signed declaration"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )

    dossier = build_dossier(profile, [rule], [source])

    assert dossier.missing_documents == ["signed declaration"]
    assert dossier.document_checklist[0].applicability is EvidenceApplicability.REQUIRED
    assert dossier.document_checklist[0].missing

    malformed_legacy_link = {
        "profile_id": "test", "evidence_id": "file1", "status": "confirmed",
        "review_note": "reviewed", "linked_checklist_ids": ["legacy:signed declaration"],
        "linked_requirement_ids": ["legacy:signed declaration"],
    }
    item = build_dossier(profile, [rule], [source], evidence_records=[malformed_legacy_link]).document_checklist[0]
    assert item.evidence_status == "missing"
    assert item.evidence_links == []


def test_dossier_matches_only_reviewed_evidence_by_stable_checklist_id():
    profile = BusinessProfile(profile_id="test", facts={"fact-1": _confirmed_fact("fact-1", True)})
    source = SourceReference(source_id="s", title="source", document_reference="source", verification_status="verified")
    rule = RegulatoryRule(
        rule_id="r", requirement_id="req", description="requirement",
        conditions=[RuleCondition(field_id="fact-1", operator="eq", value=True)],
        source_ids=["s"], verification_status="verified",
        evidence_requirements=[{"evidence_id": "doc-id", "description": "form.pdf", "applicability": "required"}],
    )
    def item(records):
        return build_dossier(profile, [rule], [source], evidence_records=records).document_checklist[0]

    unrelated = {"profile_id": "test", "evidence_id": "file1", "display_name": "form.pdf", "status": "confirmed", "review_note": "reviewed"}
    assert item([unrelated]).evidence_status == "missing"
    linked = {**unrelated, "display_name": "unrelated.pdf", "linked_checklist_ids": ["doc-id"]}
    assert item([{**linked, "status": "awaiting_review"}]).evidence_status == "pending_review"
    assert item([{**linked, "status": "rejected"}]).evidence_status == "rejected"
    assert item([{**linked, "status": "unreadable"}]).evidence_status == "unreadable"
    assert item([{**linked, "review_note": None}]).evidence_status == "pending_review"
    assert item([{**linked, "review_note": 1}]).evidence_status == "pending_review"
    assert item([{**unrelated, "linked_checklist_ids": "prefix-doc-id-suffix"}]).evidence_status == "missing"
    assert item([{**unrelated, "linked_checklist_ids": ["unknown-id", " doc-id"],
                  "linked_requirement_ids": ["unknown-id", "doc-id "]}]).evidence_status == "missing"
    result = item([linked])
    assert result.evidence_status == "confirmed"
    assert result.link_provenance == ["checklist_id"]
    assert not result.missing
    assert item([{**linked, "profile_id": "other"}]).evidence_status == "missing"
    legacy = {**unrelated, "linked_requirement_ids": ["doc-id"]}
    assert item([legacy]).link_provenance == ["legacy_requirement_id"]
    pending = build_dossier(profile, [rule], [source], evidence_records=[{**linked, "status": "uploaded"}])
    assert pending.pending_documents == ["form.pdf"]
    assert pending.missing_documents == []
    missing = build_dossier(profile, [rule], [source], evidence_records=[unrelated])
    assert missing.missing_documents == ["form.pdf"]
    assert missing.pending_documents == []


def test_legacy_fact_link_requires_exact_fact_identifier_and_is_marked():
    profile = BusinessProfile(profile_id="test", facts={
        "doc-id": _confirmed_fact("doc-id", True),
        "trigger": _confirmed_fact("trigger", True),
    })
    source = SourceReference(source_id="s", title="source", document_reference="source", verification_status="verified")
    rule = RegulatoryRule(
        rule_id="r", requirement_id="req", description="requirement",
        conditions=[RuleCondition(field_id="trigger", operator="eq", value=True)],
        source_ids=["s"], verification_status="verified",
        evidence_requirements=[{"evidence_id": "doc-id", "description": "Document", "applicability": "required"}],
    )
    record = {"profile_id": "test", "evidence_id": "file1", "status": "confirmed", "review_note": "reviewed", "linked_fact_ids": [profile.facts["doc-id"].fact_id]}
    item = build_dossier(profile, [rule], [source], evidence_records=[record]).document_checklist[0]
    assert item.evidence_status == "confirmed"
    assert item.link_provenance == ["legacy_fact_id"]
