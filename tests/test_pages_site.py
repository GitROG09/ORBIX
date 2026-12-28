import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
ENGINE = DOCS / "engine"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bridge():
    return _load("orbix_web", ENGINE / "orbix_web.py")


def _assess(bridge, answers):
    result = json.loads(bridge.assess(json.dumps(answers)))
    statuses = {item["requirement_id"]: item["status"] for item in result["dossier"]["requirements"]} if result["ok"] else {}
    return result, statuses


SCREENED = {code: "not_applicable" for code in ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")}
NEW_MANUFACTURER = {
    "confirm": True, "application_context": "new_application", "application_date": "2027-01-15",
    "kind_of_business": "general_manufacturing", "annual_turnover": 10_000_000, "turnover_precision": "exact",
    "schedule_1": SCREENED, "schedule_1_reviewer": "Reviewer", "schedule_1_basis": "Test rationale",
}
REGISTRATION = "FSSAI-LR-REGISTRATION-TURNOVER-CANDIDATE"
STATE = "FSSAI-LR-STATE-LICENSE-TURNOVER-CANDIDATE"


def test_pages_engine_copies_match_their_sources(bridge):
    sync = _load("sync_pages_engine", ROOT / "tools" / "sync_pages_engine.py")
    manifest = json.loads((ENGINE / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == {"copied_files": list(sync.COPIED_FILES), "bridge": sync.BRIDGE}
    stale = [name for name in sync.COPIED_FILES if (ENGINE / name).read_bytes() != (ROOT / name).read_bytes()]
    assert stale == [], "Run python tools/sync_pages_engine.py"
    metadata = json.loads((ENGINE / sync.FORM_METADATA).read_text(encoding="utf-8"))
    assert metadata == {**json.loads(bridge.form_metadata()), "catalogue": json.loads(bridge.catalogue_summary())}


def test_pages_site_loads_one_pinned_pyodide_version_on_demand():
    page = (DOCS / "index.html").read_text(encoding="utf-8")
    script = (DOCS / "assets" / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"<script[^>]*pyodide", page, re.IGNORECASE)
    assert re.search(r'const PYODIDE_VERSION = "[0-9.]+";', script)
    assert re.search(r'const PYODIDE_INTEGRITY = "sha384-[A-Za-z0-9+/=]{64}";', script)
    assert (DOCS / ".nojekyll").is_file()


def test_unconfirmed_or_blank_answers_leave_every_requirement_unresolved(bridge):
    for answers in ({}, {**NEW_MANUFACTURER, "confirm": False}):
        result, statuses = _assess(bridge, answers)
        assert result["ok"] and set(statuses.values()) == {"unresolved"}
        assert result["dossier"]["pathway_status"].startswith("Unresolved")
    blank, _ = _assess(bridge, {})
    assert blank["facts"]["annual_turnover"]["source_type"] == "synthetic_demo"
    assert blank["facts"]["annual_turnover"]["relied_upon"] is False


def test_confirmed_answers_produce_source_backed_candidates(bridge):
    _, statuses = _assess(bridge, NEW_MANUFACTURER)
    assert statuses[REGISTRATION] == "conditional" and statuses[STATE] == "inapplicable"
    _, statuses = _assess(bridge, {**NEW_MANUFACTURER, "annual_turnover": 200_000_000})
    assert statuses[REGISTRATION] == "inapplicable" and statuses[STATE] == "conditional"


def test_approximate_turnover_and_unreviewed_schedule_are_not_relied_upon(bridge):
    result, statuses = _assess(bridge, {**NEW_MANUFACTURER, "turnover_precision": "approximate"})
    assert statuses[REGISTRATION] == statuses[STATE] == "unresolved"
    assert result["facts"]["annual_turnover"]["relied_upon"] is False
    _, statuses = _assess(bridge, {**NEW_MANUFACTURER, "schedule_1_reviewer": ""})
    assert statuses[REGISTRATION] == "unresolved"
    partial = {**NEW_MANUFACTURER, "schedule_1": {"I": "not_applicable", "II": "not_applicable"}}
    result, statuses = _assess(bridge, partial)
    assert result["facts"]["schedule_1_screen"]["relied_upon"] is False and statuses[REGISTRATION] == "unresolved"
    assert result["schedule_1_unresolved"] == list(SCREENED)[2:]


def test_invalid_answers_are_rejected(bridge):
    result, _ = _assess(bridge, {**NEW_MANUFACTURER, "application_date": "2026-13-40"})
    assert result == {"ok": False, "error": "application_date must be a valid YYYY-MM-DD date."}
    result, _ = _assess(bridge, {**NEW_MANUFACTURER, "annual_turnover": -1})
    assert result["ok"] is False


def test_turnover_what_if_preserves_the_original_answers(bridge):
    result = json.loads(bridge.compare_turnover(json.dumps(NEW_MANUFACTURER), 200_000_000))
    changes = {item["requirement_id"]: (item["before"], item["after"]) for item in result["requirement_changes"]}
    assert changes == {REGISTRATION: ("conditional", "inapplicable"), STATE: ("inapplicable", "conditional")}
    assert result["original_profile_preserved"] is True
    blocked = json.loads(bridge.compare_turnover(json.dumps({**NEW_MANUFACTURER, "turnover_precision": "approximate"}), 1))
    assert blocked["ok"] is False and "Resolve it first" in blocked["error"]


def test_form_choices_come_from_the_engine(bridge):
    metadata = json.loads(bridge.form_metadata())
    assert metadata["kinds_of_business"] == ["general_manufacturing", "grains_cereals_pulses_milling"]
    assert [item["code"] for item in metadata["schedule_1_criteria"]] == list(SCREENED)
    assert metadata["application_contexts"] == ["new_application", "existing_fbo"]
    reference = metadata["schedule_1_reference"]
    assert reference["url"].startswith("https://www.fssai.gov.in/") and "Schedule 1" in reference["section"]


def test_uncovered_kind_of_business_is_outside_the_catalogue_not_a_conclusion(bridge):
    result, statuses = _assess(bridge, {**NEW_MANUFACTURER, "kind_of_business": "catering"})
    coverage = result["coverage"]
    assert coverage["kind_covered"] is False
    assert REGISTRATION in coverage["outside_catalogue_requirements"]
    assert "FSSAI-LR-SCHEDULE-1-CENTRAL-CANDIDATE" not in coverage["outside_catalogue_requirements"]
    assert statuses[REGISTRATION] == "inapplicable"
    covered, _ = _assess(bridge, NEW_MANUFACTURER)
    assert covered["coverage"]["kind_covered"] is True and covered["coverage"]["outside_catalogue_requirements"] == []
    unconfirmed, statuses = _assess(bridge, {**NEW_MANUFACTURER, "kind_of_business": "catering", "confirm": False})
    assert unconfirmed["coverage"]["outside_catalogue_requirements"] == [] and statuses[REGISTRATION] == "unresolved"


def test_next_actions_reuse_the_app_clarification_questions(bridge):
    blank, _ = _assess(bridge, {})
    questions = " ".join(action["question"] for action in blank["next_actions"])
    assert "new licence/registration application or an existing FBO" in questions
    assert "exact FoSCoS manufacturer kind of business" in questions
    assert all(action["requirement_ids"] for action in blank["next_actions"])
    confirmed, _ = _assess(bridge, NEW_MANUFACTURER)
    assert confirmed["next_actions"] == []
