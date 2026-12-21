import pytest

from orbix.domain import (
    BusinessFact,
    BusinessProfile,
    ConditionOperator,
    FactStatus,
    RegulatoryRule,
    RequirementStatus,
    RuleCondition,
    SourceReference,
    SourceVerificationStatus,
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


def test_unknown_fact_stays_unresolved():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.EXTRACTED)},
    )

    result = evaluate_rules(profile, [verified_rule()], [verified_source()])[0]

    assert result.status is RequirementStatus.UNRESOLVED
    assert "not confirmed" in result.reasons[0]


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


def test_unverified_source_prevents_conclusion():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    source = verified_source().model_copy(update={"verification_status": SourceVerificationStatus.PENDING})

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


def test_scenario_does_not_mutate_original_profile():
    profile = BusinessProfile(
        profile_id="test",
        facts={"fact-1": BusinessFact(field_id="fact-1", value=True, status=FactStatus.CONFIRMED)},
    )
    proposed_fact = BusinessFact(field_id="fact-1", value=False, status=FactStatus.CONFIRMED)

    result = compare_scenario(profile, {"fact-1": proposed_fact}, [verified_rule()], [verified_source()])

    assert profile.facts["fact-1"].value is True
    assert result.proposed_profile.facts["fact-1"].value is False
    assert result.requirement_changes[0].before is RequirementStatus.APPLICABLE
    assert result.requirement_changes[0].after is RequirementStatus.INAPPLICABLE
