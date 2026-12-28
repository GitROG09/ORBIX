"""Browser bridge for the ORBIX GitHub Pages demo.

It records form answers as profile facts in the same way the ORBIX app does,
calls the unchanged ORBIX engine, and labels results that fall outside the
catalogue's coverage. It contains no regulatory logic of its own.
"""

import json
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from orbix.catalog import load_catalog, load_demo_profile
from orbix.domain import (
    ApplicationContext,
    BusinessFact,
    BusinessProfile,
    FactStatus,
    Schedule1Assessment,
    Schedule1Criterion,
    Schedule1State,
)
from orbix.dossier import ReadinessDossier, build_dossier
from orbix.scenario import compare_scenario
from orbix.workflows import build_clarification_issues

RULES, SOURCES = load_catalog()
TEMPLATE = load_demo_profile()
RULE_FIELDS = ("application_context", "application_date", "kind_of_business", "annual_turnover", "schedule_1_screen")
COVERED_KINDS = sorted({
    condition.value
    for rule in RULES for condition in rule.conditions
    if condition.field_id == "kind_of_business" and condition.operator.value == "eq"
})
KIND_DEPENDENT_RULES = sorted(
    rule.requirement_id for rule in RULES
    if any(condition.field_id == "kind_of_business" for condition in rule.conditions)
)


def _fact(field_id: str, value: Any, *, confirmed: bool, qualifier: str | None = None,
          confirmed_by: str | None = "user") -> BusinessFact:
    now = datetime.now(timezone.utc)
    old = TEMPLATE.facts.get(field_id)
    return BusinessFact(
        fact_id=old.fact_id if old else f"web-demo-{field_id}",
        field_id=field_id,
        value=value,
        value_qualifier=qualifier,
        status=FactStatus.CONFIRMED if confirmed else FactStatus.EXTRACTED,
        source_type="user",
        requires_confirmation=not confirmed,
        recorded_at=now,
        confirmed_at=now if confirmed else None,
        confirmed_by=confirmed_by if confirmed else None,
    )


def _turnover(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError("Annual turnover must be a non-negative number of rupees.")
    return int(value) if float(value).is_integer() else value


def build_profile(answers: dict[str, Any]) -> BusinessProfile:
    confirm = answers.get("confirm") is True
    facts = dict(TEMPLATE.facts)
    for field_id in ("application_context", "application_date", "kind_of_business"):
        value = answers.get(field_id)
        if isinstance(value, str) and value.strip():
            facts[field_id] = _fact(field_id, value.strip(), confirmed=confirm)
    if answers.get("annual_turnover") is not None:
        value = _turnover(answers["annual_turnover"])
        if answers.get("turnover_precision") == "approximate":
            # An approximate amount stays a candidate; ORBIX never relies on it.
            facts["annual_turnover"] = _fact("annual_turnover", value, confirmed=False, qualifier="approximate")
        else:
            facts["annual_turnover"] = _fact("annual_turnover", value, confirmed=confirm, qualifier="exact")
    reviewer = str(answers.get("schedule_1_reviewer") or "").strip() or None
    basis = str(answers.get("schedule_1_basis") or "").strip() or None
    screen = {
        criterion.value: Schedule1Assessment(
            state=Schedule1State(state), reviewed_by=reviewer, support=basis,
        ).model_dump(mode="json")
        for criterion in Schedule1Criterion
        if (state := (answers.get("schedule_1") or {}).get(criterion.value, "unreviewed")) != "unreviewed"
    }
    if screen:
        facts["schedule_1_screen"] = _fact("schedule_1_screen", screen, confirmed=confirm, confirmed_by=reviewer)
    return TEMPLATE.model_copy(update={"facts": facts})


def _error(error: Exception) -> str:
    if isinstance(error, ValidationError):
        message = "; ".join(item["msg"].removeprefix("Value error, ") for item in error.errors())
    else:
        message = str(error)
    return json.dumps({"ok": False, "error": message})


def _fact_summary(profile: BusinessProfile) -> dict[str, Any]:
    summary = {}
    for field_id in RULE_FIELDS:
        fact = profile.facts.get(field_id)
        # Rules read Schedule 1 through its derived match values, which need a complete screen or a confirmed match.
        relied, _ = profile.confirmed_value("schedule_1_matches" if field_id == "schedule_1_screen" else field_id)
        summary[field_id] = {
            "value": None if fact is None else fact.value,
            "status": "missing" if fact is None or fact.value in (None, {}) else fact.status.value,
            "qualifier": None if fact is None else fact.value_qualifier,
            "source_type": None if fact is None else fact.source_type,
            "relied_upon": relied,
        }
    return summary


def _coverage(profile: BusinessProfile) -> dict[str, Any]:
    fact = profile.facts.get("kind_of_business")
    provided = fact.value if fact is not None and isinstance(fact.value, str) and fact.value.strip() else None
    relied, value = profile.confirmed_value("kind_of_business")
    return {
        "kind_of_business": provided,
        "kind_covered": None if provided is None else provided in COVERED_KINDS,
        "covered_kinds": COVERED_KINDS,
        # The engine still evaluated these rules, but no candidate rule exists for the
        # confirmed kind of business, so their result is not a regulatory conclusion.
        "outside_catalogue_requirements": KIND_DEPENDENT_RULES if relied and value not in COVERED_KINDS else [],
    }


def _next_actions(profile: BusinessProfile, dossier: ReadinessDossier) -> list[dict[str, Any]]:
    """The ORBIX app's clarification questions for facts that the candidate rules depend on."""
    actions: list[dict[str, Any]] = []
    for issue in build_clarification_issues(profile, dossier.requirements, SOURCES):
        question = issue.recommended_question
        if issue.related_requirement_ids and question and all(action["question"] != question for action in actions):
            actions.append({
                "question": question,
                "reason": issue.description,
                "requirement_ids": issue.related_requirement_ids,
            })
    return actions


def assess(answers_json: str) -> str:
    """Return the ORBIX readiness dossier for the submitted answers as JSON."""
    try:
        answers = json.loads(answers_json)
        profile = build_profile(answers)
        dossier = build_dossier(profile, RULES, SOURCES, assessment_date=answers.get("assessment_date") or None)
    except (ValueError, TypeError) as error:
        return _error(error)
    return json.dumps({
        "ok": True,
        "dossier": dossier.model_dump(mode="json"),
        "facts": _fact_summary(profile),
        "schedule_1_unresolved": profile.schedule_1_unresolved(),
        "coverage": _coverage(profile),
        "next_actions": _next_actions(profile, dossier),
    })


def compare_turnover(answers_json: str, turnover: Any) -> str:
    """Compare the current answers with a hypothetical exact, confirmed turnover."""
    try:
        answers = json.loads(answers_json)
        profile = build_profile(answers)
        before = profile.model_dump_json()
        proposed = {"annual_turnover": _fact("annual_turnover", _turnover(turnover), confirmed=True, qualifier="exact")}
        result = compare_scenario(profile, proposed, RULES, SOURCES, assessment_date=answers.get("assessment_date") or None)
    except (ValueError, TypeError) as error:
        return _error(error)
    descriptions = {rule.requirement_id: rule.description for rule in RULES}
    return json.dumps({
        "ok": True,
        "changed_fields": result.changed_fields,
        "requirement_changes": [
            {**change.model_dump(mode="json"), "description": descriptions[change.requirement_id]}
            for change in result.requirement_changes
        ],
        "newly_unresolved": result.newly_unresolved_requirements,
        "unchanged_count": len(result.unchanged_requirements),
        "original_profile_preserved": profile.model_dump_json() == before,
    })


def catalogue_summary() -> str:
    statuses: dict[str, int] = {}
    for source in SOURCES:
        statuses[source.verification_status.value] = statuses.get(source.verification_status.value, 0) + 1
    return json.dumps({
        "rules": len(RULES), "sources": len(SOURCES), "source_statuses": statuses,
        "requirement_ids": [rule.requirement_id for rule in RULES],
    })


def _schedule_1_reference() -> dict[str, str] | None:
    sources = {source.source_id: source for source in SOURCES}
    for rule in RULES:
        if any(condition.field_id == "schedule_1_matches" for condition in rule.conditions):
            for source_id in rule.source_ids:
                section = rule.source_sections.get(source_id, "")
                source = sources.get(source_id)
                if "Schedule 1" in section and source is not None and source.official_url:
                    return {"title": source.title, "url": source.official_url, "section": section}
    return None


def form_metadata() -> str:
    """Form choices taken from the engine and catalogue rather than repeated in the page."""
    return json.dumps({
        "application_contexts": [context.value for context in ApplicationContext],
        "kinds_of_business": COVERED_KINDS,
        "schedule_1_criteria": [
            {"code": criterion.value, "name": criterion.name.replace("_", " ").capitalize()}
            for criterion in Schedule1Criterion
        ],
        "schedule_1_states": [state.value for state in Schedule1State],
        "schedule_1_reference": _schedule_1_reference(),
    })
