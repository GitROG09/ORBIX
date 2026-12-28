import pytest
from pydantic import ValidationError

from orbix.catalog import load_catalog, load_demo_profile
from orbix.database import ProfileRepository, ProfileVersionConflictError
from orbix.demo import format_condition_evaluation, run_demo_scenario
from orbix.domain import (
    BusinessFact,
    BusinessProfile,
    FactStatus,
    RequirementStatus,
    RequirementEvaluation,
    SourceKind,
    SourceReference,
    SourceVerificationStatus,
    evaluate_rules,
)
from orbix.dossier import build_dossier
from orbix.workflows import (
    ClarificationCase,
    build_clarification_issues,
    build_mock_draft,
    prepare_candidate_review,
    prepare_fact_review,
    render_mock_clarification_request,
)


pytestmark = pytest.mark.database_writes(
    purpose="Tests construct ProfileRepository on new temporary databases; the constructor initializes the schema, so each database is written.",
)


SYNTHETIC_FIELDS = {
    "business_name", "business_constitution", "premises_address", "premises_count",
    "business_activity", "product_description", "annual_turnover",
}


@pytest.mark.parametrize("confirm", [True, False])
def test_user_candidate_review_preserves_provenance_and_audit(tmp_path, confirm):
    from orbix.fact_extraction import parse_typed_transcript
    from orbix.workflows import prepare_transcript_candidate

    repo = ProfileRepository(tmp_path / "review.sqlite3")
    profile = repo.load_or_create(BusinessProfile(profile_id="user-review"))
    candidate = parse_typed_transcript(
        "My annual business turnover is one crore rupees.",
        source_type="edited_browser_speech_transcript",
    )[0].model_copy(update={"evidence_ids": ["evidence-1"]})
    profile = repo.save(*prepare_transcript_candidate(profile, candidate))
    rules, sources = load_catalog()
    assert "annual_turnover" not in build_dossier(profile, rules, sources).confirmed_facts
    before = profile.facts["annual_turnover"]
    reviewed = repo.save(*prepare_candidate_review(profile, "annual_turnover", confirm=confirm))
    fact = repo.load_latest(profile.profile_id).facts["annual_turnover"]
    assert fact.status is (FactStatus.CONFIRMED if confirm else FactStatus.REJECTED)
    assert fact.source_type == before.source_type
    assert fact.source_utterance == before.source_utterance
    assert fact.evidence_ids == ["evidence-1"]
    assert reviewed.confirmed_value("annual_turnover")[0] is confirm
    assert ("annual_turnover" in build_dossier(reviewed, rules, sources).confirmed_facts) is confirm
    assert repo.list_events()[0]["event_type"] == f"business_fact_{'confirmed' if confirm else 'rejected'}"
    with pytest.raises(ProfileVersionConflictError):
        repo.save(*prepare_candidate_review(profile, "annual_turnover", confirm=confirm))


def test_duplicate_transcript_identifies_existing_synthetic_fact():
    from orbix.fact_extraction import parse_typed_transcript
    from orbix.workflows import DuplicateTranscriptCandidate, prepare_transcript_candidate

    profile = load_demo_profile()
    candidate = parse_typed_transcript("My annual business turnover is one crore rupees.")[0]
    with pytest.raises(DuplicateTranscriptCandidate) as exc:
        prepare_transcript_candidate(profile, candidate)
    assert exc.value.field_id == "annual_turnover"
    assert profile.facts[exc.value.field_id].source_type == "synthetic_demo"


def test_synthetic_fact_review_preserves_provenance_and_audit(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    initial = repository.load_or_create(load_demo_profile())
    assert all(not initial.confirmed_value(field)[0] for field in SYNTHETIC_FIELDS)
    original = initial.facts["annual_turnover"]
    reviewed = repository.save(*prepare_fact_review(initial, "annual_turnover", confirm=True))
    fact = reviewed.facts["annual_turnover"]
    assert reviewed.confirmed_value("annual_turnover") == (True, 10_000_000)
    assert fact.status is FactStatus.CONFIRMED and not fact.requires_confirmation
    assert fact.source_type == original.source_type == "synthetic_demo"
    assert fact.source_reference == original.source_reference
    assert fact.fact_id == original.fact_id
    assert fact.confirmed_by == "user" and fact.confirmed_at is not None
    event = repository.list_events()[0]
    assert event["event_type"] == "business_fact_confirmed"
    assert event["details"]["reviewer"] == "user"
    assert event["details"]["action"] == "confirmed"

    rejected = repository.save(*prepare_fact_review(reviewed, "annual_turnover", confirm=False))
    fact = rejected.facts["annual_turnover"]
    assert not rejected.confirmed_value("annual_turnover")[0]
    assert fact.status is FactStatus.REJECTED and fact.requires_confirmation
    assert fact.value == original.value and fact.source_reference == original.source_reference
    assert fact.source_type == "synthetic_demo" and fact.confirmed_at is None
    assert repository.list_events()[0]["event_type"] == "business_fact_rejected"
    assert repository.list_events()[0]["details"]["action"] == "rejected"


def test_stale_review_is_rejected_without_audit_or_version_change(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    initial = repository.load_or_create(load_demo_profile())
    repository.save(*prepare_fact_review(initial, "annual_turnover", confirm=True))
    events = repository.list_events()
    with pytest.raises(ProfileVersionConflictError):
        repository.save(*prepare_fact_review(initial, "business_name", confirm=False))
    assert repository.list_events() == events
    assert repository.load_latest(initial.profile_id).profile_version == 2


def test_review_does_not_confirm_unknown_facts_or_schedule_screen(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    profile = repository.load_or_create(load_demo_profile())
    for field in SYNTHETIC_FIELDS:
        profile = repository.save(*prepare_fact_review(profile, field, confirm=True))
    for field in (
        "production_capacity", "existing_fssai_status", "manufacturing_process",
        "product_category", "layout_plan_availability", "machinery_list_availability",
        "water_report_availability", "technical_person", "premises_possession_evidence",
        "constitution_evidence", "application_context", "application_date", "kind_of_business",
    ):
        assert profile.facts[field].value is None
        assert not profile.confirmed_value(field)[0]
    assert len(profile.schedule_1_unresolved()) == 10
    with pytest.raises(ValueError):
        prepare_fact_review(profile, "production_capacity", confirm=True)
    with pytest.raises(ValueError):
        prepare_fact_review(profile, "schedule_1_screen", confirm=True)
    with pytest.raises(ValueError):
        prepare_fact_review(profile, "schedule_1_criteria", confirm=True)
    rules, sources = load_catalog()
    dossier = build_dossier(profile, rules, sources)
    assert set(dossier.confirmed_synthetic_facts) == SYNTHETIC_FIELDS
    assert set(dossier.confirmed_facts) == SYNTHETIC_FIELDS
    assert "product_category" in dossier.missing_or_unconfirmed_facts
    assert dossier.pathway_status.startswith("Unresolved")


def test_five_demo_scenarios_are_isolated_and_repeatable():
    changed = run_demo_scenario(1)
    missing = run_demo_scenario(2)
    ambiguous = run_demo_scenario(3)
    unmet = run_demo_scenario(4)
    conflict = run_demo_scenario(5)

    simulation = changed["simulation"]
    assert changed["synthetic"] is True
    assert simulation.changed_fields == ["scenario_path"]
    assert len(simulation.requirement_changes) == 2
    assert changed["profile"].facts["scenario_path"].value == "alpha"
    assert simulation.proposed_profile.facts["scenario_path"].value == "beta"

    assert all(item.status.value == "unresolved" for item in missing["evaluations"])
    assert any(issue.issue_type == "missing_fact" for issue in missing["issues"])
    assert all(item.status.value == "unresolved" for item in ambiguous["evaluations"])
    ambiguous_condition = next(
        item for item in ambiguous["evaluations"]
        if item.requirement_id == "DEMO-REQ-PATH-ALPHA"
    ).condition_evaluations[0]
    assert ambiguous_condition.status.value == "ambiguous"
    assert ambiguous_condition.actual_value is None
    assert any(issue.issue_type == "ambiguous_fact" for issue in ambiguous["issues"])
    assert any(
        item.requirement_id == "DEMO-REQ-CONDITION"
        and item.status.value == "inapplicable"
        for item in unmet["evaluations"]
    )
    assert next(item for item in conflict["evaluations"]
                if item.requirement_id == "DEMO-REQ-PATH-ALPHA").status is RequirementStatus.UNRESOLVED
    assert any(issue.issue_type == "source_conflict" for issue in conflict["issues"])
    assert "DEMONSTRATION DRAFT" in conflict["draft"].disclaimer


def test_scenario_five_detects_conflicting_claims_and_escalates(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    original = repository.load_or_create(load_demo_profile())
    before = original.model_dump(mode="json")

    result = run_demo_scenario(5)
    finding = next(item for item in result["evaluations"]
                   if item.requirement_id == "DEMO-REQ-PATH-ALPHA")
    conflict = finding.source_conflicts[0]
    assert finding.status is RequirementStatus.UNRESOLVED
    assert finding.human_review_required
    assert not finding.condition_evaluations
    assert conflict.field_id == "scenario_path"
    assert {claim.value for claim in conflict.claims} == {"alpha", "beta"}
    assert {claim.source_id for claim in conflict.claims} == {
        "SYNTHETIC-CONFLICT-A", "SYNTHETIC-CONFLICT-B"
    }
    assert all(claim.source_kind is SourceKind.SYNTHETIC for claim in conflict.claims)
    fixture_sources = {source.source_id: source for source in result["sources"]}
    assert {
        fixture_sources[claim.source_id].synthetic_claims[0].value
        for claim in conflict.claims
    } == {"alpha", "beta"}
    assert all(fixture_sources[claim.source_id].document_reference for claim in conflict.claims)
    assert "cannot both" in conflict.reason
    issue = next(issue for issue in result["issues"] if issue.issue_type == "source_conflict")
    assert issue.human_intervention_required
    assert set(issue.source_ids) == {"SYNTHETIC-CONFLICT-A", "SYNTHETIC-CONFLICT-B"}
    assert set(issue.related_requirement_ids) == {
        "DEMO-REQ-PATH-ALPHA", "DEMO-REQ-PATH-BETA"
    }
    request = result["draft_request"]
    for text in ("SYNTHETIC-CONFLICT-A", "SYNTHETIC-CONFLICT-B", "alpha", "beta",
                 "authoritative clarification", "NOT SUBMITTED", "SYNTHETIC DEMO ONLY",
                 "fixture reference: data/demo/sources.json"):
        assert text in request
    assert "contact channel not established" in request
    assert repository.load_latest(original.profile_id).model_dump(mode="json") == before


def test_source_conflict_propagates_only_to_dependent_findings():
    scenario = run_demo_scenario(5)
    findings = {item.requirement_id: item for item in scenario["evaluations"]}
    for requirement_id in ("DEMO-REQ-PATH-ALPHA", "DEMO-REQ-PATH-BETA"):
        finding = findings[requirement_id]
        assert finding.status is RequirementStatus.UNRESOLVED
        assert finding.human_review_required
        assert not finding.condition_evaluations
        assert finding.source_conflicts[0].field_id == "scenario_path"
        assert any("cannot be determined until" in reason for reason in finding.reasons)

    missing = findings["DEMO-REQ-CONDITION"]
    assert missing.status is RequirementStatus.UNRESOLVED
    assert not missing.source_conflicts
    assert missing.condition_evaluations[0].status.value == "missing"

    issue = next(item for item in scenario["issues"] if item.issue_type == "source_conflict")
    assert set(issue.related_requirement_ids) == {
        "DEMO-REQ-PATH-ALPHA", "DEMO-REQ-PATH-BETA"
    }
    assert "scenario_path" not in scenario["draft"].confirmed_facts
    assert "scenario_path" in scenario["draft"].unresolved_facts
    assert "source conflict" in scenario["draft_request"].lower()
    assert "profile value is not used" in scenario["draft_request"].lower()
    assert "Scenario path: alpha" not in scenario["draft_request"]

    profile = scenario["profile"].model_copy(deep=True)
    profile.facts["demo_condition"] = BusinessFact(
        field_id="demo_condition", value=False, status=FactStatus.CONFIRMED,
        requires_confirmation=False, source_type="synthetic_demo",
    )
    reversed_findings = {
        item.requirement_id: item for item in evaluate_rules(
            profile, list(reversed(scenario["rules"])), scenario["sources"],
            allow_synthetic=True,
        )
    }
    assert reversed_findings["DEMO-REQ-PATH-ALPHA"].status is RequirementStatus.UNRESOLVED
    assert reversed_findings["DEMO-REQ-PATH-BETA"].status is RequirementStatus.UNRESOLVED
    assert reversed_findings["DEMO-REQ-CONDITION"].status is RequirementStatus.INAPPLICABLE
    assert reversed_findings["DEMO-REQ-CONDITION"].condition_evaluations[0].status.value == "not_met"

    no_conflict = [
        source.model_copy(update={"synthetic_claims": []})
        if source.source_id == "SYNTHETIC-CONFLICT-B" else source
        for source in scenario["sources"]
    ]
    normal = {item.requirement_id: item for item in evaluate_rules(
        profile, scenario["rules"], no_conflict, allow_synthetic=True
    )}
    assert normal["DEMO-REQ-PATH-ALPHA"].status is RequirementStatus.APPLICABLE
    assert normal["DEMO-REQ-PATH-BETA"].status is RequirementStatus.INAPPLICABLE


def test_synthetic_source_conflict_does_not_propagate_into_real_rules():
    scenario = run_demo_scenario(5)
    beta = next(rule for rule in scenario["rules"]
                if rule.requirement_id == "DEMO-REQ-PATH-BETA")
    real_rule = beta.model_copy(update={
        "rule_id": "real-rule", "requirement_id": "real-requirement",
        "source_ids": ["official-source"], "synthetic": False,
    })
    official = SourceReference(
        source_id="official-source", title="Illustrative official test source",
        document_reference="official-test-document",
        source_kind=SourceKind.OFFICIAL_PRIMARY,
        verification_status=SourceVerificationStatus.VERIFIED,
    )
    findings = evaluate_rules(
        scenario["profile"], [*scenario["rules"], real_rule],
        [*scenario["sources"], official], allow_synthetic=True,
    )
    result = next(item for item in findings if item.requirement_id == "real-requirement")
    assert result.status is RequirementStatus.INAPPLICABLE
    assert not result.source_conflicts


def test_claim_detection_requires_distinct_incompatible_claims_and_preserves_safeguards():
    result = run_demo_scenario(5)
    rule = next(rule for rule in result["rules"]
                if rule.requirement_id == "DEMO-REQ-PATH-ALPHA")
    sources = result["sources"]
    profile = result["profile"]
    finding = evaluate_rules(profile, [rule], sources, allow_synthetic=True)[0]
    assert finding.source_conflicts
    production = evaluate_rules(profile, [rule], sources)[0]
    assert production.status is RequirementStatus.UNRESOLVED
    assert any("Synthetic demo rules" in reason for reason in production.reasons)
    other_value = profile.model_copy(deep=True)
    other_value.facts["scenario_path"].value = "beta"
    assert evaluate_rules(other_value, [rule], sources, allow_synthetic=True)[0].status \
        is RequirementStatus.UNRESOLVED
    one_source_rule = rule.model_copy(update={
        "source_ids": [source_id for source_id in rule.source_ids
                       if source_id != "SYNTHETIC-CONFLICT-B"]
    })
    single = evaluate_rules(profile, [one_source_rule], sources, allow_synthetic=True)[0]
    assert not single.source_conflicts
    assert single.status is RequirementStatus.APPLICABLE
    unrelated_claim = [
        source.model_copy(update={"synthetic_claims": [
            claim.model_copy(update={"requirement_id": "DEMO-REQ-PATH-BETA"})
            for claim in source.synthetic_claims
        ]}) if source.source_id == "SYNTHETIC-CONFLICT-B" else source
        for source in sources
    ]
    assert not evaluate_rules(profile, [rule], unrelated_claim, allow_synthetic=True)[0].source_conflicts
    with pytest.raises(ValidationError, match="only be attached to synthetic sources"):
        SourceReference.model_validate({
            **next(source for source in sources
                   if source.source_id == "SYNTHETIC-CONFLICT-A").model_dump(),
            "source_kind": "official_primary",
        })

    matching = [
        source.model_copy(update={"synthetic_claims": [
            claim.model_copy(update={"value": "alpha"}) for claim in source.synthetic_claims
        ]})
        for source in sources
    ]
    finding = evaluate_rules(profile, [rule], matching, allow_synthetic=True)[0]
    assert not finding.source_conflicts
    assert finding.status is RequirementStatus.APPLICABLE
    pending = [
        source.model_copy(update={"verification_status": SourceVerificationStatus.PENDING})
        if source.source_id == "SYNTHETIC-CONFLICT-A" else source
        for source in matching
    ]
    finding = evaluate_rules(profile, [rule], pending, allow_synthetic=True)[0]
    assert finding.status is RequirementStatus.UNRESOLVED
    assert not finding.source_conflicts
    assert any("supporting sources" in reason for reason in finding.reasons)
    conflict_pending = [
        source.model_copy(update={"verification_status": SourceVerificationStatus.PENDING})
        if source.source_id == "SYNTHETIC-CONFLICT-A" else source
        for source in sources
    ]
    finding = evaluate_rules(profile, [rule], conflict_pending, allow_synthetic=True)[0]
    assert finding.source_conflicts
    assert any("supporting sources" in reason for reason in finding.reasons)


def test_unmet_condition_details_are_distinct_from_missing_path_facts():
    result = run_demo_scenario(4)
    evaluations = {
        item.requirement_id: item
        for item in result["evaluations"]
    }
    unmet = evaluations["DEMO-REQ-CONDITION"]
    condition = unmet.condition_evaluations[0]
    displayed = "\n".join(format_condition_evaluation(condition))

    assert result["synthetic"] is True
    assert unmet.status.value == "inapplicable"
    assert unmet.description == (
        "Synthetic demo-only check that distinguishes a false condition from missing information."
    )
    assert condition.field_id == "demo_condition"
    assert condition.expected_value is True
    assert condition.actual_value is False
    assert condition.status.value == "not_met"
    assert "false" in condition.explanation.lower()
    assert "true" in condition.explanation.lower()
    assert "missing" not in condition.explanation.lower()
    assert "demo_condition" in displayed
    assert "Expected value: true" in displayed
    assert "Actual confirmed value: false" in displayed
    assert "Evaluation result: not_met" in displayed

    for requirement_id, expected in (
        ("DEMO-REQ-PATH-ALPHA", "alpha"),
        ("DEMO-REQ-PATH-BETA", "beta"),
    ):
        evaluation = evaluations[requirement_id]
        path_condition = evaluation.condition_evaluations[0]
        path_display = "\n".join(format_condition_evaluation(path_condition))
        assert evaluation.status.value == "unresolved"
        assert path_condition.field_id == "scenario_path"
        assert path_condition.expected_value == expected
        assert path_condition.actual_value is None
        assert path_condition.status.value == "missing"
        assert "cannot be evaluated until" in path_condition.explanation.lower()
        assert "not met" not in path_condition.explanation.lower()
        assert "Evaluation result: missing" in path_display


def test_unmet_scenario_does_not_change_original_profile(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    original = repository.load_or_create(load_demo_profile())
    original_json = original.model_dump(mode="json")

    result = run_demo_scenario(4)
    unchanged = repository.load_latest(original.profile_id)

    assert unchanged is not None
    assert unchanged.model_dump(mode="json") == original_json
    assert "demo_condition" not in unchanged.facts
    assert result["profile"].profile_id != original.profile_id
    assert result["profile"].facts["demo_condition"].value is False


def test_clarification_builder_flags_unconfirmed_and_conflicting_facts():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "extracted": BusinessFact(
                field_id="extracted",
                value="candidate",
                status=FactStatus.EXTRACTED,
                requires_confirmation=True,
            ),
            "conflicting": BusinessFact(
                field_id="conflicting",
                value="old",
                status=FactStatus.CONTRADICTORY,
                requires_confirmation=True,
            ),
        },
    )

    issues = build_clarification_issues(profile, [], [])

    assert {issue.issue_type for issue in issues} == {
        "fact_confirmation",
        "conflicting_fact",
    }


def test_mock_draft_includes_confirmed_facts_only():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "business_constitution": BusinessFact(
                field_id="business_constitution",
                value="LLP",
                status=FactStatus.CONFIRMED,
                requires_confirmation=False,
            ),
            "annual_turnover": BusinessFact(
                field_id="annual_turnover",
                value=10_000_000,
                status=FactStatus.EXTRACTED,
                requires_confirmation=True,
            ),
        },
    )

    draft = build_mock_draft(profile, [], [], [])

    assert draft.confirmed_facts == {"business_constitution": "LLP"}
    assert draft.unresolved_facts == ["annual_turnover"]
    assert draft.disclaimer == "DEMONSTRATION DRAFT — NOT SUBMITTED TO GOVERNMENT."


def test_mock_draft_excludes_unrelated_pending_source():
    from orbix.domain import SourceReference
    source = SourceReference(source_id="unrelated", title="Unrelated")
    draft = build_mock_draft(BusinessProfile(profile_id="test"), [], [], [source])
    assert draft.source_ids == []


def test_clarifications_deduplicate_shared_fact_and_prioritize_active_blockers():
    from orbix.domain import RequirementEvaluation
    profile = BusinessProfile(profile_id="test", facts={
        "unrelated": BusinessFact(field_id="unrelated"),
        "shared": BusinessFact(field_id="shared"),
    })
    evaluations = [
        RequirementEvaluation(
            rule_id=f"r-{number}", requirement_id=f"req-{number}", description="test",
            status="unresolved", fact_fields=["shared"],
            reasons=["Fact 'shared' is missing or not confirmed."], source_ids=["source"],
        )
        for number in (1, 2)
    ]
    issues = build_clarification_issues(profile, evaluations, [])
    assert issues[0].title == "Review business fact: shared"
    assert issues[0].related_requirement_ids == ["req-1", "req-2"]
    assert len([issue for issue in issues if "shared" in issue.title]) == 1
    assert not any(issue.issue_type == "unresolved_requirement" for issue in issues)


def test_mock_draft_preserves_missing_fields_and_incomplete_screen_as_unresolved():
    profile = BusinessProfile(profile_id="test", facts={
        "schedule_1_screen": BusinessFact(field_id="schedule_1_screen", value={}, status="confirmed")
    })
    evaluation = RequirementEvaluation(
        rule_id="r", requirement_id="req", description="test", status="unresolved",
        fact_fields=["schedule_1_no_central_match", "missing_field"],
    )
    draft = build_mock_draft(profile, [evaluation], [], [])
    assert draft.unresolved_facts == ["missing_field", "schedule_1_screen"]
    assert "schedule_1_screen" not in draft.confirmed_facts


def test_product_category_clarification_is_specific_and_issue_scoped():
    profile = load_demo_profile()
    for field_id in SYNTHETIC_FIELDS:
        profile, _, _ = prepare_fact_review(profile, field_id, confirm=True)
    issues = build_clarification_issues(profile, [], [])
    issue = next(item for item in issues if item.title == "Review business fact: product_category")

    draft = build_mock_draft(profile, [], [], [], issue=issue)
    request = render_mock_clarification_request(profile, draft, issue, [])

    assert issue.recommended_question in request
    for detail in (
        "exact product name and description",
        "ingredients and composition",
        "manufacturing and processing method",
        "intended use and product presentation",
        "any other information necessary for classification",
    ):
        assert detail in request.lower()
    assert "Packaged cereal-based snack products" in request
    assert "Business activity: Food manufacturing" in request
    assert "₹1,00,00,000 (₹1 crore)" in request
    assert draft.confirmed_facts["annual_turnover"] == 10_000_000
    assert draft.unresolved_facts == ["manufacturing_process", "product_category"]
    assert "Application context: unknown" not in request
    assert "Schedule 1 screen: unknown" not in request
    assert "orbix has not assigned an fssai food category" in request.lower()
    assert "category 6.3" not in request.lower()


def test_mock_clarification_includes_only_linked_requirements_and_sources():
    from orbix.domain import RequirementStatus
    profile = load_demo_profile()
    issue = next(
        item for item in build_clarification_issues(profile, [], [])
        if item.title == "Review business fact: product_category"
    ).model_copy(update={
        "related_requirement_ids": ["PRODUCT-REVIEW"],
        "source_ids": ["SOURCE-PENDING"],
    })
    evaluations = [
        RequirementEvaluation(
            rule_id="r-product",
            requirement_id="PRODUCT-REVIEW",
            description="Review product details.",
            status=RequirementStatus.UNRESOLVED,
            fact_fields=["product_category"],
            source_ids=["SOURCE-PENDING"],
        ),
        RequirementEvaluation(
            rule_id="r-unrelated",
            requirement_id="UNRELATED-REVIEW",
            description="Unrelated review.",
            status=RequirementStatus.UNRESOLVED,
            fact_fields=["application_context"],
            source_ids=["SOURCE-UNRELATED"],
        ),
    ]
    sources = [
        SourceReference(
            source_id="SOURCE-PENDING",
            title="Pending product-category reference",
            verification_status=SourceVerificationStatus.PENDING,
        ),
        SourceReference(source_id="SOURCE-UNRELATED", title="Unrelated reference"),
    ]

    draft = build_mock_draft(profile, evaluations, [], sources, issue=issue)
    request = render_mock_clarification_request(profile, draft, issue, sources)

    assert [item.requirement_id for item in draft.requirement_findings] == ["PRODUCT-REVIEW"]
    assert draft.source_ids == ["SOURCE-PENDING"]
    assert "Pending product-category reference" in request
    assert "pending" in request.lower()
    assert "not relied upon as authority" in request.lower()
    assert "UNRELATED-REVIEW" not in request
    assert "Unrelated reference" not in request


def test_mock_clarification_case_remains_open_and_audited(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    profile = repository.load_or_create(load_demo_profile())
    issue = next(
        item for item in build_clarification_issues(profile, [], [])
        if item.title == "Review business fact: product_category"
    )
    draft = build_mock_draft(profile, [], [], [], issue=issue)
    request = render_mock_clarification_request(profile, draft, issue, [])
    case = ClarificationCase(
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        title=issue.title,
        issue=issue,
        draft_request=request,
    )

    repository.save_clarification_case(case.model_dump(mode="json"))

    saved = repository.list_clarification_cases()[0]
    assert saved["status"] == "open"
    assert repository.list_events()[0]["event_type"] == "clarification_case_saved"
