import json
from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from orbix import domain
from orbix.catalog import DEFAULT_DATA_DIR, load_catalog
from orbix.domain import (
    AssessmentType,
    ApplicationContext,
    BusinessFact,
    BusinessProfile,
    ConditionOperator,
    FactStatus,
    RegulatoryRule,
    RequirementStatus,
    RuleCondition,
    SourceKind,
    SourceReference,
    SourceVerificationStatus,
    current_assessment_date,
    evaluate_rules,
)
from orbix.scenario import compare_scenario


def verified_source():
    return SourceReference(
        source_id="source-1",
        title="Organizer-provided source",
        document_reference="task-pack.pdf",
        verification_status=SourceVerificationStatus.VERIFIED,
    )


def verified_rule(operator=ConditionOperator.EQ, value=True):
    return RegulatoryRule(
        rule_id="rule-1",
        requirement_id="requirement-1",
        description="Illustrative test rule",
        conditions=[RuleCondition(field_id="fact-1", operator=operator, value=value)],
        source_ids=["source-1"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )


def test_current_assessment_date_uses_indian_calendar_for_utc_boundary(monkeypatch):
    utc_instant = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz:
                return utc_instant.astimezone(tz)
            return utc_instant.replace(tzinfo=None)

    monkeypatch.setattr(domain, "datetime", FrozenDateTime)

    india_date = date(2027, 1, 1)
    assert utc_instant.date() == date(2026, 12, 31)
    assert domain.current_assessment_date() == india_date
    assert domain.resolve_assessment_date() == india_date
    assert domain.assessment_type_for_date(india_date) is AssessmentType.CURRENT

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
    evaluation = domain.evaluate_rules(
        profile,
        [verified_rule()],
        [verified_source()],
    )[0]
    assert evaluation.assessment_date == india_date


def test_rule_without_effective_date_preserves_evaluation_and_records_absence():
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

    result = evaluate_rules(profile, [verified_rule()], [verified_source()])[0]

    assert result.status is RequirementStatus.APPLICABLE
    assert result.assessment_date == current_assessment_date()
    assert result.assessment_type is AssessmentType.CURRENT
    assert result.rule_effective_date is None
    assert any("No effective date is recorded" in reason for reason in result.reasons)


def test_rule_effective_today_can_be_evaluated_today():
    today = current_assessment_date()
    rule = verified_rule()
    rule.effective_date = today.isoformat()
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

    result = evaluate_rules(
        profile,
        [rule],
        [verified_source()],
        assessment_date=today,
    )[0]

    assert result.status is RequirementStatus.APPLICABLE
    assert result.rule_effective_date == today


def test_future_effective_rule_is_unresolved_before_its_effective_date():
    today = current_assessment_date()
    effective_date = today + timedelta(days=1)
    rule = verified_rule()
    rule.effective_date = effective_date.isoformat()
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

    result = evaluate_rules(
        profile,
        [rule],
        [verified_source()],
        assessment_date=today,
    )[0]

    assert result.status is RequirementStatus.UNRESOLVED
    assert any("not treated as currently applicable" in reason for reason in result.reasons)


def test_future_effective_rule_is_evaluated_on_its_effective_date():
    effective_date = current_assessment_date() + timedelta(days=1)
    rule = verified_rule()
    rule.effective_date = effective_date.isoformat()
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

    result = evaluate_rules(
        profile,
        [rule],
        [verified_source()],
        assessment_date=effective_date,
    )[0]

    assert result.status is RequirementStatus.APPLICABLE
    assert result.assessment_type is AssessmentType.FUTURE_SIMULATION


def test_historical_assessment_uses_the_selected_calendar_date():
    historical_date = current_assessment_date() - timedelta(days=30)
    rule = verified_rule()
    rule.effective_date = historical_date.isoformat()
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

    result = evaluate_rules(
        profile,
        [rule],
        [verified_source()],
        assessment_date=historical_date.isoformat(),
    )[0]

    assert result.status is RequirementStatus.APPLICABLE
    assert result.assessment_date == historical_date
    assert result.assessment_type is AssessmentType.HISTORICAL


@pytest.mark.parametrize("invalid_date", ["2026-2-01", "02/01/2026", "2026-02-30"])
def test_invalid_effective_and_assessment_dates_are_rejected(invalid_date):
    invalid_rule = verified_rule().model_dump()
    invalid_rule["effective_date"] = invalid_date
    with pytest.raises(ValidationError, match="Rule effective_date"):
        RegulatoryRule.model_validate(invalid_rule)
    with pytest.raises(ValueError, match="Assessment date"):
        evaluate_rules(
            BusinessProfile(profile_id="test"),
            [],
            [],
            assessment_date=invalid_date,
        )



def test_unknown_fact_stays_unresolved():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.EXTRACTED)},
    )

    result = evaluate_rules(profile, [verified_rule()], [verified_source()])[0]

    assert result.status is RequirementStatus.UNRESOLVED
    assert "not confirmed" in result.reasons[0]


def test_confirmed_fact_requiring_confirmation_stays_unresolved():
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

    result = evaluate_rules(profile, [verified_rule()], [verified_source()])[0]

    assert result.status is RequirementStatus.UNRESOLVED


def test_fact_with_mismatched_profile_key_stays_unresolved():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    profile.facts["fact-1"] = BusinessFact(
        field_id="different-field",
        value=True,
        status=FactStatus.CONFIRMED,
    )

    result = evaluate_rules(profile, [verified_rule()], [verified_source()])[0]

    assert result.status is RequirementStatus.UNRESOLVED


def test_verified_source_requires_a_source_locator():
    with pytest.raises(ValidationError, match="official_url or document_reference"):
        SourceReference(
            source_id="source-1",
            title="Unlocated source",
            verification_status=SourceVerificationStatus.VERIFIED,
        )


@pytest.mark.parametrize(
    ("actual", "operator", "condition_value"),
    [
        (True, ConditionOperator.EQ, 1),
        (True, ConditionOperator.IN, [1]),
        ([1], ConditionOperator.CONTAINS, True),
    ],
)
def test_boolean_fact_does_not_match_numeric_condition(actual, operator, condition_value):
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-1": BusinessFact(
                field_id="fact-1",
                value=actual,
                status=FactStatus.CONFIRMED,
            )
        },
    )

    rule = verified_rule(operator=operator, value=condition_value)
    result = evaluate_rules(profile, [rule], [verified_source()])[0]

    assert result.status is RequirementStatus.UNRESOLVED


@pytest.mark.parametrize(
    ("actual", "operator", "condition_value"),
    [
        (True, ConditionOperator.EQ, True),
        (True, ConditionOperator.NE, False),
        (1, ConditionOperator.IN, [1, 2]),
        (1, ConditionOperator.NOT_IN, [2, 3]),
        (2, ConditionOperator.GT, 1),
        (2, ConditionOperator.GTE, 2),
        (1, ConditionOperator.LT, 2),
        (1, ConditionOperator.LTE, 1),
        ([1, 2], ConditionOperator.CONTAINS, 1),
    ],
)
def test_supported_condition_operators(actual, operator, condition_value):
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-1": BusinessFact(
                field_id="fact-1",
                value=actual,
                status=FactStatus.CONFIRMED,
            )
        },
    )
    rule = verified_rule(operator=operator, value=condition_value)

    result = evaluate_rules(profile, [rule], [verified_source()])[0]

    assert result.status is RequirementStatus.APPLICABLE


def test_duplicate_source_ids_are_rejected():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    pending = verified_source().model_copy(
        update={"verification_status": SourceVerificationStatus.PENDING}
    )

    with pytest.raises(ValueError, match="source_id"):
        evaluate_rules(profile, [verified_rule()], [verified_source(), pending])


@pytest.mark.parametrize("duplicate_field", ["requirement_id", "rule_id"])
def test_duplicate_rule_identifiers_are_rejected(duplicate_field):
    profile = BusinessProfile(profile_id="test")
    first = verified_rule()
    second = first.model_copy(
        update={
            "rule_id": "rule-2" if duplicate_field == "requirement_id" else first.rule_id,
            "requirement_id": (
                first.requirement_id
                if duplicate_field == "requirement_id"
                else "requirement-2"
            ),
        }
    )

    with pytest.raises(ValueError, match=duplicate_field):
        evaluate_rules(profile, [first, second], [verified_source()])


def test_cycle_is_unresolved_and_explains_the_cycle():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    first = verified_rule()
    first.dependencies = ["requirement-2"]
    second = RegulatoryRule(
        rule_id="rule-2",
        requirement_id="requirement-2",
        description="Second test rule",
        conditions=[RuleCondition(field_id="fact-1", operator=ConditionOperator.EQ, value=True)],
        dependencies=["requirement-1"],
        source_ids=["source-1"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )

    results = evaluate_rules(profile, [first, second], [verified_source()])

    assert all(result.status is RequirementStatus.UNRESOLVED for result in results)
    assert any("circular" in reason.lower() for result in results for reason in result.reasons)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(True, RequirementStatus.APPLICABLE), (False, RequirementStatus.INAPPLICABLE)],
)
def test_confirmed_fact_drives_deterministic_result(value, expected):
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=value, status=FactStatus.CONFIRMED)},
    )

    result = evaluate_rules(profile, [verified_rule()], [verified_source()])[0]

    assert result.status is expected


@pytest.mark.parametrize(
    "verification_status",
    [
        SourceVerificationStatus.PENDING,
        SourceVerificationStatus.CONFLICTING,
        SourceVerificationStatus.OUTDATED,
        SourceVerificationStatus.SUPERSEDED,
        SourceVerificationStatus.MISSING,
    ],
)
def test_unverified_source_prevents_conclusion(verification_status):
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    source = verified_source().model_copy(
        update={"verification_status": verification_status}
    )

    result = evaluate_rules(profile, [verified_rule()], [source])[0]

    assert result.status is RequirementStatus.UNRESOLVED


def test_source_defined_conditional_rule_is_classified_conditional():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    rule = verified_rule()
    rule.conditional = True

    result = evaluate_rules(profile, [rule], [verified_source()])[0]

    assert result.status is RequirementStatus.CONDITIONAL


def test_synthetic_rule_is_unresolved_unless_demo_mode_is_explicit():
    profile = BusinessProfile(
        profile_id="synthetic",
        is_synthetic=True,
        facts={
            "fact-1": BusinessFact(
                field_id="fact-1",
                value=True,
                status=FactStatus.CONFIRMED,
            )
        },
    )
    source = verified_source().model_copy(
        update={"source_kind": SourceKind.SYNTHETIC}
    )
    rule = verified_rule().model_copy(update={"synthetic": True})

    production_result = evaluate_rules(profile, [rule], [source])[0]
    demo_result = evaluate_rules(
        profile,
        [rule],
        [source],
        allow_synthetic=True,
    )[0]

    assert production_result.status is RequirementStatus.UNRESOLVED
    assert any("Synthetic" in reason for reason in production_result.reasons)
    assert demo_result.status is RequirementStatus.APPLICABLE


def test_secondary_source_cannot_support_regulatory_conclusion():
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
    source = verified_source().model_copy(
        update={"source_kind": SourceKind.SECONDARY}
    )

    result = evaluate_rules(profile, [verified_rule()], [source])[0]

    assert result.status is RequirementStatus.UNRESOLVED
    assert result.human_review_required


def test_rejected_fact_never_supports_a_rule():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-1": BusinessFact(
                field_id="fact-1",
                value=True,
                status=FactStatus.REJECTED,
            )
        },
    )

    result = evaluate_rules(profile, [verified_rule()], [verified_source()])[0]

    assert result.status is RequirementStatus.UNRESOLVED


def test_conditional_prerequisite_propagates_conditionally():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    prerequisite = verified_rule()
    prerequisite.conditional = True
    dependent = RegulatoryRule(
        rule_id="rule-2",
        requirement_id="requirement-2",
        description="Dependent test rule",
        conditions=[RuleCondition(field_id="fact-1", operator=ConditionOperator.EQ, value=True)],
        dependencies=["requirement-1"],
        source_ids=["source-1"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )

    results = evaluate_rules(profile, [prerequisite, dependent], [verified_source()])

    assert results[1].status is RequirementStatus.CONDITIONAL


def test_unresolved_prerequisite_is_not_hidden_by_an_inapplicable_prerequisite():
    profile = BusinessProfile(
        profile_id="test",
        facts={
            "fact-inapplicable": BusinessFact(
                field_id="fact-inapplicable",
                value=False,
                status=FactStatus.CONFIRMED,
            ),
            "fact-dependent": BusinessFact(
                field_id="fact-dependent",
                value=True,
                status=FactStatus.CONFIRMED,
            ),
        },
    )
    unresolved = RegulatoryRule(
        rule_id="rule-unresolved",
        requirement_id="requirement-unresolved",
        description="Unresolved prerequisite",
        conditions=[
            RuleCondition(
                field_id="fact-missing",
                operator=ConditionOperator.EQ,
                value=True,
            )
        ],
        source_ids=["source-1"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )
    inapplicable = RegulatoryRule(
        rule_id="rule-inapplicable",
        requirement_id="requirement-inapplicable",
        description="Inapplicable prerequisite",
        conditions=[
            RuleCondition(
                field_id="fact-inapplicable",
                operator=ConditionOperator.EQ,
                value=True,
            )
        ],
        source_ids=["source-1"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )
    dependent = RegulatoryRule(
        rule_id="rule-dependent",
        requirement_id="requirement-dependent",
        description="Dependent requirement",
        conditions=[
            RuleCondition(
                field_id="fact-dependent",
                operator=ConditionOperator.EQ,
                value=True,
            )
        ],
        dependencies=["requirement-unresolved", "requirement-inapplicable"],
        source_ids=["source-1"],
        verification_status=SourceVerificationStatus.VERIFIED,
    )

    results = evaluate_rules(
        profile,
        [unresolved, inapplicable, dependent],
        [verified_source()],
    )

    assert results[1].status is RequirementStatus.INAPPLICABLE
    assert results[2].status is RequirementStatus.UNRESOLVED
    assert results[2].human_review_required
    assert any("mandatory prerequisite is unresolved" in reason for reason in results[2].reasons)


def test_scenario_does_not_mutate_original_profile():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    proposed_fact = BusinessFact(field_id="fact-1", value=False, status=FactStatus.CONFIRMED)

    future_date = current_assessment_date() + timedelta(days=30)
    result = compare_scenario(
        profile,
        {"fact-1": proposed_fact},
        [verified_rule()],
        [verified_source()],
        assessment_date=future_date,
    )

    assert profile.facts["fact-1"].value is True
    assert result.assessment_date == future_date
    assert result.assessment_type is AssessmentType.FUTURE_SIMULATION
    assert result.original_evaluations[0].assessment_date == future_date
    assert result.proposed_profile.facts["fact-1"].value is False
    assert result.requirement_changes[0].before is RequirementStatus.APPLICABLE
    assert result.requirement_changes[0].after is RequirementStatus.INAPPLICABLE


def test_scenario_does_not_report_unchanged_fact_as_changed():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )

    result = compare_scenario(
        profile,
        {"fact-1": profile.facts["fact-1"].model_copy(deep=True)},
        [],
        [],
    )

    assert result.changed_fields == []
    assert result.requirement_changes == []


def test_scenario_cannot_override_pending_correction_block():
    from orbix.domain import PendingCorrection

    original = BusinessFact(
        field_id="annual_turnover", value=8_000_000, status=FactStatus.CONFIRMED,
        pending_corrections=[PendingCorrection(
            channel="voice", message_id="correction-id",
            original_utterance="My turnover is 80 lakh",
            correction_utterance="But it is 1",
        )],
    )
    profile = BusinessProfile(
        profile_id="blocked-scenario", facts={"annual_turnover": original},
    )
    replacement = BusinessFact(
        field_id="annual_turnover", value=10_000_000, status=FactStatus.CONFIRMED,
    )
    with pytest.raises(ValueError, match="Resolve it first"):
        compare_scenario(profile, {"annual_turnover": replacement}, [], [])


def test_scenario_cannot_replace_approximate_fact_but_allows_unrelated_proposal():
    original = BusinessFact(
        field_id="annual_turnover", value=8_000_000, value_qualifier="approximate",
        status=FactStatus.CONFIRMED,
    )
    profile = BusinessProfile(profile_id="approx-scenario", facts={"annual_turnover": original})
    replacement = BusinessFact(
        field_id="annual_turnover", value=8_100_000, status=FactStatus.CONFIRMED,
    )
    snapshot = profile.model_dump_json()

    with pytest.raises(ValueError, match="Resolve it first"):
        compare_scenario(profile, {"annual_turnover": replacement}, [], [])
    other = BusinessFact(field_id="other", value=True, status=FactStatus.CONFIRMED)
    result = compare_scenario(profile, {"other": other}, [], [])
    assert result.proposed_profile.confirmed_value("annual_turnover") == (False, None)
    assert result.proposed_profile.confirmed_value("other") == (True, True)
    assert profile.model_dump_json() == snapshot


def _confirmed_fact(field_id, value):
    return BusinessFact(
        field_id=field_id,
        value=value,
        status=FactStatus.CONFIRMED,
    )


def _fssai_candidate_profile(turnover, *, context="new_application", kind="general_manufacturing", criteria=None):
    matches = set(criteria or [])
    screen = {
        code: {
            "state": "applicable" if code in matches else "not_applicable",
            "reviewed_by": "reviewer",
            "support": "Reviewed against Schedule 1",
        }
        for code in ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
    }
    facts = {
        "application_context": _confirmed_fact("application_context", context),
        "kind_of_business": _confirmed_fact("kind_of_business", kind),
        "schedule_1_criteria": _confirmed_fact(
            "schedule_1_criteria", [] if criteria is None else criteria
        ),
        "schedule_1_screen": _confirmed_fact("schedule_1_screen", screen),
        "annual_turnover": _confirmed_fact("annual_turnover", turnover),
    }
    if context == "new_application":
        facts["application_date"] = _confirmed_fact("application_date", "2026-04-01")
    return BusinessProfile(profile_id="fssai-test", facts=facts)


def test_fssai_general_manufacturing_turnover_candidates_use_exact_band_edges():
    rules, sources = load_catalog()
    expected = {
        15_000_000: "FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE",
        15_000_001: "FSSAI-LR-STATE-LICENSE-TURNOVER-CANDIDATE",
        500_000_000: "FSSAI-LR-STATE-LICENSE-TURNOVER-CANDIDATE",
        500_000_001: "FSSAI-LR-CENTRAL-LICENSE-TURNOVER-CANDIDATE",
    }
    pathway_ids = set(expected.values())

    for turnover, expected_requirement in expected.items():
        results = evaluate_rules(
            _fssai_candidate_profile(turnover),
            rules,
            sources,
            assessment_date="2026-12-21",
        )
        pathways = {
            item.requirement_id: item.status
            for item in results
            if item.requirement_id in pathway_ids
        }

        assert pathways[expected_requirement] is RequirementStatus.CONDITIONAL
        assert all(
            status is RequirementStatus.INAPPLICABLE
            for requirement_id, status in pathways.items()
            if requirement_id != expected_requirement
        )


def test_fssai_schedule_1_match_blocks_turnover_candidate_and_flags_central_route():
    rules, sources = load_catalog()
    results = evaluate_rules(
        _fssai_candidate_profile(10_000_000, criteria=["V"]),
        rules,
        sources,
        assessment_date="2026-12-21",
    )
    by_id = {item.requirement_id: item for item in results}

    assert (
        by_id["FSSAI-LR-SCHEDULE-1-CENTRAL-CANDIDATE"].status
        is RequirementStatus.CONDITIONAL
    )
    assert (
        by_id["FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"].status
        is RequirementStatus.INAPPLICABLE
    )
    assert by_id["FSSAI-LR-SCHEDULE-1-CENTRAL-CANDIDATE"].human_review_required


@pytest.mark.parametrize("screen", [{}, {"I": {"state": "not_applicable", "reviewed_by": "reviewer", "support": "Reviewed"}}])
def test_incomplete_schedule_screen_blocks_lower_authority_even_with_legacy_empty_list(screen):
    profile = _fssai_candidate_profile(10_000_000)
    profile.facts["schedule_1_screen"] = _confirmed_fact("schedule_1_screen", screen)
    rules, sources = load_catalog()
    results = {item.requirement_id: item.status for item in evaluate_rules(
        profile, rules, sources, assessment_date="2026-12-21"
    )}
    assert results["FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"] is RequirementStatus.UNRESOLVED


def test_ambiguous_schedule_criterion_blocks_lower_authority():
    profile = _fssai_candidate_profile(10_000_000)
    screen = {
        code: {"state": "not_applicable", "reviewed_by": "reviewer", "support": "Reviewed"}
        for code in ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
    }
    screen["V"] = {"state": "requires_human_review"}
    profile.facts["schedule_1_screen"] = _confirmed_fact("schedule_1_screen", screen)
    rules, sources = load_catalog()
    results = {item.requirement_id: item.status for item in evaluate_rules(
        profile, rules, sources, assessment_date="2026-12-21"
    )}
    assert results["FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"] is RequirementStatus.UNRESOLVED


def test_screen_model_includes_all_ten_unreviewed_criteria():
    from orbix.domain import Schedule1Screen, Schedule1State
    screen = Schedule1Screen()
    assert len(screen.criteria) == 10
    assert len(screen.unresolved) == 10
    assert all(item.state is Schedule1State.UNREVIEWED for item in screen.criteria.values())


def test_partial_screen_with_confirmed_central_match_keeps_precedence():
    profile = _fssai_candidate_profile(10_000_000)
    profile.facts["schedule_1_screen"] = _confirmed_fact(
        "schedule_1_screen",
        {"V": {"state": "applicable", "reviewed_by": "reviewer", "support": "Reviewed"}},
    )
    rules, sources = load_catalog()
    before = profile.model_dump(mode="json")
    results = {item.requirement_id: item.status for item in evaluate_rules(
        profile, rules, sources, assessment_date="2026-12-21"
    )}
    assert results["FSSAI-LR-SCHEDULE-1-CENTRAL-CANDIDATE"] is RequirementStatus.CONDITIONAL
    assert results["FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"] is RequirementStatus.INAPPLICABLE
    proposed = _fssai_candidate_profile(10_000_000).facts["schedule_1_screen"]
    scenario = compare_scenario(profile, {"schedule_1_screen": proposed}, rules, sources, assessment_date="2026-12-21")
    assert profile.model_dump(mode="json") == before
    assert scenario.proposed_profile.facts["schedule_1_screen"].value == proposed.value


def test_schedule_screen_confirmation_and_support_are_required():
    profile = _fssai_candidate_profile(10_000_000)
    screen = profile.facts["schedule_1_screen"].value
    screen["V"]["support"] = ""
    rules, sources = load_catalog()
    result = next(item for item in evaluate_rules(profile, rules, sources, assessment_date="2026-12-21")
                  if item.requirement_id == "FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE")
    assert result.status is RequirementStatus.UNRESOLVED
    screen["V"]["support"] = "Reviewed"
    profile.facts["schedule_1_screen"].contradicts = ["conflicting-evidence"]
    assert not profile.confirmed_value("schedule_1_no_central_match")[0]


def test_legacy_confirmed_match_conflicting_with_completed_screen_blocks_lower_path():
    profile = _fssai_candidate_profile(10_000_000)
    profile.facts["schedule_1_criteria"] = _confirmed_fact("schedule_1_criteria", ["V"])
    rules, sources = load_catalog()
    result = next(item for item in evaluate_rules(profile, rules, sources, assessment_date="2026-12-21")
                  if item.requirement_id == "FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE")
    assert result.status is RequirementStatus.UNRESOLVED


def test_fssai_milling_kind_has_a_separate_state_license_candidate():
    rules, sources = load_catalog()
    profile = _fssai_candidate_profile(
        500_000_000,
        kind="grains_cereals_pulses_milling",
    )
    results = evaluate_rules(
        profile,
        rules,
        sources,
        assessment_date="2026-12-21",
    )
    by_id = {item.requirement_id: item.status for item in results}

    assert (
        by_id["FSSAI-LR-GRAINS-CEREALS-PULSES-MILLING-STATE-CANDIDATE"]
        is RequirementStatus.CONDITIONAL
    )
    assert by_id["FSSAI-LR-CENTRAL-LICENSE-TURNOVER-CANDIDATE"] is RequirementStatus.INAPPLICABLE


def test_fssai_new_threshold_candidate_is_unresolved_before_its_effective_date():
    rules, sources = load_catalog()
    profile = _fssai_candidate_profile(10_000_000)

    result = next(
        item
        for item in evaluate_rules(
            profile,
            rules,
            sources,
            assessment_date="2026-03-31",
        )
        if item.requirement_id == "FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"
    )

    assert result.status is RequirementStatus.UNRESOLVED
    assert result.rule_effective_date.isoformat() == "2026-04-01"


def test_fssai_missing_application_or_schedule_screen_stays_unresolved():
    rules, sources = load_catalog()
    profile = BusinessProfile(
        profile_id="fssai-incomplete",
        facts={"annual_turnover": _confirmed_fact("annual_turnover", 20_000_000)},
    )
    results = evaluate_rules(
        profile,
        rules,
        sources,
        assessment_date="2026-12-21",
    )
    by_id = {item.requirement_id: item.status for item in results}

    assert by_id["FSSAI-LR-SCHEDULE-1-CENTRAL-CANDIDATE"] is RequirementStatus.UNRESOLVED
    assert by_id["FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"] is RequirementStatus.INAPPLICABLE
    assert by_id["FSSAI-LR-STATE-LICENSE-TURNOVER-CANDIDATE"] is RequirementStatus.UNRESOLVED
    assert by_id["FSSAI-LR-CENTRAL-LICENSE-TURNOVER-CANDIDATE"] is RequirementStatus.INAPPLICABLE


def test_existing_fbo_is_not_assigned_new_application_turnover_bands():
    rules, sources = load_catalog()
    results = evaluate_rules(
        _fssai_candidate_profile(10_000_000, context=ApplicationContext.EXISTING_FBO.value),
        rules,
        sources,
        assessment_date="2026-12-21",
    )
    by_id = {item.requirement_id: item.status for item in results}

    assert by_id["FSSAI-LR-EXISTING-FBO-MIGRATION-REVIEW"] is RequirementStatus.CONDITIONAL
    assert by_id["FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"] is RequirementStatus.INAPPLICABLE
    assert by_id["FSSAI-LR-STATE-LICENSE-TURNOVER-CANDIDATE"] is RequirementStatus.INAPPLICABLE
    assert by_id["FSSAI-LR-CENTRAL-LICENSE-TURNOVER-CANDIDATE"] is RequirementStatus.INAPPLICABLE


def test_catalogue_fact_dates_context_and_schedule_1_values_are_validated():
    for invalid_date in ("2026-4-01", "2026-02-30", date(2026, 4, 1)):
        with pytest.raises(ValidationError):
            BusinessFact(field_id="application_date", value=invalid_date)

    with pytest.raises(ValidationError):
        BusinessFact(field_id="application_context", value="assumed_new")
    with pytest.raises(ValidationError):
        BusinessFact(field_id="schedule_1_criteria", value=["XI"])
    with pytest.raises(ValidationError):
        BusinessFact(field_id="schedule_1_criteria", value=["V", "V"])
    with pytest.raises(ValidationError):
        BusinessFact(field_id="schedule_1_screen", value={
            "I": {"state": "not_applicable", "reviewed_by": "reviewer", "evidence_ids": [" "]}
        })


def test_configured_fssai_rules_only_use_verified_cited_sources():
    rules, sources = load_catalog()
    source_by_id = {source.source_id: source for source in sources}

    assert (
        source_by_id["FOSCOS-STATE-LICENSE-DOCUMENT-REQUIREMENTS"].verification_status
        is SourceVerificationStatus.PENDING
    )
    assert (
        source_by_id["FSSAI-SNACK-CATEGORY-DIRECTION-2021"].verification_status
        is SourceVerificationStatus.PENDING
    )
    assert len({rule.rule_id for rule in rules}) == len(rules)
    assert len({rule.requirement_id for rule in rules}) == len(rules)
    for rule in rules:
        assert rule.source_ids
        assert set(rule.source_ids) == set(rule.source_sections)
        assert all(
            source_by_id[source_id].verification_status
            is SourceVerificationStatus.VERIFIED
            for source_id in rule.source_ids
        )


def test_reviewed_source_hashes_match_the_verified_source_register():
    rules, sources = load_catalog()
    source_by_id = {source.source_id: source for source in sources}
    manifest_path = DEFAULT_DATA_DIR / "sources" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    for source_document in manifest["source_documents"]:
        source = source_by_id[source_document["source_id"]]
        assert source_document["sha256"] == source.content_hash
        assert source_document["official_url"] == source.official_url

    legacy_faq = source_by_id["FSSAI-LR-FAQ-2026-03-27"]
    current_faq = source_by_id["FSSAI-LR-FAQ-2026-03-27-RETRIEVED-2026-12-21"]
    assert legacy_faq.verification_status is SourceVerificationStatus.VERIFIED
    assert current_faq.verification_status is SourceVerificationStatus.VERIFIED
    assert legacy_faq.content_hash != current_faq.content_hash
    assert all(
        legacy_faq.source_id not in rule.source_ids
        for rule in rules
    )

    index_snapshot = json.loads(
        (
            DEFAULT_DATA_DIR
            / "sources"
            / "FSSAI_Licensing_Registration_Amendment_Index_2026-12-21.json"
        ).read_text(
            encoding="utf-8"
        )
    )
    assert (
        index_snapshot["component_asset_sha256"]
        == source_by_id["FSSAI-LR-AMENDMENT-INDEX-2026-12-21"].content_hash
    )
