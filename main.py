import json
from typing import Any

from nicegui import ui

from orbix.catalog import load_catalog, load_demo_profile
from orbix.database import ProfileRepository
from orbix.domain import (
    BusinessFact,
    BusinessProfile,
    FactStatus,
    RequirementStatus,
    evaluate_rules,
)
from orbix.dossier import build_dossier
from orbix.scenario import compare_scenario

repository = ProfileRepository()


def catalog_state():
    initial_profile = load_demo_profile()
    profile = repository.load_or_create(initial_profile)
    rules, sources = load_catalog()
    return profile, rules, sources


def parse_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def display_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def page_shell(active: str, title: str, content) -> None:
    ui.add_head_html(
        """
        <style>
          body { background: #071426; color: #E2E8F0; }
          .orbix-card { background: #123B63; border: 1px solid #244c70; }
          .orbix-muted { color: #a6b8ca; }
        </style>
        """
    )
    with ui.left_drawer(value=True).props("width=250").classes(
        "bg-[#071426] border-r border-[#244c70]"
    ):
        ui.label("◉ ORBIX").classes("text-2xl font-bold text-cyan-300 px-4 py-6")
        for label, route in [
            ("Overview", "/"),
            ("Business Identity", "/identity"),
            ("Regulatory Intelligence", "/intelligence"),
            ("Evidence Centre", "/evidence"),
            ("Scenario Simulator", "/simulate"),
            ("Readiness Dossier", "/dossier"),
            ("Audit Trail", "/audit"),
            ("Settings", "/settings"),
        ]:
            ui.link(label, route).classes(
                "block px-4 py-3 rounded "
                + ("bg-[#123B63] text-cyan-200" if route == active else "text-slate-300")
            )
    with ui.column().classes("w-full max-w-6xl mx-auto p-8 gap-6"):
        ui.label(title).classes("text-3xl font-semibold")
        content()


def status_counts(evaluations) -> dict[RequirementStatus, int]:
    return {
        status: sum(item.status is status for item in evaluations)
        for status in RequirementStatus
    }


@ui.page("/")
def overview() -> None:
    profile, rules, sources = catalog_state()
    evaluations = evaluate_rules(profile, rules, sources)
    counts = status_counts(evaluations)

    def content():
        ui.label("Intelligence that connects the dots.").classes("text-lg orbix-muted")
        with ui.card().classes("w-full orbix-card"):
            ui.label("Journey configuration required").classes(
                "text-xl font-medium text-cyan-200"
            )
            ui.label(
                "The organizer’s task pack is not available yet. No journey-specific "
                "requirements have been invented. An empty catalogue is not a finding "
                "that requirements are inapplicable."
            ).classes("orbix-muted")
        with ui.row().classes("w-full gap-4 flex-wrap"):
            metrics = [
                ("Profile facts", len(profile.facts)),
                ("Confirmed facts", sum(
                    fact.status is FactStatus.CONFIRMED for fact in profile.facts.values()
                )),
                ("Configured rules", len(rules)),
                ("Verified sources", sum(
                    source.verification_status.value == "verified" for source in sources
                )),
            ]
            for label, value in metrics:
                with ui.card().classes("orbix-card min-w-48"):
                    ui.label(label).classes("orbix-muted")
                    ui.label(str(value)).classes("text-2xl")
        with ui.card().classes("w-full orbix-card"):
            ui.label(f"Profile {profile.profile_id} · Version {profile.profile_version}")
            if not evaluations:
                ui.label("No regulatory status is available until a verified rule catalogue is configured.")
            else:
                ui.label(" · ".join(f"{key.value.title()}: {value}" for key, value in counts.items()))

    page_shell("/", "Overview", content)


@ui.page("/identity")
def identity() -> None:
    profile, _, _ = catalog_state()

    def confirm_fact(field_id: str) -> None:
        facts = dict(profile.facts)
        facts[field_id] = facts[field_id].model_copy(
            update={"status": FactStatus.CONFIRMED, "requires_confirmation": False}
        )
        saved = repository.save(
            profile.model_copy(update={"facts": facts}),
            "business_fact_confirmed",
            {"field_id": field_id},
        )
        ui.notify(f"Fact confirmed in profile version {saved.profile_version}", type="positive")
        ui.navigate.to("/identity")

    def content():
        ui.label("Only confirmed facts can trigger deterministic rules.").classes("orbix-muted")
        with ui.card().classes("w-full orbix-card"):
            business_name = ui.input(
                "Business name", value=profile.business_name or ""
            ).classes("w-full")

            def save_business_name() -> None:
                updated = profile.model_copy(
                    update={"business_name": business_name.value.strip() or None}
                )
                saved = repository.save(
                    updated,
                    "business_name_updated",
                    {"field": "business_name"},
                )
                ui.notify(f"Saved profile version {saved.profile_version}", type="positive")
                ui.navigate.to("/identity")

            ui.button("Save business name", on_click=save_business_name).props("color=cyan")

        with ui.card().classes("w-full orbix-card"):
            ui.label("Add or update a business fact").classes("text-lg font-medium")
            field_id_input = ui.input("Field identifier", placeholder="Use the organizer’s field name").classes("w-full")
            value_input = ui.input(
                "Fact value",
                placeholder='Text, a number, true/false, or JSON (e.g. 12)',
            ).classes("w-full")
            confirmed_input = ui.checkbox(
                "I confirm this value and want it used in rule evaluation"
            )

            def save_fact() -> None:
                field_id = field_id_input.value.strip()
                raw_value = value_input.value.strip()
                if not field_id:
                    ui.notify("Enter a field identifier.", type="warning")
                    return
                if not raw_value:
                    ui.notify(
                        "Enter a fact value; use JSON null only when that is the actual value.",
                        type="warning",
                    )
                    return
                value = parse_value(raw_value)
                status = (
                    FactStatus.CONFIRMED
                    if confirmed_input.value
                    else FactStatus.EXTRACTED
                )
                fact = BusinessFact(
                    field_id=field_id,
                    value=value,
                    status=status,
                    source_type="user",
                    requires_confirmation=status is not FactStatus.CONFIRMED,
                )
                facts = dict(profile.facts)
                facts[field_id] = fact
                saved = repository.save(
                    profile.model_copy(update={"facts": facts}),
                    "business_fact_updated",
                    {"field_id": field_id, "status": status.value},
                )
                ui.notify(f"Saved profile version {saved.profile_version}", type="positive")
                ui.navigate.to("/identity")

            ui.button("Save fact", on_click=save_fact).props("color=cyan")

        ui.label(f"Profile version {profile.profile_version}").classes("text-lg font-medium")
        if not profile.facts:
            ui.label(
                "No facts have been entered. Use organizer-defined fields when the task pack is available."
            ).classes("orbix-muted")
        for field_id, fact in profile.facts.items():
            with ui.card().classes("w-full orbix-card"):
                with ui.row().classes("w-full items-center justify-between"):
                    with ui.column():
                        ui.label(field_id).classes("font-semibold")
                        ui.label(display_value(fact.value)).classes("orbix-muted")
                        ui.label(f"Status: {fact.status.value} · Source: {fact.source_type}")
                    if fact.status is FactStatus.EXTRACTED:
                        ui.button(
                            "Confirm this value",
                            on_click=lambda field_id=field_id: confirm_fact(field_id),
                        ).props("outline color=cyan")
                    elif fact.status in (FactStatus.AMBIGUOUS, FactStatus.CONTRADICTORY):
                        ui.label(
                            "Resolve this value using the reviewed fact form above; it is not confirmed automatically."
                        ).classes("orbix-muted")

    page_shell("/identity", "Business Identity", content)


@ui.page("/intelligence")
def intelligence() -> None:
    profile, rules, sources = catalog_state()
    evaluations = evaluate_rules(profile, rules, sources)

    def content():
        ui.label(f"{len(rules)} rules · {len(sources)} sources").classes("orbix-muted")
        if not rules:
            ui.label(
                "No regulatory conclusions are available. Add only source-backed rules "
                "to data/rules.json and verified references to data/sources.json."
            ).classes("orbix-muted")
        for item in evaluations:
            with ui.card().classes("w-full orbix-card"):
                ui.label(f"{item.requirement_id} · {item.status.value}").classes("font-semibold")
                ui.label(item.description)
                ui.label(" · ".join(item.reasons)).classes("orbix-muted")
                ui.label(f"Facts: {', '.join(item.fact_fields) or 'None'}")
                ui.label(f"Sources: {', '.join(item.source_ids) or 'None'}").classes("orbix-muted")

    page_shell("/intelligence", "Regulatory Intelligence", content)


@ui.page("/evidence")
def evidence() -> None:
    _, rules, _ = catalog_state()

    def content():
        ui.label(
            "Document checklist and matching depend on the organizer’s official journey and its "
            "source-backed document requirements. No upload is accepted until supported formats "
            "and retention rules are defined."
        ).classes("orbix-muted")
        ui.label(f"Configured requirements: {len(rules)}")

    page_shell("/evidence", "Evidence Centre", content)


@ui.page("/simulate")
def simulate() -> None:
    profile, rules, sources = catalog_state()

    def content():
        ui.label(
            "Edit proposed values below. The saved profile remains unchanged. "
            "Confirm the proposed facts before they can affect rule evaluation."
        ).classes("orbix-muted")
        if not profile.facts:
            ui.label("Add profile facts first.").classes("orbix-muted")
            return

        proposed_inputs = {}
        for field_id, fact in profile.facts.items():
            proposed_inputs[field_id] = ui.input(
                field_id,
                value=display_value(fact.value),
            ).classes("w-full")
        confirm_proposal = ui.checkbox(
            "I confirm the proposed values for this simulation"
        )
        output = ui.column().classes("w-full gap-3")

        def run_scenario() -> None:
            try:
                proposed_facts = {}
                for field_id, input_control in proposed_inputs.items():
                    proposed_value = parse_value(input_control.value.strip())
                    current_value = profile.facts[field_id].value
                    if proposed_value == current_value:
                        continue
                    status = (
                        FactStatus.CONFIRMED
                        if confirm_proposal.value
                        else FactStatus.EXTRACTED
                    )
                    proposed_facts[field_id] = BusinessFact(
                        field_id=field_id,
                        value=proposed_value,
                        status=status,
                        source_type="scenario",
                        requires_confirmation=status is not FactStatus.CONFIRMED,
                    )
                if not proposed_facts:
                    ui.notify("No changed values to compare.", type="warning")
                    return
                result = compare_scenario(profile, proposed_facts, rules, sources)
                repository.record_event(
                    "scenario_evaluated",
                    profile.profile_id,
                    profile.profile_version,
                    {"changed_fields": result.changed_fields},
                )
                output.clear()
                with output:
                    ui.label(f"Changed facts: {', '.join(result.changed_fields)}")
                    if not result.requirement_changes:
                        ui.label(
                            "No requirement status changes were found. If no verified rules are "
                            "configured, this is not evidence that the journey is unaffected."
                        ).classes("orbix-muted")
                    for change in result.requirement_changes:
                        with ui.card().classes("w-full orbix-card"):
                            ui.label(
                                f"{change.requirement_id}: {change.before.value} → {change.after.value}"
                            )
                ui.notify("Scenario compared; the saved profile was not changed.", type="positive")
            except ValueError as error:
                ui.notify(f"Scenario could not be evaluated: {error}", type="negative")

        ui.button("Compare scenario", on_click=run_scenario).props("color=cyan")

    page_shell("/simulate", "Scenario Simulator", content)


@ui.page("/dossier")
def dossier_page() -> None:
    profile, rules, sources = catalog_state()
    dossier = build_dossier(profile, rules, sources)
    counts = status_counts(dossier.requirements)

    def content():
        ui.label(
            f"Profile {dossier.profile_id} · Version {dossier.profile_version}"
        ).classes("orbix-muted")
        ui.label(
            "Draft only. This is not an official determination, legal advice, or a government submission."
        )
        with ui.card().classes("w-full orbix-card"):
            ui.label(dossier.business_name or "Business name not provided")
            ui.label(f"Unconfirmed facts: {', '.join(dossier.missing_or_unconfirmed_facts) or 'None'}")
            ui.label(" · ".join(f"{key.value.title()}: {value}" for key, value in counts.items()))
        if not dossier.requirements:
            ui.label("No readiness findings can be generated until a verified journey is configured.")
        for item in dossier.requirements:
            with ui.card().classes("w-full orbix-card"):
                ui.label(f"{item.requirement_id}: {item.status.value}").classes("font-semibold")
                ui.label(" · ".join(item.reasons))
                ui.label(f"Sources: {', '.join(item.source_ids) or 'None'}").classes("orbix-muted")
        ui.label("Limitations").classes("text-lg font-medium")
        for limitation in dossier.limitations:
            ui.label(f"• {limitation}").classes("orbix-muted")

    page_shell("/dossier", "Readiness Dossier", content)


@ui.page("/audit")
def audit() -> None:
    events = repository.list_events()

    def content():
        if not events:
            ui.label("No actions have been recorded.")
        for event in events:
            with ui.card().classes("w-full orbix-card"):
                ui.label(
                    f"{event['event_type']} · {event['created_at']}"
                ).classes("font-semibold")
                ui.label(
                    f"Profile {event['profile_id']} · Version {event['profile_version']}"
                )
                ui.label(json.dumps(event["details"], ensure_ascii=False)).classes("orbix-muted")

    page_shell("/audit", "Audit Trail", content)


@ui.page("/settings")
def settings() -> None:
    _, rules, sources = catalog_state()

    def content():
        ui.label("Current configuration").classes("text-lg font-medium")
        ui.label(f"{len(rules)} rules · {len(sources)} sources")
        ui.label("Configuration files").classes("text-lg font-medium")
        ui.label("data/demo_profile.json — initial profile template")
        ui.label("data/rules.json — verified deterministic rule catalogue")
        ui.label("data/sources.json — official or organizer-provided source records")
        ui.label(
            "The live profile is versioned in SQLite under data/orbix.sqlite3. "
            "Do not enter real personal data until the prototype’s privacy and retention policy is defined."
        ).classes("orbix-muted")

    page_shell("/settings", "Settings", content)


ui.run(title="ORBIX", dark=True, reload=False)
