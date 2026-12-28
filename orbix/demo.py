from __future__ import annotations

import json
from pathlib import Path

from orbix.domain import (
    BusinessFact,
    BusinessProfile,
    ConditionEvaluation,
    ConditionEvaluationStatus,
    FactStatus,
    RegulatoryRule,
    SourceReference,
    evaluate_rules,
)
from orbix.scenario import compare_scenario
from orbix.workflows import (
    build_clarification_issues,
    build_mock_draft,
    render_mock_clarification_request,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

DEMO_SCENARIOS = {
    1: "A changed confirmed fact changes synthetic demo findings.",
    2: "A missing fact remains unresolved and produces a clarification.",
    3: "An ambiguous fact remains unresolved; no pathway is forced.",
    4: "An unmet synthetic demo condition is distinguished from missing data.",
    5: "A conflicting source causes unresolved findings and a mock escalation.",
}


def format_condition_evaluation(condition: ConditionEvaluation) -> list[str]:
    expected = json.dumps(condition.expected_value, ensure_ascii=False, sort_keys=True)
    unavailable_statuses = {
        ConditionEvaluationStatus.MISSING,
        ConditionEvaluationStatus.UNCONFIRMED,
        ConditionEvaluationStatus.AMBIGUOUS,
        ConditionEvaluationStatus.CONTRADICTORY,
        ConditionEvaluationStatus.REJECTED,
    }
    if condition.status in unavailable_statuses:
        actual = f"Unavailable ({condition.status.value} fact)"
    else:
        actual = json.dumps(condition.actual_value, ensure_ascii=False, sort_keys=True)
    return [
        f"Condition/fact identifier: {condition.field_id} ({condition.operator.value})",
        f"Expected value: {expected}",
        f"Actual confirmed value: {actual}",
        f"Evaluation result: {condition.status.value}",
        f"Explanation: {condition.explanation}",
    ]


def load_demo_catalog() -> tuple[list[RegulatoryRule], list[SourceReference]]:
    rules_path = DATA_DIR / "demo" / "rules.json"
    sources_path = DATA_DIR / "demo" / "sources.json"
    with rules_path.open(encoding="utf-8") as file:
        rules = [RegulatoryRule.model_validate(item) for item in json.load(file)]
    with sources_path.open(encoding="utf-8") as file:
        sources = [SourceReference.model_validate(item) for item in json.load(file)]
    return rules, sources


def run_demo_scenario(number: int) -> dict[str, object]:
    if number not in DEMO_SCENARIOS:
        raise ValueError(f"Unknown demo scenario: {number}")
    rules, sources = load_demo_catalog()
    profile, proposed = _scenario_inputs(number)
    if number == 5:
        rules = [
            rule.model_copy(update={
                "source_ids": [
                    *rule.source_ids, "SYNTHETIC-CONFLICT-A", "SYNTHETIC-CONFLICT-B"
                ]
            }) if rule.requirement_id == "DEMO-REQ-PATH-ALPHA" else rule
            for rule in rules
        ]
    if number == 1:
        result = compare_scenario(
            profile,
            proposed,
            rules,
            sources,
            allow_synthetic=True,
        )
        return {
            "number": number,
            "title": DEMO_SCENARIOS[number],
            "synthetic": True,
            "profile": profile,
            "simulation": result,
            "issues": build_clarification_issues(
                result.proposed_profile,
                result.proposed_evaluations,
                sources,
            ),
        }
    evaluations = evaluate_rules(profile, rules, sources, allow_synthetic=True)
    issues = build_clarification_issues(profile, evaluations, sources)
    conflict_issue = next(
        (issue for issue in issues if issue.issue_type == "source_conflict"), None
    )
    draft = build_mock_draft(profile, evaluations, [], sources, issue=conflict_issue)
    result = {
        "number": number,
        "title": DEMO_SCENARIOS[number],
        "synthetic": True,
        "profile": profile,
        "evaluations": evaluations,
        "issues": issues,
        "draft": draft,
        "rules": rules,
        "sources": sources,
    }
    if conflict_issue is not None:
        result["draft_request"] = render_mock_clarification_request(
            profile, draft, conflict_issue, sources
        )
    return result


def _scenario_inputs(
    number: int,
) -> tuple[BusinessProfile, dict[str, BusinessFact]]:
    if number == 1:
        profile = _profile_with_fact("scenario_path", "alpha")
        proposed = {
            "scenario_path": BusinessFact(
                field_id="scenario_path",
                value="beta",
                status=FactStatus.CONFIRMED,
                requires_confirmation=False,
                source_type="synthetic_demo",
            )
        }
        return profile, proposed
    if number == 2:
        profile = BusinessProfile(
            profile_id="synthetic-scenario-2",
            is_synthetic=True,
            facts={
                "scenario_path": BusinessFact(
                    field_id="scenario_path",
                    value=None,
                    status=FactStatus.MISSING,
                    requires_confirmation=True,
                    source_type="synthetic_demo",
                )
            },
        )
        return profile, {}
    if number == 3:
        profile = BusinessProfile(
            profile_id="synthetic-scenario-3",
            is_synthetic=True,
            facts={
                "scenario_path": BusinessFact(
                    field_id="scenario_path",
                    value="possibly-alpha",
                    status=FactStatus.AMBIGUOUS,
                    requires_confirmation=True,
                    source_type="synthetic_demo",
                )
            },
        )
        return profile, {}
    if number == 4:
        profile = _profile_with_fact("demo_condition", False)
        return profile, {}
    profile = _profile_with_fact("scenario_path", "alpha")
    return profile, {}


def _profile_with_fact(field_id: str, value: object) -> BusinessProfile:
    return BusinessProfile(
        profile_id="synthetic-scenario",
        is_synthetic=True,
        facts={
            field_id: BusinessFact(
                field_id=field_id,
                value=value,
                status=FactStatus.CONFIRMED,
                requires_confirmation=False,
                source_type="synthetic_demo",
                confirmed_by="demo_user",
            )
        },
    )
