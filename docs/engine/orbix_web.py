"""Browser bridge for the ORBIX GitHub Pages demo.

It records form answers as profile facts in the same way the ORBIX app does and
calls the unchanged ORBIX engine. It contains no regulatory logic of its own.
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
from orbix.dossier import build_dossier
from orbix.scenario import compare_scenario

RULES, SOURCES = load_catalog()
TEMPLATE = load_demo_profile()
RULE_FIELDS = ("application_context", "application_date", "kind_of_business", "annual_turnover", "schedule_1_screen")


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
        relied, _ = profile.confirmed_value(field_id)
        summary[field_id] = {
            "value": None if fact is None else fact.value,
            "status": "missing" if fact is None or fact.value in (None, {}) else fact.status.value,
            "qualifier": None if fact is None else fact.value_qualifier,
            "relied_upon": relied,
        }
    return summary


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
    return json.dumps({"rules": len(RULES), "sources": len(SOURCES), "source_statuses": statuses})


def form_metadata() -> str:
    """Form choices taken from the engine and catalogue rather than repeated in the page."""
    kinds = sorted({
        condition.value
        for rule in RULES for condition in rule.conditions
        if condition.field_id == "kind_of_business" and condition.operator.value == "eq"
    })
    return json.dumps({
        "application_contexts": [context.value for context in ApplicationContext],
        "kinds_of_business": kinds,
        "schedule_1_criteria": [
            {"code": criterion.value, "name": criterion.name.replace("_", " ").capitalize()}
            for criterion in Schedule1Criterion
        ],
        "schedule_1_states": [state.value for state in Schedule1State],
    })
