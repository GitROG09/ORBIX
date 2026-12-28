from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import uuid4

from nicegui import ui

from orbix.catalog import (
    get_data_dir,
    apply_source_overrides,
    load_catalog,
    load_demo_profile,
)
from orbix.conversation_ui import ConversationPanelLifecycle, active_conversation_available, conversation_panel
from orbix.database import ProfileRepository, ProfileVersionConflictError, UnresolvedFactConflictError
from orbix.demo import (
    DEMO_SCENARIOS,
    format_condition_evaluation,
    run_demo_scenario,
)
from orbix.domain import (
    AssessmentOnHoldError,
    BusinessFact,
    BusinessProfile,
    EvidenceStatus,
    FactStatus,
    RequirementStatus,
    Schedule1Assessment,
    Schedule1Criterion,
    Schedule1Screen,
    Schedule1State,
    SourceKind,
    SourceVerificationStatus,
    assessment_type_label,
    current_assessment_date,
    evaluate_rules,
    resolve_assessment_date,
)
from orbix.evidence import (
    MAX_UPLOAD_BYTES,
    CandidateFact,
    EvidenceRecord,
    EvidenceService,
    extract_candidate_facts,
    prepare_evidence_candidate,
    resolve_evidence_conflict,
)
from orbix.exports import (
    dossier_json_bytes,
    dossier_pdf_bytes,
    synthetic_document_pdf,
    synthetic_document_types,
)
from orbix.fact_extraction import parse_typed_transcript
from orbix.fact_extraction import (
    analyze_turnover_correction, correction_target_fields, has_correction,
    parse_constitution_correction,
)
from orbix.performance import MeasuredOperation
from orbix.profile_onboarding import ProfileOnboarding
from orbix.profile_store import ProfileAccessError, TabProfileAccess, TabProfileFoundation
from orbix.profile_tab import (
    clear_active_selection, list_profile_accesses, restore_profile_access, select_profile_access,
    store_profile_access,
)
from orbix.scoped_voice_ui import scoped_voice_controls
from orbix.scoped_evidence_ui import EvidencePanelLifecycle, scoped_evidence_panel
from orbix.providers import browser_speech_outcome, provider_status
from orbix.scenario import compare_scenario
from orbix.review_center import group_review_facts, recent_correction_decisions, review_summary
from orbix.dossier import TEST_FIXTURE_WARNING, build_dossier
from orbix.workflows import (
    ClarificationCase,
    ClarificationIssue,
    DuplicateTranscriptCandidate,
    SYNTHETIC_DEMO_REVIEW_FIELDS,
    build_clarification_issues,
    build_mock_draft,
    format_inr,
    fact_review_anchor,
    prepare_candidate_review,
    prepare_fact_review,
    prepare_transcript_candidate,
    render_mock_clarification_request,
    resolve_transcript_conflict,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("orbix")

tls_certfile = os.environ.get("ORBIX_TLS_CERTFILE")
tls_keyfile = os.environ.get("ORBIX_TLS_KEYFILE")
if bool(tls_certfile) != bool(tls_keyfile):
    raise RuntimeError("Both ORBIX_TLS_CERTFILE and ORBIX_TLS_KEYFILE are required for HTTPS.")
tls_options = (
    {"ssl_certfile": tls_certfile, "ssl_keyfile": tls_keyfile}
    if tls_certfile and tls_keyfile else {}
)
DATA_DIR = get_data_dir()
database_path = DATA_DIR / "orbix.sqlite3"
repository: ProfileRepository
profile_template: BusinessProfile
evidence_service: EvidenceService
onboarding: ProfileOnboarding
try:
    repository = ProfileRepository(database_path)
except ProfileAccessError:
    scoped_database = True
    TEST_FIXTURE_MODE = os.environ.get("ORBIX_TEST_FIXTURE") == "1"
    configured_rules, configured_sources = [], []
    onboarding = ProfileOnboarding(TabProfileFoundation(database_path))
else:
    scoped_database = False
    profile_template = load_demo_profile()
    initial_profile = repository.load_or_create(profile_template)
    TEST_FIXTURE_MODE = os.environ.get("ORBIX_TEST_FIXTURE") == "1" or any(
        fact.source_type == "test_fixture"
        for profile in (profile_template, initial_profile) for fact in profile.facts.values()
    )
    configured_rules, configured_sources = load_catalog()
    repository.sync_source_catalog(configured_sources)
    evidence_service = EvidenceService(repository, DATA_DIR / "evidence")


def catalog_state() -> tuple[BusinessProfile, list, list]:
    profile = repository.load_latest(profile_template.profile_id)
    if profile is None:
        profile = repository.load_or_create(profile_template)
    rules, sources = load_catalog()
    sources = apply_source_overrides(sources, repository.list_source_overrides())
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


def page_shell(active: str, title: str, content: Callable[[], None]) -> None:
    ui.add_head_html(
        """
        <style>
          :root { --orbix-ink: #173c3b; --orbix-muted: #526966; --orbix-teal: #006a60;
            --orbix-border: #dce7e1; --orbix-bg: #f7f8f3; }
          body, .q-page, .q-layout { background: var(--orbix-bg) !important; color: var(--orbix-ink); }
          .orbix-header { background: #fff; color: var(--orbix-ink); border-bottom: 1px solid var(--orbix-border); }
          .orbix-drawer { background: #fff; color: var(--orbix-ink); border-right: 1px solid var(--orbix-border); }
          .orbix-brand-mark { background: #d6f1e8; color: #006a60; border-radius: 12px;
            width: 38px; height: 38px; display: flex; align-items: center; justify-content: center; }
          .orbix-nav-label { color: #56716c; letter-spacing: .12em; font-size: .68rem;
            font-weight: 700; text-transform: uppercase; }
          .orbix-nav-link { display: flex; align-items: center; gap: 12px; width: 100%;
            min-height: 48px; padding: 10px 12px; border-radius: 10px; text-decoration: none;
            color: #405d58; transition: background .15s, color .15s; }
          .orbix-nav-link:hover, .orbix-nav-link:focus-visible { background: #edf7f2; color: #00564f; }
          .orbix-nav-link.active { background: #ddf2e9; color: #00564f; font-weight: 700; }
          .orbix-tools .q-item { min-height: 48px; padding: 8px 12px; color: #405d58; }
          .orbix-tools .q-item__section--avatar { min-width: 32px; }
          .orbix-tools .q-item__section--main { flex: 1 1 auto; }
          .orbix-card { background: #fff; color: var(--orbix-ink); border: 1px solid var(--orbix-border);
            border-radius: 18px; box-shadow: 0 5px 20px rgba(32, 71, 58, .05); }
          .orbix-muted { color: var(--orbix-muted); }
          .orbix-status { border-radius: 9999px; padding: 2px 10px; }
          .orbix-eyebrow { color: #006a60; font-size: .7rem; font-weight: 700;
            letter-spacing: .12em; text-transform: uppercase; }
          .orbix-hero { background: linear-gradient(115deg, #e1f4eb, #f8faf2);
            border: 1px solid #cce6d8; border-radius: 24px; padding: 32px; }
          .orbix-dashboard-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
            gap: 16px; width: 100%; }
          .orbix-dashboard-grid > * { min-width: 0; }
          .orbix-stat { padding: 20px; gap: 12px; }
          .orbix-stat-link { display: block; color: inherit; text-decoration: none; min-width: 0; }
          .orbix-stat-link .orbix-card { height: 100%; }
          .orbix-stat-link:hover .orbix-card { border-color: #82bca9; box-shadow: 0 7px 22px rgba(32,71,58,.12); }
          .orbix-primary-link { display: inline-flex; align-items: center; min-height: 48px;
            padding: 10px 18px; border-radius: 10px; background: #006a60; color: #fff;
            font-weight: 700; text-decoration: none; }
          .orbix-primary-link:hover { background: #00564f; color: #fff; }
          .orbix-review-row { padding: 14px; gap: 6px; border-radius: 12px; box-shadow: none; }
          .orbix-review-group .q-item { min-height: 52px; }
          .orbix-example { background: #f1f5f2; border-left: 4px solid #879f92; padding: 8px 12px; }
          .orbix-listening { color: #006a60; font-weight: 700; }
          .orbix-stat-icon { background: #e1f3eb; color: #006a60; border-radius: 10px;
            padding: 8px; }
          .orbix-action-link, a { color: #00685e; font-weight: 600; }
          .orbix-action-link { text-decoration: none; }
          .orbix-action-link:hover { text-decoration: underline; }
          .orbix-next-item { border-top: 1px solid var(--orbix-border); padding: 12px 0; }
          .orbix-alert { background: #fff5db; border: 1px solid #ead29a; color: #624408;
            border-radius: 12px; padding: 12px 16px; }
          .orbix-test-warning { background: #fff0ef; border: 2px solid #a72c23; color: #761c16;
            border-radius: 8px; padding: 10px 14px; font-weight: 700; }
          .orbix-test-badge { background: #fff0ef; border: 1px solid #a72c23; color: #761c16;
            border-radius: 6px; padding: 4px 8px; font-size: .75rem; font-weight: 700; }
          .text-amber-200, .text-cyan-100, .text-cyan-200, .text-teal-200 { color: #72500a !important; }
          .bg-cyan { background: #006a60 !important; color: white !important; }
          .text-cyan { color: #006a60 !important; }
          .bg-slate-700 { background: #e4f2ee !important; color: #173c3b !important; }
          .bg-teal-900, [class~="bg-[#0b2b48]"] { background: #f1f7f3 !important; color: #173c3b !important; }
          .q-btn { min-height: 44px; }
          .orbix-header .q-btn, .orbix-mobile-close { min-width: 44px !important; min-height: 44px !important; }
          .q-field { max-width: 100%; }
          :focus-visible { outline: 3px solid #b67a15 !important; outline-offset: 3px; }
          .orbix-main { min-width: 0; overflow-wrap: anywhere; }
          .orbix-review-value { font-size: 1.3rem; font-weight: 700; }
          .orbix-bubble { padding: 14px 16px; border-radius: 16px; line-height: 1.5; }
          .orbix-chat-window { height: calc(100dvh - 190px); min-height: 700px;
            display: flex; flex-direction: column; flex-wrap: nowrap; gap: 8px; }
          .orbix-chat-scroll { flex: 1 1 0; min-height: 80px; overflow-y: auto;
            overscroll-behavior: contain; flex-wrap: nowrap; }
          .orbix-chat-window > .orbix-muted:empty { display: none; }
          .orbix-chat-user, .orbix-chat-assistant { max-width: min(85%, 640px); overflow-wrap: anywhere; }
          .orbix-chat-user { background: #d7eee6; color: #173c3b; border-bottom-right-radius: 4px; }
          .orbix-chat-assistant { background: #f0f5f2; color: #173c3b; border-bottom-left-radius: 4px; }
          .orbix-chat-composer { border-top: 1px solid var(--orbix-border); padding-top: 8px; }
          .orbix-chat-input { flex: 1 1 220px; min-width: 0; }
          .orbix-chat-input textarea { max-height: 120px; overflow-y: auto !important; }
          .orbix-conversation-layout { display: flex; flex-wrap: nowrap; gap: 0; min-width: 0;
            width: 100%; height: calc(100dvh - 190px); min-height: 540px; }
          .orbix-chat-sidebar { width: 245px; min-width: 245px; height: 100%; overflow-y: auto;
            background: #fff; border: 1px solid var(--orbix-border); border-right: 0;
            border-radius: 16px 0 0 16px; padding: 16px; }
          .orbix-conversation-layout > .orbix-chat-window { flex: 1 1 0; width: auto;
            height: 100%; min-height: 0; min-width: 0; border-radius: 0 16px 16px 0; }
          .orbix-conversation-item { text-align: left; color: var(--orbix-ink); }
          .orbix-conversation-active { background: #ddf2e9; font-weight: 700; }
          .orbix-conversation-layout.orbix-sidebar-collapsed > .orbix-chat-sidebar { display: none; }
          @media (max-width: 1023px) {
            .orbix-conversation-layout { position: relative; }
            .orbix-conversation-layout > .orbix-chat-sidebar { display: none; position: absolute;
              z-index: 20; left: 0; top: 0; box-shadow: 4px 0 20px #0002; }
            .orbix-conversation-layout.orbix-sidebar-open > .orbix-chat-sidebar { display: flex; }
            .orbix-conversation-layout > .orbix-chat-window { border-radius: 16px; }
          }
          .orbix-mobile-close { display: none; }
          @media (max-width: 1023px) { .orbix-mobile-close { display: inline-flex; } }
          @media (max-width: 600px) { .orbix-hero { padding: 22px; }
            .orbix-dashboard-grid { grid-template-columns: 1fr; }
            .orbix-main { padding: 16px; }
            .orbix-chat-window { height: calc(100dvh - 300px); min-height: 1000px; gap: 4px; }
            .orbix-chat-composer { flex-wrap: wrap !important; gap: 4px; }
            .orbix-chat-input { flex: 1 0 100%; order: -1; }
            .orbix-chat-user, .orbix-chat-assistant { max-width: 94%; }
            .orbix-conversation-layout { height: calc(100dvh - 130px); min-height: 480px; } }
        </style>
        """
    )
    primary = [
        ("Home", "/", "home"),
        ("My Business", "/identity", "storefront"),
        ("Talk to ORBIX", "/voice", "mic"),
        ("Get Guidance", "/intelligence", "lightbulb"),
        ("My Documents", "/evidence", "folder_open"),
        ("Review & Confirm", "/review", "fact_check"),
        ("My Application Status", "/dossier", "description"),
    ]
    tools = [
        ("Nexus", "/nexus", "hub"),
        ("Questions to answer", "/resolve", "help_outline"),
        ("Scenario Simulator", "/simulate", "tune"),
        ("Audit Trail", "/audit", "history"),
        ("Settings", "/settings", "settings"),
    ]

    def nav_link(label: str, route: str, icon: str) -> None:
        link = ui.link(target=route).classes("orbix-nav-link" + (" active" if route == active else ""))
        if route == active:
            link.props('aria-current="page"')
        with link:
            ui.icon(icon, size="20px")
            ui.label(label)

    with ui.header().classes("orbix-header items-center px-4 gap-3"):
        ui.button(icon="menu", on_click=lambda: drawer.toggle()).props(
            'flat round dense aria-label="Toggle navigation"'
        )
        ui.label("ORBIX").classes("font-bold tracking-wider")
        ui.label("A clearer path for your business").classes("orbix-muted hidden sm:block")
        if TEST_FIXTURE_MODE:
            ui.label("TEST DATA — NOT A REAL BUSINESS").classes("orbix-test-badge").props('role="status"')

    with ui.left_drawer(value=False).props(
        "width=250" if active == "/voice" else "width=250 show-if-above"
    ).classes("orbix-drawer") as drawer:
        with ui.column().classes("w-full p-4 gap-2"):
            with ui.row().classes("w-full items-start justify-between mb-5"):
                with ui.column().classes("gap-2"):
                    with ui.element("div").classes("orbix-brand-mark"):
                        ui.icon("all_inclusive", size="24px")
                    with ui.column().classes("gap-0"):
                        ui.label("ORBIX").classes("text-lg font-bold tracking-wider")
                        ui.label("Your readiness workspace").classes("text-xs orbix-muted")
                ui.button(icon="close", on_click=lambda: drawer.hide()).props(
                    'flat round dense aria-label="Close navigation"'
                ).classes("orbix-mobile-close")
            ui.label("Workspace").classes("orbix-nav-label px-3 mb-1")
            for label, route, icon in primary:
                nav_link(label, route, icon)
            with ui.expansion(
                "More tools", icon="apps", value=any(route == active for _, route, _ in tools),
            ).classes("w-full orbix-tools"):
                for label, route, icon in tools:
                    nav_link(label, route, icon)
            ui.label("Insights are for human review, not regulatory approval.").classes(
                "orbix-muted text-xs px-3 pt-6"
            )
    titles = {
        "/": "Home", "/identity": "My Business", "/voice": "Talk to ORBIX",
        "/intelligence": "Get Guidance", "/evidence": "My Documents",
        "/review": "Review & Confirm", "/dossier": "My Application Status",
    }
    with ui.column().classes("orbix-main w-full max-w-7xl mx-auto p-4 md:p-8 gap-6"):
        if TEST_FIXTURE_MODE:
            ui.label(TEST_FIXTURE_WARNING).classes("w-full orbix-test-warning").props('role="status"')
        with ui.element("h1").classes("text-3xl font-semibold tracking-tight m-0"):
            ui.label(titles.get(active, title))
        content()


def evaluate_current(
    profile: BusinessProfile,
    rules: list,
    sources: list,
    assessment_date: date | str | None = None,
) -> list:
    with MeasuredOperation(repository, "rule_evaluation"):
        return evaluate_rules(
            profile,
            rules,
            sources,
            assessment_date=assessment_date,
        )


def save_profile(
    profile: BusinessProfile,
    event_type: str,
    details: dict[str, Any],
) -> BusinessProfile | None:
    try:
        return repository.save(profile, event_type, details)
    except (ProfileVersionConflictError, UnresolvedFactConflictError) as error:
        logger.warning("Profile save rejected due to a version or fact conflict.")
        ui.notify(str(error), type="negative", timeout=7000)
        ui.navigate.to("/identity")
        return None


def save_candidate_fact(candidate: CandidateFact) -> None:
    profile, _, _ = catalog_state()
    try:
        updated, event_type, details = prepare_evidence_candidate(profile, candidate)
    except ValueError as error:
        ui.notify(str(error), type="warning")
        return
    saved = save_profile(updated, event_type, details)
    if saved:
        ui.notify(
            "Conflicting document candidates are retained and require review."
            if event_type == "evidence_fact_conflict_detected" else
            "Document candidate processed; document authenticity is not established.",
            type="positive",
        )


def current_issues(
    profile: BusinessProfile,
    rules: list,
    sources: list,
) -> list[ClarificationIssue]:
    evaluations = evaluate_current(profile, rules, sources)
    return build_clarification_issues(profile, evaluations, sources)


def current_dossier(assessment_date: date | str | None = None):
    profile, rules, sources = catalog_state()
    selected_date = resolve_assessment_date(assessment_date)
    evaluations = evaluate_current(profile, rules, sources, selected_date)
    issues = build_clarification_issues(profile, evaluations, sources)
    with MeasuredOperation(repository, "dossier_generation"):
        dossier = build_dossier(
            profile,
            rules,
            sources,
            evidence_records=[
                item.model_dump(mode="json") for item in evidence_service.list_records()
            ],
            clarification_issues=[
                item.model_dump(mode="json") for item in issues
            ],
            audit_history=repository.list_events(limit=50),
            assessment_date=selected_date,
            test_fixture=TEST_FIXTURE_MODE,
        )
    return profile, rules, sources, evaluations, issues, dossier


def status_counts(evaluations: list) -> dict[RequirementStatus, int]:
    return {
        status: sum(item.status is status for item in evaluations)
        for status in RequirementStatus
    }


def render_issue(issue: ClarificationIssue) -> None:
    with ui.card().classes("w-full orbix-card"):
        ui.label(issue.title).classes("font-semibold")
        ui.label(issue.description)
        ui.label(issue.why_it_matters).classes("orbix-muted")
        if issue.recommended_question:
            ui.label(f"Question: {issue.recommended_question}").classes("text-cyan-100")
        if issue.related_requirement_ids:
            ui.label(f"Requirements: {', '.join(issue.related_requirement_ids)}")
        if issue.source_ids:
            ui.label(f"Sources: {', '.join(issue.source_ids)}").classes("orbix-muted")
        ui.label(
            "Human review required" if issue.human_intervention_required else "Review optional"
        ).classes("text-amber-200")


def assessment_hold_page(profile: BusinessProfile, route: str, title: str) -> bool:
    if not profile.pending_correction_intents:
        return False

    def content() -> None:
        ui.label(
            "Assessment is on hold. Identify the correction target or cancel the correction "
            "through the conversation service before generating new findings."
        ).classes("w-full orbix-alert")

    page_shell(route, title, content)
    return True


def summary_card(label: str, value: str, detail: str, icon: str, target: str | None = None) -> None:
    def card() -> None:
        with ui.card().classes("orbix-card orbix-stat"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label(label).classes("orbix-muted")
                ui.icon(icon, size="20px").classes("orbix-stat-icon")
            ui.label(value).classes("text-3xl font-semibold")
            ui.label(detail).classes("text-sm orbix-muted")
    if target:
        with ui.link(target=target).classes("orbix-stat-link"):
            card()
    else:
        card()


def profile_access_gate(route: str) -> None:
    if route == "/voice":
        speech_script = (Path(__file__).parent / "orbix" / "speech_recognition.js").read_text(encoding="utf-8")
        ui.add_head_html(f"<script>{speech_script}</script>")
    store = TabProfileFoundation(database_path)
    client = ui.context.client
    generation = 0
    busy = False
    blocked = False
    rendered_snapshot: tuple[tuple[tuple[str, str], ...], str | None, int, TabProfileAccess | None] | None = None
    timer: ui.timer | None = None
    conversation_lifecycle: ConversationPanelLifecycle | None = None
    evidence_lifecycle: EvidencePanelLifecycle | None = None

    def content() -> None:
        ui.label("Profile access").classes("text-xl font-semibold")
        ui.label(
            "Only profiles authorized in this tab are shown. Other migrated business workflows remain limited."
        ).classes("orbix-muted")
        status = ui.label("Checking this tab's access...").classes("orbix-muted").props(
            'role="status" aria-live="polite"'
        )
        selected = ui.label().classes("font-semibold")
        choices = ui.column().classes("w-full gap-2")
        ui.label(
            "If access is missing, expired or revoked, stop ORBIX and ask a trusted local administrator "
            "to use the offline profile recovery procedure described in the README."
        ).classes("orbix-muted")
        onboarding_message = ui.label().classes("orbix-muted").props('role="status" aria-live="polite"')
        if tls_options:
            profile_input = ui.input("Profile ID").props('autocomplete="off" maxlength="200"').classes("w-full")
            code_input_id = f"orbix-code-{uuid4().hex}"
            ui.html(
                f'<label for="{code_input_id}">One-time setup or recovery code</label>'
                f'<input id="{code_input_id}" type="password" maxlength="256" '
                'autocomplete="off" autocapitalize="off" spellcheck="false" '
                'class="w-full border rounded p-2">'
            ).classes("w-full")
            redeem_button = ui.button("Establish tab access").props("color=teal")
        else:
            ui.label(
                "Code redemption requires HTTPS. Configure the local TLS certificate and key as described "
                "in the README, then restart ORBIX."
            ).classes("orbix-alert")
        conversation_area = ui.column().classes("w-full")

        def clear_conversation() -> None:
            nonlocal conversation_lifecycle, evidence_lifecycle
            if conversation_lifecycle is not None:
                conversation_lifecycle.dispose()
                conversation_lifecycle = None
            if evidence_lifecycle is not None:
                evidence_lifecycle.dispose()
                evidence_lifecycle = None
            conversation_area.clear()

        def show_conversation(access: TabProfileAccess) -> None:
            nonlocal conversation_lifecycle
            scoped_repository = ProfileRepository(database_path, profile_access=access)
            conversation_lifecycle = ConversationPanelLifecycle()
            with conversation_area:
                with ui.row().classes("orbix-conversation-layout w-full") as layout:
                    sidebar = ui.column().classes("orbix-chat-sidebar")
                    with ui.card().classes("orbix-chat-window p-4"):
                        with ui.row().classes("w-full items-center"):
                            ui.button(icon="menu", on_click=lambda: ui.run_javascript(
                                f"const e = document.getElementById('c{layout.id}'); "
                                "if (e) e.classList.toggle(matchMedia('(max-width: 1023px)').matches ? "
                                "'orbix-sidebar-open' : 'orbix-sidebar-collapsed');"
                            )).props('flat round aria-label="Toggle conversation sidebar"')
                            title = ui.label("New conversation").classes("font-semibold")
                        use_transcript = conversation_panel(
                            scoped_repository, access.profile_id, chat_mode=True, sidebar=sidebar,
                            external_composer=True,
                            title_label=title, lifecycle=conversation_lifecycle,
                        )
                        scoped_voice_controls(conversation_lifecycle, use_transcript)

        def show_evidence(access: TabProfileAccess) -> None:
            nonlocal evidence_lifecycle
            evidence_lifecycle = EvidencePanelLifecycle()
            with conversation_area:
                scoped_evidence_panel(database_path, DATA_DIR / "evidence", access, evidence_lifecycle)

        async def refresh() -> None:
            nonlocal generation, busy, rendered_snapshot
            if busy or blocked:
                return
            busy = True
            observed_generation = generation
            try:
                accesses, invalid = await list_profile_accesses(store)
                try:
                    active = await restore_profile_access(store)
                except ProfileAccessError:
                    active = None
                    invalid += 1
                metadata: list[tuple[str, str]] = []
                for access in accesses:
                    try:
                        metadata.append((access.profile_id, store.get_metadata(access).display_name))
                    except ProfileAccessError:
                        invalid += 1
                if observed_generation != generation or not client.has_socket_connection:
                    return
                current = next(
                    (name for profile_id, name in metadata if active and profile_id == active.profile_id),
                    None,
                )
                if current is None and onboarding_message.text == "Tab access established.":
                    onboarding_message.set_text("")
                snapshot = (
                    tuple(metadata), active.profile_id if active and current is not None else None,
                    invalid, active if current is not None else None,
                )
                if snapshot == rendered_snapshot:
                    return
                generation += 1
                rendered_snapshot = snapshot
                clear_conversation()
                choices.clear()
                selected.set_text("")
                if current is not None:
                    selected.set_text(f"Active business profile: {current}")
                with choices:
                    for profile_id, name in metadata:
                        profile_button = ui.button(
                            f"Select {name}",
                            on_click=lambda profile_id=profile_id, generation=generation: choose(profile_id, generation),
                        ).props("outline color=teal")
                        if route == "/voice":
                            profile_button.on(
                                "click", js_handler="() => { if (window.orbixSpeech) window.orbixSpeech.stopAll(); }",
                            )
                if invalid:
                    status.set_text("Some tab access is invalid, expired or revoked. Use offline recovery if needed.")
                elif not metadata:
                    status.set_text("No authorized profile is available in this tab.")
                elif current is None:
                    status.set_text("Select an authorized profile.")
                else:
                    status.set_text("Profile access validated.")
                if route == "/voice" and active is not None and current is not None:
                    show_conversation(active)
                elif route == "/evidence" and active is not None and current is not None:
                    show_evidence(active)
            except (ProfileAccessError, sqlite3.Error, TimeoutError, RuntimeError, ValueError):
                if not client.has_socket_connection:
                    return
                generation += 1
                rendered_snapshot = None
                clear_conversation()
                choices.clear()
                selected.set_text("")
                if onboarding_message.text == "Tab access established.":
                    onboarding_message.set_text("")
                status.set_text(
                    "Profile access could not be validated. Check the offline migration and recovery instructions."
                )
            finally:
                busy = False

        async def choose(profile_id: str, button_generation: int) -> None:
            nonlocal generation, busy, blocked, rendered_snapshot
            if busy or blocked or button_generation != generation:
                return
            busy = True
            generation += 1
            observed_generation = generation
            rendered_snapshot = None
            clear_conversation()
            choices.clear()
            selected.set_text("")
            status.set_text("Switching profiles...")
            try:
                await clear_active_selection()
                if observed_generation != generation or not client.has_socket_connection:
                    return
                await select_profile_access(store, profile_id)
                if observed_generation != generation or not client.has_socket_connection:
                    return
            except (ProfileAccessError, sqlite3.Error, TimeoutError, RuntimeError, ValueError):
                if not client.has_socket_connection:
                    return
                blocked = True
                status.set_text("Profile access is unavailable. Refresh to retry or use offline recovery.")
                return
            finally:
                busy = False
            await refresh()

        async def redeem(code: object) -> None:
            nonlocal generation, busy, blocked, rendered_snapshot
            if not tls_options:
                return
            if busy:
                if client.has_socket_connection:
                    onboarding_message.set_text("Please wait and try again.")
                return
            busy = True
            blocked = False
            generation += 1
            observed_generation = generation
            rendered_snapshot = None
            clear_conversation()
            choices.clear()
            selected.set_text("")
            status.set_text("Checking this tab's access...")
            onboarding_message.set_text("")
            access = None
            stored = False
            try:
                if not client.has_socket_connection or observed_generation != generation:
                    raise ProfileAccessError("Profile access is unavailable.")
                profile_id = profile_input.value
                profile_input.value = ""
                await clear_active_selection(discard_invalid=True)
                if not client.has_socket_connection or observed_generation != generation:
                    raise ProfileAccessError("Profile access is unavailable.")
                access = onboarding.redeem(profile_id, code)
                code = None
                await store_profile_access(store, access)
                if not client.has_socket_connection or observed_generation != generation:
                    raise ProfileAccessError("Profile access is unavailable.")
                stored = True
            except (ProfileAccessError, sqlite3.Error, TimeoutError, RuntimeError, ValueError):
                if client.has_socket_connection:
                    onboarding_message.set_text(
                        "Profile access is unavailable. Check the details or wait before trying again."
                    )
            finally:
                code = None
                if access is not None and not stored:
                    try:
                        store.revoke(access)
                    except (ProfileAccessError, sqlite3.Error):
                        logger.error("Could not revoke an undelivered grant; offline recovery is required.")
                        if client.has_socket_connection:
                            onboarding_message.set_text("Access was not delivered. Offline recovery is required.")
                busy = False
            if client.has_socket_connection:
                await refresh()
                if (
                    stored and access is not None and rendered_snapshot is not None
                    and rendered_snapshot[1] == access.profile_id
                ):
                    onboarding_message.set_text("Tab access established.")

        if tls_options:
            redeem_button.on(
                "click",
                lambda event: redeem(event.args),
                js_handler=f"""() => {{
                  const input = document.getElementById({json.dumps(code_input_id)});
                  if (!(input instanceof HTMLInputElement)) return emit(null);
                  const code = location.protocol === "https:" && window.isSecureContext ? input.value : null;
                  input.value = "";
                  emit(code);
                }}""",
            )

        def connected() -> None:
            nonlocal generation, rendered_snapshot, timer
            generation += 1
            rendered_snapshot = None
            clear_conversation()
            choices.clear()
            selected.set_text("")
            status.set_text("Checking this tab's access...")
            if timer is None:
                timer = ui.timer(2.0, refresh)
            else:
                ui.timer(0.1, refresh, once=True)

        def disconnected() -> None:
            nonlocal generation, blocked
            generation += 1
            blocked = True
            clear_conversation()
            if timer is not None:
                timer.cancel(with_current_invocation=True)

        client.on_connect(connected)
        client.on_disconnect(disconnected)

    page_shell(route, "Profile access", content)


def orbix_page(route: str) -> Callable[[Callable[[], None]], Callable[[], None]]:
    def register(handler: Callable[[], None]) -> Callable[[], None]:
        if scoped_database:
            @ui.page(route)
            def gated_page() -> None:
                profile_access_gate(route)
        else:
            ui.page(route)(handler)
        return handler
    return register


@orbix_page("/")
def overview() -> None:
    profile, rules, sources = catalog_state()
    held = bool(profile.pending_correction_intents)
    evaluations = [] if held else evaluate_current(profile, rules, sources)
    issues = [] if held else build_clarification_issues(profile, evaluations, sources)
    evidence = evidence_service.list_records()
    summary = review_summary(profile, evidence, issues)
    confirmed = sum(
        profile.confirmed_value(key)[0] and fact.source_type != "synthetic_demo"
        for key, fact in profile.facts.items()
    )
    own_documents = [record for record in evidence if record.profile_id == profile.profile_id]
    drafts = [record for record in repository.list_draft_records() if record.get("profile_id") == profile.profile_id]
    unresolved = sum(item.status is RequirementStatus.UNRESOLVED for item in evaluations)

    def content() -> None:
        if profile.is_synthetic:
            ui.label(
                "This workspace contains fictional demonstration information. It is not a real business record."
            ).classes("w-full orbix-alert")
        with ui.column().classes("w-full orbix-hero gap-3"):
            ui.label("A LITTLE CLARITY GOES A LONG WAY").classes("orbix-eyebrow")
            ui.label("Welcome to ORBIX").classes("text-2xl md:text-3xl font-semibold")
            ui.label(
                "Let's get your business requirements sorted, one step at a time."
            ).classes("orbix-muted")
            ui.link("Tell ORBIX about my business →", "/voice").classes("orbix-primary-link")
            resume = ui.link("Resume your conversation →", "/voice").classes("orbix-action-link")
            resume.set_visibility(False)

            async def check_resume() -> None:
                try:
                    resume.set_visibility(await active_conversation_available(repository, profile.profile_id))
                except (TimeoutError, sqlite3.Error):
                    ui.notify("Could not check for a saved conversation. Open Talk to ORBIX to try again.",
                              type="warning")

            ui.timer(0.1, check_resume, once=True)

        with ui.element("div").classes("orbix-dashboard-grid"):
            summary_card(
                "Test business" if TEST_FIXTURE_MODE else "Your business", str(confirmed),
                "Confirmed for testing only" if TEST_FIXTURE_MODE else "Confirmed information you provided",
                "storefront", "/identity",
            )
            summary_card("Your documents", str(len(own_documents)), "Files saved in this workspace", "folder_open", "/evidence")
            summary_card(
                "Things to check", "On hold" if held else str(unresolved),
                "Waiting for a correction" if held else "Requirements needing more information", "lightbulb", "/intelligence",
            )
            summary_card("Application drafts", str(len(drafts)), "Example drafts; none submitted", "description", "/dossier")
        with ui.card().classes("w-full orbix-card p-5 gap-3"):
            ui.label("YOUR NEXT STEP").classes("orbix-eyebrow")
            if held:
                ui.label("Tell us which information needs correcting.").classes("text-xl font-semibold")
                ui.link("Continue your conversation →", "/voice").classes("orbix-action-link")
            elif any(f.source_type != "synthetic_demo" for f in summary.facts):
                fact = next(f for f in summary.facts if f.source_type != "synthetic_demo")
                ui.label(f"Check {fact.field_id.replace('_', ' ')}.").classes("text-xl font-semibold")
                ui.label(
                    "Confirming test information lets ORBIX use it in this test scenario."
                    if TEST_FIXTURE_MODE else
                    "Confirming the information you provided lets ORBIX use it where appropriate."
                ).classes("orbix-muted")
                ui.link("Review this information →", f"/review#review-{fact_review_anchor(fact.field_id)}").classes("orbix-action-link")
            elif summary.documents_waiting:
                ui.label("Some documents are waiting for review.").classes("text-xl font-semibold")
                ui.link("Review documents →", "/review#review-documents").classes("orbix-action-link")
            elif summary.facts:
                ui.label("Tell us about your own business.").classes("text-xl font-semibold")
                ui.label("The example information is fictional and does not describe your business.").classes("orbix-muted")
                ui.link("Start talking or typing →", "/voice").classes("orbix-action-link")
            elif summary.clarifications:
                ui.label("A few questions still need attention.").classes("text-xl font-semibold")
                ui.label("Answers can help identify which requirements may apply.").classes("orbix-muted")
                ui.link("See the questions →", "/review#review-questions").classes("orbix-action-link")
            else:
                ui.label("There is nothing waiting for review right now.").classes("text-xl font-semibold")
                ui.link("Explore guidance →", "/intelligence").classes("orbix-action-link")
        with ui.card().classes("w-full orbix-card p-5 gap-3"):
            ui.label("Quick actions").classes("text-xl font-semibold")
            with ui.row().classes("w-full gap-4 flex-wrap"):
                ui.link("Talk or type to ORBIX", "/voice")
                ui.link("Upload a document", "/evidence")
                ui.link("Check requirements", "/intelligence")
                ui.link("Review information", "/review")
            ui.label("ORBIX does not submit applications or grant government approval.").classes("orbix-muted")

    page_shell("/", "Dashboard", content)


@orbix_page("/identity")
def identity() -> None:
    profile, _, _ = catalog_state()
    conversation_facts = {}
    for field_id, fact in profile.facts.items():
        if fact.source_reference:
            session_id = repository.conversation_message_session(profile.profile_id, fact.source_reference)
            if session_id:
                conversation_facts[field_id] = session_id
    pending_corrections = {
        field_id: repository.list_pending_fact_corrections(profile.profile_id, field_id)
        for field_id, fact in profile.facts.items() if fact.pending_corrections
    }

    def review_fact(field_id: str, confirm: bool) -> None:
        try:
            fact = profile.facts[field_id]
            if fact.source_type == "synthetic_demo":
                updated, event_type, details = prepare_fact_review(
                    profile, field_id, confirm=confirm
                )
            else:
                if field_id in conversation_facts:
                    raise ValueError("Review this candidate in its originating conversation.")
                updated, event_type, details = prepare_candidate_review(profile, field_id, confirm=confirm)
        except ValueError as error:
            ui.notify(str(error), type="warning")
            return
        saved = save_profile(updated, event_type, details)
        if saved:
            approximate = saved.facts[field_id].value_qualifier == "approximate"
            ui.notify(
                "Approximate value reviewed; exact turnover remains unconfirmed and is not used for rules."
                if confirm and approximate else
                f"Fact {'confirmed' if confirm else 'rejected'} in profile version {saved.profile_version}.",
                type="positive",
            )
            ui.navigate.to("/identity")

    def review_transcript_conflict(field_id: str, choose_candidate: bool) -> None:
        try:
            updated, event_type, details = resolve_transcript_conflict(
                profile, field_id, choose_candidate=choose_candidate
            )
        except ValueError as error:
            ui.notify(str(error), type="warning")
            return
        saved = save_profile(updated, event_type, details)
        if saved:
            ui.notify(
                "Approximate value reviewed; exact turnover remains unconfirmed and is not used for rules."
                if saved.facts[field_id].value_qualifier == "approximate" else
                "Transcript conflict reviewed and saved.",
                type="positive",
            )
            ui.navigate.to("/identity")

    def review_evidence_conflict(field_id: str, choose_candidate: bool, reviewer: str) -> None:
        try:
            updated, event_type, details = resolve_evidence_conflict(
                profile, field_id, choose_candidate=choose_candidate, reviewer=reviewer,
            )
        except ValueError as error:
            ui.notify(str(error), type="warning")
            return
        saved = save_profile(updated, event_type, details)
        if saved:
            ui.notify("Selection recorded. This does not authenticate the document.", type="positive")
            ui.navigate.to("/identity")

    def review_turnover_correction(selection: str, reviewer: str) -> None:
        try:
            repository.resolve_turnover_correction(
                profile.profile_id, profile.profile_version, selection=selection, reviewer=reviewer,
            )
        except (ValueError, ProfileVersionConflictError) as error:
            ui.notify(str(error), type="warning")
            return
        ui.notify("Turnover correction reviewed and recorded.", type="positive")
        ui.navigate.to("/identity")

    def review_fact_correction(field_id: str, selection: str, reviewer: str) -> None:
        try:
            repository.resolve_fact_correction(
                profile.profile_id, profile.profile_version, field_id=field_id,
                selection=selection, reviewer=reviewer,
            )
        except (ValueError, ProfileVersionConflictError) as error:
            ui.notify(str(error), type="warning")
            return
        ui.notify("Fact correction reviewed and recorded.", type="positive")
        ui.navigate.to("/identity")

    def review_exact_turnover(value: str, reviewer: str, reason: str) -> None:
        try:
            repository.review_approximate_turnover(
                profile.profile_id, profile.profile_version, value, reviewer=reviewer, reason=reason,
            )
        except (ValueError, ProfileVersionConflictError) as error:
            ui.notify(str(error), type="warning")
            return
        ui.notify("Exact turnover reviewed and saved.", type="positive")
        ui.navigate.to("/identity")

    def save_business_name(value: str, confirmed: bool) -> None:
        latest = profile
        existing_name = latest.facts.get("business_name")
        if existing_name and (
            existing_name.pending_transcript or existing_name.pending_evidence
            or existing_name.pending_corrections or existing_name.contradicts
            or existing_name.status is FactStatus.CONTRADICTORY
        ):
            ui.notify("Resolve the conflict before editing the business name.", type="warning")
            return
        name = value.strip() or None
        facts = dict(latest.facts)
        if name:
            old = facts.get("business_name")
            unchanged = old is not None and old.value == name
            facts["business_name"] = BusinessFact(
                fact_id=old.fact_id if old else str(uuid4()),
                field_id="business_name",
                value=name,
                status=FactStatus.CONFIRMED if confirmed else FactStatus.EXTRACTED,
                source_type=old.source_type if old and unchanged else "user",
                source_reference=old.source_reference if old and unchanged else None,
                extraction_method=old.extraction_method if old and unchanged else None,
                evidence_ids=old.evidence_ids if old and unchanged else [],
                requires_confirmation=not confirmed,
                recorded_at=datetime.now(timezone.utc),
                confirmed_at=datetime.now(timezone.utc) if confirmed else None,
                confirmed_by="user" if confirmed else None,
            )
        saved = save_profile(
            latest.model_copy(update={"business_name": name, "facts": facts}),
            "business_name_updated",
            {
                "field_id": "business_name",
                "confirmed": confirmed,
                "reviewer": "user",
                "action": "confirmed" if confirmed else "saved_unconfirmed",
            },
        )
        if saved:
            ui.notify(f"Saved profile version {saved.profile_version}.", type="positive")
            ui.navigate.to("/identity")

    def save_fact(field_id: str, raw_value: str, is_confirmed: bool) -> None:
        key = field_id.strip()
        raw = raw_value.strip()
        if not key:
            ui.notify("Enter a field identifier.", type="warning")
            return
        if key in {"schedule_1_screen", "schedule_1_matches", "schedule_1_no_central_match"}:
            ui.notify("Use the Schedule 1 screening controls to update assessments.", type="warning")
            return
        if not raw:
            ui.notify(
                "Enter a fact value. Use JSON null only when null is the actual value.",
                type="warning",
            )
            return
        latest = profile
        old = latest.facts.get(key)
        if old and (old.pending_transcript or old.pending_evidence or old.pending_corrections
                    or old.contradicts or old.status is FactStatus.CONTRADICTORY):
            ui.notify("Resolve the conflict before editing this fact.", type="warning")
            return
        value = parse_value(raw)
        unchanged = old is not None and old.value == value
        facts = dict(latest.facts)
        try:
            facts[key] = BusinessFact(
                fact_id=old.fact_id if old else str(uuid4()),
                field_id=key,
                value=value,
                value_qualifier=old.value_qualifier if old and unchanged else None,
                status=FactStatus.CONFIRMED if is_confirmed else FactStatus.EXTRACTED,
                source_type=old.source_type if old and unchanged else "user",
                source_reference=old.source_reference if old and unchanged else None,
                extraction_method=old.extraction_method if old and unchanged else None,
                requires_confirmation=not is_confirmed,
                evidence_ids=old.evidence_ids if old else [],
                recorded_at=datetime.now(timezone.utc),
                confirmed_at=datetime.now(timezone.utc) if is_confirmed else None,
                confirmed_by="user" if is_confirmed else None,
            )
        except ValueError as error:
            ui.notify(str(error), type="negative", timeout=7000)
            return
        saved = save_profile(
            latest.model_copy(update={"facts": facts}),
            "business_fact_updated",
            {
                "field_id": key,
                "status": facts[key].status.value,
                "reviewer": "user",
                "action": "confirmed" if is_confirmed else "saved_unconfirmed",
            },
        )
        if saved:
            ui.notify(f"Saved profile version {saved.profile_version}.", type="positive")
            ui.navigate.to("/identity")

    def save_screen_item(code: str, state: str, reviewer: str, support: str, evidence: str) -> None:
        old = profile.facts.get("schedule_1_screen")
        if old and (
            old.status is FactStatus.CONTRADICTORY or old.contradicts or old.pending_transcript
            or old.pending_evidence or old.pending_corrections
        ):
            ui.notify("Resolve the contradictory screening fact before changing its assessments.", type="negative")
            return
        assessment = Schedule1Assessment(
            state=Schedule1State(state),
            reviewed_by=reviewer.strip() or None,
            support=support.strip() or None,
            evidence_ids=[item.strip() for item in evidence.split(",") if item.strip()],
        )
        if assessment.state in {Schedule1State.APPLICABLE, Schedule1State.NOT_APPLICABLE} and not assessment.resolved:
            ui.notify("A reviewer and supporting rationale or evidence ID are required.", type="warning")
            return
        values = dict(old.value or {}) if old else {}
        values[code] = assessment.model_dump(mode="json")
        facts = dict(profile.facts)
        facts["schedule_1_screen"] = BusinessFact(
            fact_id=old.fact_id if old else str(uuid4()),
            field_id="schedule_1_screen",
            value=values,
            status=FactStatus.CONFIRMED,
            source_type="user",
            confirmed_at=datetime.now(timezone.utc),
            confirmed_by=reviewer.strip() or None,
        )
        if save_profile(profile.model_copy(update={"facts": facts}), "schedule_1_assessment_updated", {
            "criterion": code, "state": state, "reviewed_by": reviewer.strip() or None,
        }):
            ui.notify("Screening assessment saved in a new profile version.", type="positive")
            ui.navigate.to("/identity")

    def content() -> None:
        if profile.is_synthetic:
            ui.label("Example information is fictional and is not your verified business information.").classes(
                "text-amber-200"
            )
        with ui.expansion("Technical application details").classes("w-full"):
            ui.label(
                "For application_context use new_application or existing_fbo. "
                "application_date must be YYYY-MM-DD. Legacy Schedule 1 match lists do not establish a completed screen."
            ).classes("orbix-muted")
        user_facts = [
            (field_id, fact) for field_id, fact in profile.facts.items()
            if fact.source_type != "synthetic_demo" and fact.value is not None
            and field_id != "schedule_1_screen"
        ]
        if user_facts:
            ui.label("Test information — fictional" if TEST_FIXTURE_MODE else "Your saved information").classes("text-xl font-semibold")
            ui.label(
                "All information in this test workspace is fictional and is not authenticated."
                if TEST_FIXTURE_MODE else
                "This is separate from fictional example information. Please check any information not confirmed yet."
            ).classes("orbix-muted")
            for field_id, fact in user_facts:
                with ui.card().classes("w-full orbix-card").props(f'id="{fact_review_anchor(field_id)}"'):
                    ui.label(field_id.replace("_", " ").capitalize()).classes("font-semibold")
                    if field_id == "annual_turnover" and isinstance(fact.value, (int, float)) and not isinstance(fact.value, bool):
                        ui.label(f"Value: {format_inr(fact.value)} · Numeric: {fact.value}")
                    else:
                        ui.label(f"Value: {display_value(fact.value)}")
                    ui.label(
                        f"Status: {fact.status.value} · Where this came from: {fact.source_type} · "
                        f"Precision: {fact.value_qualifier or 'not specified'}"
                    )
                    ui.label(f"Recorded/updated: {fact.recorded_at.isoformat()}").classes("orbix-muted")
                    if fact.source_utterance:
                        ui.label(f"Source excerpt: {fact.source_utterance}").classes("orbix-muted")
                    ui.label(f"Evidence IDs: {', '.join(fact.evidence_ids) or 'none'}").classes("orbix-muted")
                    if fact.pending_transcript or fact.pending_evidence or fact.pending_corrections or fact.contradicts:
                        ui.link("Review conflicting values", f"#detail-{fact_review_anchor(field_id)}")
                    elif fact.status is FactStatus.EXTRACTED:
                        if field_id in conversation_facts:
                            ui.label(
                                f"Review in conversation {conversation_facts[field_id][:8]} using the same tab."
                            ).classes("orbix-muted")
                            ui.link("Open conversation review", "/voice")
                        else:
                            with ui.row():
                                ui.button("Confirm", on_click=lambda field_id=field_id: review_fact(
                                    field_id, True
                                )).props("outline color=cyan")
                                ui.button("Reject", on_click=lambda field_id=field_id: review_fact(
                                    field_id, False
                                )).props("outline color=amber")
        synthetic_facts = [
            (field_id, fact) for field_id, fact in profile.facts.items()
            if field_id in SYNTHETIC_DEMO_REVIEW_FIELDS
            and fact.source_type == "synthetic_demo"
            and fact.value is not None
        ]
        if synthetic_facts:
            with ui.card().classes("w-full orbix-card"):
                ui.label("Example information — fictional").classes("text-xl font-semibold")
                ui.label(
                    "Confirm or reject each displayed scenario value. Confirmation does not verify a real-world fact."
                ).classes("text-amber-200")
                for field_id, fact in synthetic_facts:
                    with ui.row().classes("w-full items-center justify-between").props(
                        f'id="{fact_review_anchor(field_id)}"'
                    ):
                        with ui.column():
                            ui.label(f"{field_id}: {display_value(fact.value)}").classes("font-semibold")
                            if fact.pending_corrections:
                                label = "Correction awaiting review — unavailable for rules"
                            elif fact.pending_evidence or fact.contradicts or fact.status is FactStatus.CONTRADICTORY:
                                label = "Conflicting input — review the fact below"
                            elif fact.status is FactStatus.CONFIRMED and not fact.requires_confirmation:
                                label = "Confirmed synthetic scenario input"
                            elif fact.status is FactStatus.REJECTED:
                                label = "Rejected synthetic input — correct or review again"
                            elif fact.pending_transcript:
                                label = "Conflicting transcript candidate — review both values below"
                            else:
                                label = f"Synthetic input awaiting review · {fact.status.value}"
                            ui.label(label).classes("orbix-muted")
                            if fact.pending_transcript or fact.pending_evidence or fact.pending_corrections or fact.contradicts:
                                ui.link("Review conflicting values", f"#detail-{fact_review_anchor(field_id)}")
                            if fact.source_reference:
                                ui.label(f"Source: {fact.source_reference}").classes("orbix-muted")
                        with ui.row():
                            review_blocked = (
                                fact.pending_transcript or fact.pending_evidence or fact.pending_corrections
                                or fact.contradicts or fact.status is FactStatus.CONTRADICTORY
                            )
                            if not review_blocked and (
                                fact.status is not FactStatus.CONFIRMED or fact.requires_confirmation
                            ):
                                ui.button(
                                    "Use in example",
                                    on_click=lambda field_id=field_id: review_fact(field_id, True),
                                ).props("outline color=cyan")
                            if not review_blocked and fact.status is not FactStatus.REJECTED:
                                ui.button(
                                    "Example is incorrect",
                                    on_click=lambda field_id=field_id: review_fact(field_id, False),
                                ).props("outline color=amber")
        screen_fact = profile.facts.get("schedule_1_screen")
        screen = Schedule1Screen.model_validate({"criteria": screen_fact.value or {}}) if screen_fact else Schedule1Screen()
        unresolved = profile.schedule_1_unresolved()
        with ui.expansion(
            f"Schedule 1 screening · {10 - len(unresolved)}/10 reviewed",
        ).classes("w-full orbix-card"):
            ui.label(f"Reviewed: {10 - len(unresolved)}/10 · {'Incomplete' if unresolved else 'Complete'}").classes("font-semibold")
            ui.label(f"Unresolved criteria: {', '.join(unresolved) or 'None'}").classes("text-amber-200")
            if any(
                criterion.value in unresolved
                and screen.criteria.get(criterion, Schedule1Assessment()).resolved
                for criterion in Schedule1Criterion
            ):
                ui.label("The screen or legacy match list is unconfirmed or conflicting; reconcile it before relying on completion.").classes("text-amber-200")
            ui.label("Review each item against the cited Schedule 1. Confirmation is not a licensing decision.").classes("orbix-muted")
            for criterion in Schedule1Criterion:
                assessment = screen.criteria.get(criterion, Schedule1Assessment())
                with ui.expansion(f"{criterion.value} · {criterion.name.replace('_', ' ').title()} · {assessment.state.value}").classes("w-full"):
                    state_input = ui.select(
                        options=[state.value for state in Schedule1State],
                        value=assessment.state.value, label="Assessment",
                    )
                    reviewer_input = ui.input("Reviewer", value=assessment.reviewed_by or "")
                    support_input = ui.input("Supporting rationale or source reference", value=assessment.support or "")
                    evidence_input = ui.input("Evidence IDs (comma-separated)", value=", ".join(assessment.evidence_ids))
                    ui.button(
                        "Save criterion",
                        on_click=lambda criterion=criterion, state_input=state_input, reviewer_input=reviewer_input, support_input=support_input, evidence_input=evidence_input: save_screen_item(
                            criterion.value, state_input.value, reviewer_input.value or "", support_input.value or "", evidence_input.value or ""
                        ),
                    ).props("outline color=cyan")
        with ui.card().classes("w-full orbix-card"):
            ui.label("Business identity").classes("text-xl font-medium")
            name_input = ui.input(
                "Business name", value=profile.business_name or ""
            ).classes("w-full")
            name_confirm = ui.checkbox("I confirm this business name")
            ui.button(
                "Save business identity",
                on_click=lambda: save_business_name(
                    name_input.value or "", name_confirm.value
                ),
            ).props("color=cyan")
        with ui.card().classes("w-full orbix-card"):
            ui.label("Add or update a business fact").classes("text-xl font-medium")
            field_input = ui.input("Field identifier", placeholder="e.g. product_category")
            value_input = ui.input("Fact value", placeholder="Text, number, or JSON value")
            confirmed = ui.checkbox("I reviewed and confirm this value")
            ui.button(
                "Save fact",
                on_click=lambda: save_fact(
                    field_input.value or "",
                    value_input.value or "",
                    confirmed.value,
                ),
            ).props("color=cyan")
        ui.label(
            f"Profile version {profile.profile_version} · {len(profile.facts)} recorded facts"
        ).classes("text-lg font-medium")
        overview_fields = {field_id for field_id, _ in user_facts + synthetic_facts}
        for field_id, fact in profile.facts.items():
            with ui.card().classes("w-full orbix-card").props(f'id="detail-{fact_review_anchor(field_id)}"'):
                if field_id not in overview_fields:
                    ui.element("span").props(f'id="{fact_review_anchor(field_id)}"')
                with ui.row().classes("w-full items-center justify-between"):
                    with ui.column():
                        ui.label(field_id).classes("font-semibold")
                        ui.label(display_value(fact.value)).classes("orbix-muted")
                        ui.label(
                            f"Status: {fact.status.value} · source: {fact.source_type} · "
                            f"evidence: {', '.join(fact.evidence_ids) or 'none'}"
                        )
                        if fact.value_qualifier == "approximate":
                            ui.label(
                                "Approximate value; exact turnover remains unconfirmed and is not used for rules."
                            ).classes("text-amber-200")
                        if fact.status in {
                            FactStatus.EXTRACTED,
                            FactStatus.AMBIGUOUS,
                            FactStatus.CONTRADICTORY,
                        }:
                            ui.label(
                                "This fact cannot support a regulatory conclusion until reviewed."
                            ).classes("text-amber-200")
                        if fact.pending_transcript:
                            ui.label(
                                f"Transcript candidate: {display_value(fact.pending_transcript.value)} "
                                f"· precision: {fact.pending_transcript.value_qualifier or 'not specified'} "
                                f"· source: {fact.pending_transcript.source_type}"
                            ).classes("text-amber-200")
                            ui.label(
                                "Review both values. Neither is used until one is explicitly confirmed."
                            ).classes("orbix-muted")
                        if fact.pending_evidence:
                            with ui.row().classes("w-full gap-6"):
                                with ui.column():
                                    ui.label(f"Existing: {display_value(fact.value)}")
                                    ui.label(f"Source: {fact.source_reference or fact.source_type}")
                                with ui.column():
                                    ui.label(f"Document: {display_value(fact.pending_evidence.value)}")
                                    ui.label(f"Source: {fact.pending_evidence.source_reference}")
                            ui.label(
                                "Values or precision differ, or cannot be safely compared. "
                                "Selecting one does not authenticate either document."
                            ).classes("text-amber-200")
                        if fact.pending_corrections:
                            ui.label(f"{field_id} is unavailable until the correction is reviewed.").classes("text-amber-200")
                            ui.label(f"Existing value: {display_value(fact.value)} · source: {fact.source_type}")
                            if fact.source_utterance:
                                ui.label(f"Original utterance: {fact.source_utterance}")
                            for correction in pending_corrections[field_id]:
                                with ui.card().classes("w-full bg-[#0b2b48]"):
                                    ui.label(f"Correction · {correction['channel']} · {correction['message_id']}")
                                    ui.label(f"Earlier: {correction['original_utterance'] or 'Existing profile value'}")
                                    ui.label(f"Correction: {correction['correction_utterance']}")
                                    if correction["value"] is None:
                                        ui.label("No unambiguous candidate; do not select this as a replacement.")
                                    else:
                                        suffix = f" INR · {correction['qualifier']}" if field_id == "annual_turnover" else ""
                                        ui.label(f"Candidate: {correction['value']}{suffix}")
                    if fact.pending_transcript:
                        with ui.row():
                            ui.button(
                                "Confirm existing value (approximate)"
                                if fact.value_qualifier == "approximate" else "Confirm existing value",
                                on_click=lambda field_id=field_id: review_transcript_conflict(field_id, False),
                            ).props("outline color=cyan")
                            ui.button(
                                "Confirm transcript candidate (approximate)"
                                if fact.pending_transcript.value_qualifier == "approximate"
                                else "Confirm transcript candidate",
                                on_click=lambda field_id=field_id: review_transcript_conflict(field_id, True),
                            ).props("outline color=cyan")
                    if fact.pending_evidence:
                        reviewer = ui.input("Reviewer for document conflict")
                        with ui.row():
                            ui.button(
                                "Select existing value",
                                on_click=lambda field_id=field_id, reviewer=reviewer: review_evidence_conflict(
                                    field_id, False, reviewer.value or ""
                                ),
                            ).props("outline color=cyan")
                            ui.button(
                                "Select document value",
                                on_click=lambda field_id=field_id, reviewer=reviewer: review_evidence_conflict(
                                    field_id, True, reviewer.value or ""
                                ),
                            ).props("outline color=cyan")
                    if field_id == "annual_turnover" and fact.pending_corrections:
                        correction_reviewer = ui.input("Reviewer for turnover correction")
                        if fact.value is not None:
                            ui.button(
                                "Select original turnover",
                                on_click=lambda reviewer=correction_reviewer: review_turnover_correction(
                                    "original", reviewer.value or ""
                                ),
                            ).props("outline color=cyan")
                        else:
                            ui.label("No prior value exists to select; provide a complete correction for review.")
                        for correction in pending_corrections[field_id]:
                            if correction["selectable"]:
                                ui.button(
                                    f"Select correction · {correction['value']} INR",
                                    on_click=lambda message_id=correction["message_id"],
                                    reviewer=correction_reviewer: review_turnover_correction(
                                        message_id, reviewer.value or ""
                                    ),
                                ).props("outline color=cyan")
                    elif fact.pending_corrections:
                        correction_reviewer = ui.input("Reviewer for fact correction")
                        if fact.value is not None:
                            ui.button(
                                "Select original value",
                                on_click=lambda field_id=field_id, reviewer=correction_reviewer:
                                    review_fact_correction(field_id, "original", reviewer.value or ""),
                            ).props("outline color=cyan")
                        for correction in pending_corrections[field_id]:
                            if correction["selectable"]:
                                ui.button(
                                    f"Select correction · {correction['value']}",
                                    on_click=lambda field_id=field_id, message_id=correction["message_id"],
                                    reviewer=correction_reviewer:
                                        review_fact_correction(field_id, message_id, reviewer.value or ""),
                                ).props("outline color=cyan")
                    if (field_id == "annual_turnover" and fact.value_qualifier == "approximate"
                            and not fact.pending_corrections and not fact.pending_transcript
                            and not fact.pending_evidence and not fact.contradicts):
                        exact_value = ui.input("Exact annual turnover in rupees")
                        exact_reviewer = ui.input("Reviewer")
                        exact_reason = ui.input("Reason or basis for exact value")
                        ui.button(
                            "Review exact turnover",
                            on_click=lambda value=exact_value, reviewer=exact_reviewer, reason=exact_reason:
                                review_exact_turnover(value.value or "", reviewer.value or "", reason.value or ""),
                        ).props("outline color=cyan")
                    if (
                        field_id != "schedule_1_screen"
                        and fact.source_type != "synthetic_demo"
                        and field_id not in conversation_facts
                        and fact.value is not None
                        and fact.status is FactStatus.EXTRACTED
                        and not fact.pending_transcript and not fact.pending_evidence
                        and not fact.pending_corrections and not fact.contradicts
                    ):
                        ui.button(
                            "Confirm approximate value"
                            if fact.value_qualifier == "approximate" else "Confirm value",
                            on_click=lambda field_id=field_id: review_fact(field_id, True),
                        ).props("outline color=cyan")
                        ui.button(
                            "Reject value",
                            on_click=lambda field_id=field_id: review_fact(field_id, False),
                        ).props("outline color=amber")

    page_shell("/identity", "Business Identity", content)


@orbix_page("/intelligence")
def intelligence() -> None:
    profile, rules, sources = catalog_state()
    if assessment_hold_page(profile, "/intelligence", "Regulatory Intelligence"):
        return
    evaluations = evaluate_current(profile, rules, sources)

    def content() -> None:
        ui.label(
            f"{len(rules)} verified rule/checklist entries · {len(sources)} registered sources"
        ).classes("orbix-muted")
        ui.label(
            "Pathway results are conditional candidates, not final licensing decisions. "
            "Unknown facts and unresolved Schedule 1 screening remain unresolved."
        ).classes("text-amber-200")
        if not rules:
            with ui.card().classes("w-full orbix-card"):
                ui.label("Pathway unresolved").classes("text-xl font-semibold text-amber-200")
                ui.label(
                    "The reviewed source register does not itself determine eligibility. "
                    "Missing product classification and application context prevent a safe pathway determination."
                )
                ui.label(
                    "The source register is evidence of review, not a regulatory conclusion."
                ).classes("orbix-muted")
        for finding in evaluations:
            with ui.card().classes("w-full orbix-card"):
                ui.label(f"{finding.requirement_id} · {finding.status.value}").classes(
                    "font-semibold"
                )
                ui.label(finding.description)
                ui.label(" · ".join(finding.reasons)).classes("orbix-muted")
                ui.label(f"Facts: {', '.join(finding.fact_fields) or 'None'}")
                ui.label(f"Sources: {', '.join(finding.source_ids) or 'None'}")
        ui.label("Official source register · reviewed and pending").classes(
            "text-xl font-semibold"
        )
        for source in sources:
            with ui.expansion(
                f"{source.source_id} · {source.title} · {source.verification_status.value}"
            ).classes("w-full orbix-card"):
                ui.label(
                    f"{source.issuing_authority or 'Authority not recorded'} · "
                    f"{source.document_type or 'document type not recorded'}"
                )
                ui.label(f"Section reviewed: {source.relevant_section or 'Not recorded'}")
                ui.label(f"Effective date: {source.effective_date or 'Not stated'}")
                ui.label(f"Verification date: {source.verification_date or 'Not recorded'}")
                if source.content_hash:
                    ui.label(f"SHA-256: {source.content_hash}")
                if source.verification_notes:
                    ui.label(source.verification_notes).classes("orbix-muted")
                if source.official_url:
                    ui.link(source.official_url, source.official_url).props("target=_blank")

    page_shell("/intelligence", "Regulatory Intelligence", content)


@orbix_page("/nexus")
def nexus() -> None:
    profile, rules, sources = catalog_state()
    if assessment_hold_page(profile, "/nexus", "Nexus · Relationship Intelligence"):
        return
    evaluations = evaluate_current(profile, rules, sources)
    evidence = evidence_service.list_records()

    def content() -> None:
        ui.label(
            "Connected cards use the current profile, evidence, and source catalogue. "
            "Synthetic rules are never displayed as real regulatory rules."
        ).classes("orbix-muted")
        for field_id, fact in profile.facts.items():
            linked = [
                item.display_name
                for item in evidence
                if item.evidence_id in fact.evidence_ids
                or fact.fact_id in item.linked_fact_ids
                or field_id in item.linked_fact_ids
            ]
            with ui.expansion(
                f"Fact · {field_id} · {fact.status.value}"
            ).classes("w-full orbix-card"):
                ui.label(f"Value: {display_value(fact.value)}")
                ui.label(f"Fact ID: {fact.fact_id} · source: {fact.source_type}")
                ui.label(f"Supporting evidence: {', '.join(linked) or 'None linked'}")
                ui.label(f"Contradictions: {', '.join(fact.contradicts) or 'None recorded'}")
        for finding in evaluations:
            with ui.expansion(
                f"Requirement · {finding.requirement_id} · {finding.status.value}"
            ).classes("w-full orbix-card"):
                ui.label(finding.description)
                ui.label(f"Facts: {', '.join(finding.fact_fields) or 'None'}")
                ui.label(f"Sources: {', '.join(finding.source_ids) or 'None'}")
        for source in sources:
            with ui.expansion(
                f"Source · {source.source_id} · {source.title} · {source.verification_status.value}"
            ).classes("w-full orbix-card"):
                ui.label(source.relevant_section or "No relevant section recorded.")
                ui.label(source.verification_notes or "No review notes.")
        if not rules:
            ui.label("No requirement nodes exist because no regulatory rules are active.").classes(
                "text-amber-200"
            )

    page_shell("/nexus", "Nexus · Relationship Intelligence", content)


@orbix_page("/evidence")
def evidence() -> None:
    profile, rules, _ = catalog_state()

    def handle_upload(event) -> None:
        try:
            with MeasuredOperation(repository, "document_extraction"):
                result = evidence_service.ingest(
                    event.name,
                    event.content.read(),
                    profile.profile_id,
                    profile.profile_version,
                    event.type,
                )
        except (ValueError, OSError) as error:
            logger.warning("Evidence upload rejected: %s", error)
            ui.notify(str(error), type="negative", timeout=7000)
            return
        except sqlite3.Error:
            logger.exception("Evidence metadata could not be persisted.")
            ui.notify(
                "Evidence storage failed. The application log contains the error.",
                type="negative",
            )
            return
        if result.duplicate:
            ui.notify("Duplicate evidence detected by SHA-256.", type="warning")
        else:
            ui.notify(
                f"Evidence stored with status {result.record.status.value}. Review extracted text before using it.",
                type="positive",
            )
        ui.navigate.to("/evidence")

    def preview(record: EvidenceRecord) -> None:
        try:
            text = evidence_service.preview_text(record.evidence_id)
        except (ValueError, OSError) as error:
            ui.notify(f"Preview unavailable: {error}", type="negative")
            return
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-4xl"):
            ui.label(f"Untrusted extracted text · {record.display_name}").classes(
                "text-xl font-semibold"
            )
            ui.textarea(value=text or "No text could be extracted.").classes("w-full").props(
                "readonly autogrow"
            )
            for candidate in extract_candidate_facts(text, record.evidence_id):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label(f"Information to check · {candidate.field_id}: {candidate.value}")
                    ui.button(
                        "Add for review",
                        on_click=lambda candidate=candidate: save_candidate_fact(candidate),
                    ).props("outline color=cyan")
            ui.button("Close", on_click=dialog.close).props("color=cyan")
        dialog.open()

    def review(record: EvidenceRecord, status: str, note: str) -> None:
        try:
            updated = evidence_service.update_review(
                record.evidence_id,
                EvidenceStatus(status),
                note,
            )
        except (ValueError, OSError) as error:
            ui.notify(str(error), type="negative")
            return
        ui.notify(
            f"Review status saved as {updated.status.value}. This does not authenticate the document.",
            type="positive",
        )
        ui.navigate.to("/evidence")

    def link_evidence(record: EvidenceRecord, fact_id: str) -> None:
        if not fact_id:
            ui.notify("Select a fact to link.", type="warning")
            return
        try:
            evidence_service.link_fact(record.evidence_id, fact_id)
        except ValueError as error:
            ui.notify(str(error), type="negative")
            return
        ui.notify("Evidence-to-fact link saved.", type="positive")
        ui.navigate.to("/evidence")

    def link_checklist(record: EvidenceRecord, requirement_id: str) -> None:
        if not requirement_id:
            ui.notify("Select a checklist item to link.", type="warning")
            return
        try:
            evidence_service.link_requirement(record.evidence_id, requirement_id)
        except ValueError as error:
            ui.notify(str(error), type="negative")
            return
        ui.notify("Evidence-to-checklist link saved; review is still required.", type="positive")
        ui.navigate.to("/evidence")

    def content() -> None:
        ui.label(
            f"PDF, JPG, JPEG, or PNG · maximum {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"
        ).classes("orbix-muted")
        ui.label(
            "Files are stored outside the public web directory under the private data directory. "
            "Text is extracted locally; document contents are not sent to an LLM."
        )
        ui.label(
            "Upload does not prove authenticity, legal validity, or government acceptance."
        ).classes("text-amber-200")
        upload = ui.upload(
            on_upload=handle_upload,
            on_rejected=lambda: ui.notify(
                "The browser rejected the file type or size.", type="warning"
            ),
            max_file_size=MAX_UPLOAD_BYTES,
            auto_upload=True,
            label="Upload evidence",
        )
        upload.props('accept=".pdf,.jpg,.jpeg,.png"')

        with ui.expansion("Download synthetic test documents").classes("w-full orbix-card"):
            ui.label(
                "Every sample is visibly marked synthetic. Samples include complete, incomplete, and conflicting evidence."
            )
            for key, title in synthetic_document_types():
                ui.button(
                    f"Download · {title}",
                    on_click=lambda key=key, title=title: ui.download(
                        synthetic_document_pdf(key),
                        f"SYNTHETIC-{key}.pdf",
                        "application/pdf",
                    ),
                ).props("outline color=cyan")

        records = [record for record in evidence_service.list_records() if record.profile_id == profile.profile_id]
        checklist_options = {
            requirement.evidence_id: f"{requirement.description} ({requirement.evidence_id})"
            for rule in rules for requirement in rule.evidence_requirements
        }
        ui.label(f"{len(records)} stored evidence file(s)").classes("text-xl font-semibold")
        if not records:
            ui.label("No documents have been uploaded.").classes("orbix-muted")
        for record in records:
            with ui.card().classes("w-full orbix-card").props(
                f'id="document-{record.evidence_id.encode("utf-8").hex()}"'
            ):
                ui.label(f"{record.display_name} · {record.status.value}").classes(
                    "font-semibold"
                )
                ui.label(
                    f"{record.size_bytes} bytes · SHA-256 {record.sha256[:16]}… · "
                    f"{record.created_at.isoformat()}"
                ).classes("orbix-muted")
                if record.extraction_note:
                    ui.label(record.extraction_note).classes("orbix-muted")
                with ui.row().classes("w-full items-center"):
                    ui.button("Preview extracted text", on_click=lambda record=record: preview(record)).props(
                        "outline color=cyan"
                    )
                    field_select = ui.select(
                        options={
                            fact.fact_id: field_id
                            for field_id, fact in profile.facts.items()
                        },
                        label="Link to fact",
                    )
                    ui.button(
                        "Link",
                        on_click=lambda record=record, field_select=field_select: link_evidence(
                            record, field_select.value
                        ),
                    ).props("outline color=cyan")
                    checklist_select = ui.select(options=checklist_options, label="Link to checklist item")
                    ui.button(
                        "Link checklist",
                        on_click=lambda record=record, checklist_select=checklist_select: link_checklist(
                            record, checklist_select.value
                        ),
                    ).props("outline color=cyan")
                if record.linked_requirement_ids:
                    ui.label(f"Legacy requirement links: {', '.join(record.linked_requirement_ids)}").classes("orbix-muted")
                if record.linked_checklist_ids:
                    ui.label(f"Checklist IDs: {', '.join(record.linked_checklist_ids)}").classes("orbix-muted")
                status_select = ui.select(
                    options=[status.value for status in EvidenceStatus],
                    value=record.status.value,
                    label="Review status",
                )
                note_input = ui.input(
                    "Review note (does not establish authenticity)",
                    value=record.review_note or "",
                ).classes("w-full")
                ui.button(
                    "Save review",
                    on_click=lambda record=record, status_select=status_select, note_input=note_input: review(
                        record, status_select.value, note_input.value or ""
                    ),
                ).props("color=cyan")

    page_shell("/evidence", "Evidence Centre", content)


@orbix_page("/voice")
def voice() -> None:
    recognized_transcript: str | None = None
    recognition_active = False
    recognition_generation = 0
    speech_start: Any = None
    speech_stop: Any = None
    speech_status: Any = None
    candidate_area: Any = None
    speech_script = (Path(__file__).parent / "orbix" / "speech_recognition.js").read_text(encoding="utf-8")
    ui.add_head_html(f"<script>{speech_script}</script>")

    def add_transcript_candidate(fact: BusinessFact) -> None:
        profile, _, _ = catalog_state()
        try:
            updated, event_type, details = prepare_transcript_candidate(profile, fact)
        except DuplicateTranscriptCandidate as error:
            existing = profile.facts[error.field_id]
            with candidate_area:
                with ui.card().classes("w-full orbix-card"):
                    ui.label(
                        "This candidate was not saved: the same value already exists."
                    ).classes("text-amber-200")
                    ui.label(
                        f"Existing source: {existing.source_type} · status: {existing.status.value}"
                    )
                    if existing.source_type == "synthetic_demo":
                        ui.label(
                            "This is a demo input, not a user-provided fact. If it is inappropriate, "
                            "reject it and submit your transcript again."
                        ).classes("orbix-muted")
                    ui.link("Review existing information",
                            f"/review#review-{fact_review_anchor(error.field_id)}")
            return
        except ValueError as error:
            ui.notify(str(error), type="warning")
            return
        saved = save_profile(updated, event_type, details)
        if saved:
            message = (
                "Conflicting values saved for review in Business Identity."
                if event_type == "transcript_fact_conflict_detected"
                else "Transcript value saved as unconfirmed."
            )
            ui.notify(message, type="positive")
            ui.navigate.to("/voice")

    def add_voice_correction(text: str, source_type: str, consent: bool) -> None:
        profile, _, _ = catalog_state()
        try:
            fields = correction_target_fields(text)
            if len(fields) > 1:
                raise ValueError("Identify one correction target at a time.")
            if fields and fields != {"annual_turnover"}:
                saved = repository.record_voice_fact_correction(
                    profile.profile_id, profile.profile_version, field_id=next(iter(fields)),
                    utterance=text, source_type=source_type, consent=consent,
                )
            else:
                saved = repository.record_voice_turnover_correction(
                    profile.profile_id, profile.profile_version, text,
                    source_type=source_type, consent=consent,
                )
        except (ValueError, ProfileVersionConflictError, UnresolvedFactConflictError) as error:
            ui.notify(str(error), type="warning", timeout=7000)
            return
        if saved.profile_version == profile.profile_version:
            ui.notify("This correction already needs review. Review the existing correction.", type="warning")
            ui.navigate.to("/identity")
            return
        ui.notify(
            f"Correction saved for review in profile version {saved.profile_version}. "
            "The original fact remains unchanged and is not usable until reviewed.",
            type="positive",
        )
        ui.navigate.to("/identity")

    async def capture(language: str, transcript_input) -> None:
        nonlocal recognized_transcript, recognition_active, recognition_generation
        if recognition_active:
            return
        recognition_active = True
        recognition_generation += 1
        generation = recognition_generation
        speech_start.disable()
        speech_stop.enable()
        speech_status.text = "Listening... Speak clearly, then check the text below."
        speech_status.classes(add="orbix-listening")
        try:
            with MeasuredOperation(repository, "speech_transcription", {"language": language}) as operation:
                try:
                    result = await ui.run_javascript(
                        f"return await window.orbixSpeech.start({transcript_input.id}, {json.dumps(language)});",
                        timeout=20.0,
                    )
                except TimeoutError:
                    operation.details["outcome"] = "timeout"
                    raise
                outcome = browser_speech_outcome(result)
                operation.details["outcome"] = outcome
                if outcome != "success":
                    operation.mark_failed()
        except TimeoutError:
            speech_status.text = "Listening took too long. Try again or type your message."
            ui.notify("Browser speech recognition timed out.", type="negative")
            return
        finally:
            if generation == recognition_generation:
                recognition_active = False
                speech_start.enable()
                speech_stop.disable()
                speech_status.classes(remove="orbix-listening")
        if generation != recognition_generation:
            return
        if isinstance(result, dict) and result.get("error") in {"stopped", "edited"}:
            if result["error"] == "edited":
                speech_status.text = "Your edit was kept. The later speech result was not used."
                ui.notify("The transcript was edited while listening; the later result was not applied.", type="warning")
            return
        if outcome == "unsupported":
            speech_status.text = "This browser cannot use speech recognition. You can type instead."
            ui.notify(
                "This browser does not expose SpeechRecognition. Use the typed transcript instead.",
                type="warning",
            )
            return
        if outcome in {"recognition_error", "network_error", "permission_denied", "timeout"}:
            speech_status.text = {
                "permission_denied": "Microphone access was denied. Allow it in your browser or type instead.",
                "network_error": "Your browser could not reach its speech service. Check your connection or type instead.",
                "recognition_error": "Speech could not be recognised. Try again or type instead.",
                "timeout": "Listening took too long. Try again or type instead.",
            }[outcome]
            ui.notify(speech_status.text, type="negative")
            return
        if outcome != "success":
            speech_status.text = "No speech was received. Try again or type instead."
            ui.notify(
                "No usable speech transcript was received. Try again or enter text.",
                type="negative",
            )
            return
        recognized_transcript = result["transcript"]
        speech_status.text = "Speech received. Check and edit the text before sending."

    async def stop_capture(transcript_input) -> None:
        nonlocal recognition_active, recognition_generation
        if not recognition_active:
            return
        recognition_generation += 1
        speech_status.text = "Listening stopped. You can type or start again."
        speech_status.classes(remove="orbix-listening")
        try:
            await ui.run_javascript(f"window.orbixSpeech.stop({transcript_input.id});")
        except TimeoutError:
            ui.notify("Could not stop browser speech recognition.", type="negative")
        finally:
            recognition_active = False
            speech_start.enable()
            speech_stop.disable()

    def content() -> None:
        nonlocal speech_start, speech_stop, speech_status, candidate_area, recognized_transcript
        attachment_area: Any = None

        def document_details(record: EvidenceRecord) -> None:
            with ui.dialog().props("persistent") as dialog, ui.card().classes("w-full max-w-lg orbix-card"):
                ui.label(record.display_name).classes("text-xl font-semibold")
                ui.label(f"Uploaded: {record.created_at.astimezone().strftime('%d %b %Y %H:%M')}")
                ui.label(f"Current status: {record.status.value.replace('_', ' ')}")
                ui.label("Review does not establish authenticity or government acceptance.").classes("orbix-muted")
                status_select = ui.select(
                    options=[status.value for status in EvidenceStatus], value=record.status.value,
                    label="Review status",
                ).classes("w-full")
                note = ui.input("Review note", value=record.review_note or "").classes("w-full")
                feedback = ui.label().classes("orbix-alert").props('role="alert"')
                feedback.set_visibility(False)

                def save_document_review() -> None:
                    try:
                        evidence_service.update_review(
                            record.evidence_id, EvidenceStatus(status_select.value), note.value or "",
                            expected_updated_at=record.updated_at,
                        )
                    except (ValueError, OSError, sqlite3.Error) as error:
                        feedback.text = str(error)
                        feedback.set_visibility(True)
                        return
                    dialog.close()
                    render_documents()
                    ui.notify("Document review saved. It does not authenticate the document.", type="positive")

                with ui.row():
                    ui.button("Save review", on_click=save_document_review).props("color=cyan")
                    ui.button("Cancel", on_click=dialog.close).props("flat color=cyan")
                    ui.link("More document details", f"/evidence#document-{record.evidence_id.encode('utf-8').hex()}")
            dialog.open()

        def render_documents() -> None:
            attachment_area.clear()
            records = [
                record for record in evidence_service.list_records()
                if record.profile_id == profile_template.profile_id
            ]
            if not records:
                return
            with attachment_area:
                with ui.expansion("Profile documents", icon="attach_file").classes("w-full"):
                    for record in records:
                        with ui.row().classes("w-full items-center justify-between"):
                            ui.label(f"{record.display_name} · Uploaded · {record.status.value.replace('_', ' ')}")
                            ui.button("Document details", on_click=lambda record=record: document_details(record)).props(
                                "flat color=cyan"
                            )
                    ui.label("Uploading a document does not confirm its validity.").classes("orbix-muted")

        def attachment_section() -> None:
            nonlocal attachment_area
            attachment_area = ui.column().classes("w-full")
            render_documents()

        def upload_document(event) -> None:
            profile = repository.load_latest(profile_template.profile_id)
            if profile is None:
                ui.notify("Your business profile is unavailable. Refresh and try again.", type="negative")
                return
            try:
                with MeasuredOperation(repository, "document_extraction"):
                    result = evidence_service.ingest(
                        event.name, event.content.read(), profile.profile_id, profile.profile_version, event.type,
                    )
            except (ValueError, OSError) as error:
                logger.warning("Evidence upload rejected: %s", error)
                ui.notify(str(error), type="negative", timeout=7000)
                return
            except sqlite3.Error:
                logger.exception("Evidence metadata could not be persisted.")
                ui.notify("Document storage failed. Please retry.", type="negative")
                return
            if result.duplicate:
                if result.record.profile_id != profile.profile_id:
                    ui.notify("This document could not be added to this profile.", type="warning")
                else:
                    ui.notify("This document is already stored. It was not uploaded again.", type="warning")
            else:
                ui.notify("Document uploaded. It still needs review.", type="positive")
            render_documents()

        with ui.dialog() as attachment_dialog, ui.card().classes("w-full max-w-lg orbix-card"):
            ui.label("Add a supporting document").classes("text-xl font-semibold")
            ui.label(
                "Choose a PDF or image from your device. It will be stored locally for review; "
                "uploading does not prove it is valid or accepted."
            ).classes("orbix-muted")
            upload = ui.upload(
                on_upload=upload_document,
                on_rejected=lambda: ui.notify("The file type or size is not supported.", type="warning"),
                max_file_size=MAX_UPLOAD_BYTES, auto_upload=True, label="Choose document",
            )
            upload.props('accept=".pdf,.jpg,.jpeg,.png"')
            ui.button("Close", on_click=attachment_dialog.close).props("flat color=cyan")

        with ui.row().classes("orbix-conversation-layout") as chat_layout:
            sidebar = ui.column().classes("orbix-chat-sidebar")
        with ui.card().classes("w-full orbix-card orbix-chat-window p-4") as chat_window:
            with ui.row().classes("w-full items-center justify-between flex-wrap"):
                with ui.row().classes("items-center"):
                    ui.button(icon="menu", on_click=lambda: ui.run_javascript(
                        f"const e = document.getElementById('c{chat_layout.id}'); "
                        "if (e) e.classList.toggle(matchMedia('(max-width: 1023px)').matches ? "
                        "'orbix-sidebar-open' : 'orbix-sidebar-collapsed');"
                    )).props('flat round aria-label="Toggle conversation sidebar"')
                    with ui.column().classes("gap-0"):
                        chat_title = ui.label("New conversation").classes("font-semibold")
                        ui.label("Business compliance assistant").classes("orbix-muted text-sm")
                with ui.row().classes("items-center"):
                    language = ui.select(
                        options={"en-IN": "English (India)", "hi-IN": "Hindi", "mr-IN": "Marathi (India)"},
                        value="en-IN", label="Speech language",
                    ).props('dense aria-label="Speech language"')
                    ui.link("Review centre", "/review")
            use_conversation_transcript = conversation_panel(
                repository, profile_template.profile_id, external_composer=True, chat_mode=True,
                render_attachments=attachment_section,
                sidebar=sidebar, title_label=chat_title,
            )
            speech_status = ui.label("").classes("orbix-muted text-sm").props(
                'role="status" aria-live="polite"'
            )
            ui.label(
                "Your browser needs microphone permission for speech and may process audio. "
                "ORBIX stores no audio; business understanding is English only."
            ).classes("orbix-muted text-xs")
            with ui.row().classes("w-full items-end flex-nowrap orbix-chat-composer"):
                ui.button(icon="attach_file", on_click=attachment_dialog.open).props(
                    'flat round aria-label="Attach a document"'
                )
                transcript = ui.textarea(
                    "Your message", placeholder="Tell ORBIX about your business",
                ).classes("orbix-chat-input").props('autogrow aria-label="Your message"')
                def clear_speech_origin(event) -> None:
                    nonlocal recognized_transcript
                    if not event.value:
                        recognized_transcript = None

                transcript.on_value_change(clear_speech_origin)
                speech_start = ui.button(
                    icon="mic", on_click=lambda: capture(language.value, transcript),
                ).props('flat round color=cyan aria-label="Start listening"')
                speech_stop = ui.button(
                    icon="stop", on_click=lambda: stop_capture(transcript),
                ).props('flat round color=cyan aria-label="Stop listening"')
                speech_stop.disable()

                async def submit_transcript() -> None:
                    nonlocal recognized_transcript
                    if recognition_active:
                        ui.notify("Stop listening before sending your message.", type="warning")
                        return
                    text = transcript.value or ""
                    original = recognized_transcript
                    sent = await use_conversation_transcript(
                        text,
                        "typed_transcript" if original is None else
                        "browser_speech_transcript" if text == original else
                        "edited_browser_speech_transcript",
                        original,
                    )
                    if sent:
                        if transcript.value == text and recognized_transcript == original and not recognition_active:
                            transcript.value = ""
                            recognized_transcript = None
                        if not recognition_active:
                            speech_status.text = "Message sent. You can add more information."

                ui.button("Send", icon="send", on_click=submit_transcript).props('color=cyan aria-label="Send to ORBIX"')
            speech_start.on("click", js_handler=f"() => window.orbixSpeech.prepare({transcript.id})")
            transcript.on(
                "keydown", submit_transcript,
                js_handler="(event) => { if (event.key === 'Enter' && !event.shiftKey && !event.repeat && !event.isComposing) { event.preventDefault(); emit(); } }",
            )
            ui.label("Edit before sending · Enter to send · Shift+Enter for a new line").classes("orbix-muted text-xs")
        chat_window.move(chat_layout)
        advanced = ui.expansion("Advanced transcript tools").classes("w-full orbix-card")
        with advanced:
            ui.label("These optional tools prepare information for review without sending a conversation message.").classes("orbix-muted")
            candidate_area = ui.column().classes("w-full gap-3")

        def parse_transcript() -> None:
            candidate_area.clear()
            text = transcript.value or ""
            source_type: Literal[
                "typed_transcript", "browser_speech_transcript", "edited_browser_speech_transcript"
            ]
            if recognized_transcript is None:
                source_type = "typed_transcript"
            elif text == recognized_transcript:
                source_type = "browser_speech_transcript"
            else:
                source_type = "edited_browser_speech_transcript"
            try:
                facts = parse_typed_transcript(text, source_type=source_type)
            except ValueError as error:
                if has_correction(text):
                    analysis = analyze_turnover_correction(text)
                    fields = correction_target_fields(text)
                    target = next(iter(fields)) if len(fields) == 1 else None
                    constitution_value = (
                        parse_constitution_correction(text)
                        if target == "business_constitution" else None
                    )
                    candidate_area.clear()
                    with candidate_area:
                        ui.label("Correction requires explicit review; no value has been changed.").classes(
                            "text-amber-200"
                        )
                        if analysis:
                            with ui.row().classes("w-full gap-6"):
                                with ui.column():
                                    ui.label("Earlier statement")
                                    ui.label(analysis.original_utterance or "Use the existing profile value.")
                                with ui.column():
                                    ui.label("Correction statement")
                                    ui.label(analysis.correction_utterance)
                            if target == "business_constitution" and constitution_value is not None:
                                ui.label(f"Parsed candidate: {constitution_value}")
                            elif target in {None, "annual_turnover"} and analysis.value is not None:
                                ui.label(
                                    f"Parsed candidate: {analysis.value} INR · {analysis.qualifier}"
                                )
                            else:
                                ui.label(
                                    "The correction is incomplete or ambiguous. It will remain unresolved."
                                )
                        consent = ui.checkbox(
                            "I consent to storing this transcript for correction review"
                        )
                        ui.button(
                            f"Save {target.replace('_', ' ') if target else 'turnover'} correction for review",
                            on_click=lambda: add_voice_correction(text, source_type, consent.value),
                        ).props("outline color=cyan")
                    return
                ui.notify(str(error), type="warning", timeout=7000)
                return
            with candidate_area:
                if not facts:
                    ui.label(
                        "No supported candidates found. Use field:value or a supported English turnover expression."
                    ).classes("orbix-muted")
                for fact in facts:
                    with ui.card().classes("w-full orbix-card"):
                        if fact.field_id == "annual_turnover":
                            ui.label("Field: Annual turnover")
                            ui.label(f"Value: {format_inr(fact.value)}")
                            ui.label(f"Numeric representation: {fact.value}")
                        else:
                            ui.label(f"Candidate · {fact.field_id}: {fact.value}")
                        if fact.value_qualifier:
                            ui.label(
                                f"Precision: {fact.value_qualifier}"
                                + (" · an exact value is needed for regulatory rules."
                                   if fact.value_qualifier == "approximate" else "")
                            ).classes("text-amber-200")
                        ui.label(
                            f"Status: Pending human review · source: {fact.source_type} · "
                            "requires user confirmation · not used by regulatory rules yet."
                        ).classes("text-amber-200")
                        ui.button(
                            "Add as unconfirmed fact",
                            on_click=lambda fact=fact: add_transcript_candidate(fact),
                        ).props("outline color=cyan")

        with advanced:
            ui.button("Extract candidate fields from transcript", on_click=parse_transcript).props(
                "outline color=cyan"
            )

    page_shell("/voice", "Voice Interface", content)


@orbix_page("/simulate")
def simulate() -> None:
    profile, rules, sources = catalog_state()

    def save_simulation(title: str, payload: dict[str, Any]) -> None:
        try:
            repository.save_scenario_run(
                {
                    "simulation_id": str(uuid4()),
                    "profile_id": profile.profile_id,
                    "profile_version": profile.profile_version,
                    "title": title,
                    "synthetic": True,
                    "payload": payload,
                }
            )
        except ProfileVersionConflictError as error:
            ui.notify(str(error), type="warning", timeout=7000)
            return
        ui.notify("Simulation saved separately; the business profile was not changed.", type="positive")

    def content() -> None:
        ui.label(
            "The live comparison uses only active verified rules. Each prebuilt workflow below is explicitly synthetic and demonstrates engine behavior, not an FSSAI result."
        ).classes("text-amber-200")
        with ui.card().classes("w-full orbix-card"):
            ui.label("Compare a proposed profile change").classes("text-xl font-semibold")
            ui.label(
                "Proposed facts are evaluated on a deep copy. They are never saved unless you separately edit the profile."
            ).classes("orbix-muted")
            controls = {
                field_id: ui.input(field_id, value=display_value(fact.value)).classes("w-full")
                for field_id, fact in profile.facts.items()
            }
            confirm_proposal = ui.checkbox("I confirm the proposed values for this simulation")
            live_output = ui.column().classes("w-full")

            def run_live_scenario() -> None:
                live_output.clear()
                proposed_facts: dict[str, BusinessFact] = {}
                for field_id, control in controls.items():
                    value = parse_value((control.value or "").strip())
                    original = profile.facts[field_id]
                    if value == original.value:
                        continue
                    confirmed = confirm_proposal.value
                    proposed_facts[field_id] = BusinessFact(
                        fact_id=original.fact_id,
                        field_id=field_id,
                        value=value,
                        status=FactStatus.CONFIRMED if confirmed else FactStatus.EXTRACTED,
                        source_type="scenario",
                        requires_confirmation=not confirmed,
                        evidence_ids=original.evidence_ids,
                    )
                if not proposed_facts:
                    ui.notify("No changed values to compare.", type="warning")
                    return
                try:
                    with MeasuredOperation(repository, "scenario_comparison"):
                        result = compare_scenario(profile, proposed_facts, rules, sources)
                except ValueError as error:
                    ui.notify(str(error), type="warning", timeout=7000)
                    return
                with live_output:
                    ui.label(f"Changed facts: {', '.join(result.changed_fields)}")
                    if not result.original_evaluations:
                        ui.label(
                            "No real requirements are active. This comparison cannot determine whether the FSSAI pathway changes."
                        ).classes("text-amber-200")
                    for change in result.requirement_changes:
                        ui.label(
                            f"{change.requirement_id}: {change.before.value} → {change.after.value}"
                        )
                    ui.label(
                        f"Unchanged requirements: {', '.join(result.unchanged_requirements) or 'None'}"
                    )
                    ui.label(
                        f"Newly unresolved: {', '.join(result.newly_unresolved_requirements) or 'None'}"
                    )
                    ui.button(
                        "Save this simulation record",
                        on_click=lambda: save_simulation(
                            "Live profile comparison",
                            result.model_dump(mode="json"),
                        ),
                    ).props("outline color=cyan")

            ui.button("Compare without saving profile", on_click=run_live_scenario).props(
                "color=cyan"
            )

        with ui.card().classes("w-full orbix-card"):
            ui.label("Five repeatable synthetic scenario workflows").classes(
                "text-xl font-semibold"
            )
            selected = ui.select(
                options=DEMO_SCENARIOS,
                value=1,
                label="Select synthetic scenario",
            ).classes("w-full")
            demo_output = ui.column().classes("w-full gap-3")

            def run_selected_demo() -> None:
                number = int(selected.value)
                result = run_demo_scenario(number)
                demo_output.clear()
                with demo_output:
                    ui.label(f"DEMO ONLY · Scenario {number}: {DEMO_SCENARIOS[number]}").classes(
                        "text-amber-200 font-semibold"
                    )
                    if number == 1:
                        simulation = result["simulation"]
                        ui.label(
                            f"Original path value: alpha · simulated value: beta · changed facts: {', '.join(simulation.changed_fields)}"
                        )
                        for item in simulation.requirement_changes:
                            ui.label(
                                f"{item.requirement_id}: {item.before.value} → {item.after.value}"
                            )
                        payload = simulation.model_dump(mode="json")
                    else:
                        for item in result["evaluations"]:
                            with ui.card().classes("w-full bg-[#0b2b48]"):
                                ui.label(
                                    f"{item.requirement_id} · {item.status.value}"
                                ).classes("font-semibold")
                                ui.label(item.description).classes("orbix-muted")
                                for conflict in item.source_conflicts:
                                    ui.label(
                                        f"Source conflict · affected requirement: {item.requirement_id}"
                                    ).classes("text-amber-200 font-semibold")
                                    for claim in conflict.claims:
                                        ui.label(
                                            f"{claim.source_id} · SYNTHETIC DEMO ONLY: "
                                            f"{conflict.field_id} must equal {json.dumps(claim.value)}"
                                        )
                                    ui.label(conflict.reason).classes("orbix-muted")
                                for condition in item.condition_evaluations:
                                    for line in format_condition_evaluation(condition):
                                        ui.label(line).classes("orbix-muted")
                                if item.reasons:
                                    ui.label(" · ".join(item.reasons)).classes("orbix-muted")
                        for issue in result["issues"]:
                            ui.label(f"Clarification: {issue.title}")
                        if "draft_request" in result:
                            ui.label("Mock escalation · human review required").classes(
                                "text-amber-200 font-semibold"
                            )
                            ui.label(result["draft_request"]).classes("whitespace-pre-wrap")
                        payload = {
                            "evaluations": [
                                item.model_dump(mode="json")
                                for item in result["evaluations"]
                            ],
                            "issues": [
                                item.model_dump(mode="json")
                                for item in result["issues"]
                            ],
                            "draft": result["draft"].model_dump(mode="json"),
                        }
                        if "draft_request" in result:
                            payload["draft_request"] = result["draft_request"]
                    ui.button(
                        "Save this synthetic run",
                        on_click=lambda number=number, payload=payload: save_simulation(
                            f"Synthetic scenario {number}", payload
                        ),
                    ).props("outline color=cyan")

            ui.button("Run selected synthetic scenario", on_click=run_selected_demo).props(
                "color=cyan"
            )
            saved_runs = repository.list_scenario_runs()
            if saved_runs:
                ui.label("Explicitly saved simulation runs").classes("font-semibold")
                for record in saved_runs[:10]:
                    ui.label(
                        f"{record.get('title', 'Simulation')} · v{record.get('profile_version')}"
                    )

    page_shell("/simulate", "Scenario Simulator", content)


@orbix_page("/review")
def review_centre() -> None:
    profile, rules, sources = catalog_state()
    documents = evidence_service.list_records()
    held = bool(profile.pending_correction_intents)
    evaluations = [] if held else evaluate_current(profile, rules, sources)
    issues = [] if held else build_clarification_issues(profile, evaluations, sources)
    summary = review_summary(profile, documents, issues)
    correction_history = recent_correction_decisions(profile.profile_id, repository.list_events(limit=100))
    checklist = [] if held else build_dossier(
        profile, rules, sources, evidence_records=[item.model_dump(mode="json") for item in documents],
        test_fixture=TEST_FIXTURE_MODE,
    ).document_checklist
    missing_documents = {item.evidence_id: item for item in checklist if item.missing}
    busy = False

    def conversation_for(fact: BusinessFact) -> str | None:
        if fact.pending_evidence or fact.contradicts:
            return None
        if fact.pending_corrections:
            return next((item.session_id for item in fact.pending_corrections if item.channel == "conversation"), None)
        if fact.pending_transcript:
            references = [fact.pending_transcript.source_reference]
        else:
            references = [fact.source_reference]
        for reference in references:
            if reference:
                session = repository.conversation_message_session(profile.profile_id, reference)
                if session:
                    return session
        return None

    sessions = {fact.field_id: conversation_for(fact) for fact in summary.facts}

    def ask_fact_review(fact: BusinessFact, choice: str) -> None:
        nonlocal busy
        if busy:
            return
        confirming = choice in {"confirm", "existing", "alternative"}
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-lg orbix-card"):
            ui.label("Confirm your choice").classes("text-xl font-semibold")
            ui.label(
                f"{'Confirm' if confirming else 'Reject'} {fact.field_id.replace('_', ' ')}?"
            )
            ui.label(
                "Confirmation records your decision. Only confirmed, exact information can support applicable rules."
                if confirming else
                "Rejection keeps this information out of calculations and records your decision."
            ).classes("orbix-muted")
            if TEST_FIXTURE_MODE:
                ui.label("Test information · fictional, not a real business").classes("orbix-example")
            elif fact.source_type == "synthetic_demo":
                ui.label("This is fictional demo information, not real-world verification.").classes("orbix-alert")
            reviewer = ui.input("Your name", value="user").classes("w-full")

            def commit() -> None:
                nonlocal busy
                if busy:
                    return
                busy = True
                saved = None
                try:
                    name = (reviewer.value or "").strip()
                    if choice in {"existing", "alternative"} and fact.pending_transcript:
                        prepared = resolve_transcript_conflict(
                            profile, fact.field_id, choose_candidate=choice == "alternative", reviewer=name,
                        )
                    elif choice in {"existing", "alternative"} and fact.pending_evidence:
                        prepared = resolve_evidence_conflict(
                            profile, fact.field_id, choose_candidate=choice == "alternative", reviewer=name,
                        )
                    elif fact.source_type == "synthetic_demo":
                        prepared = prepare_fact_review(profile, fact.field_id, confirm=confirming, reviewer=name)
                    else:
                        prepared = prepare_candidate_review(profile, fact.field_id, confirm=confirming, reviewer=name)
                    saved = repository.save(*prepared)
                except (ValueError, ProfileVersionConflictError, UnresolvedFactConflictError) as error:
                    ui.notify(f"Could not save your choice: {error}", type="warning", timeout=7000)
                except sqlite3.Error:
                    logger.exception("Fact review could not be saved.")
                    ui.notify("The review could not be saved. Please try again.", type="negative")
                finally:
                    busy = False
                if saved:
                    dialog.close()
                    ui.notify("Your review was saved.", type="positive")
                    ui.navigate.to("/review")

            with ui.row().classes("w-full flex-wrap"):
                ui.button("Yes, save my choice", on_click=commit).props("color=cyan")
                ui.button("Go back", on_click=dialog.close).props("outline color=cyan")
        dialog.open()

    def ask_document_review(record: EvidenceRecord, confirm: bool) -> None:
        nonlocal busy
        if busy:
            return
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-lg orbix-card"):
            ui.label("Review this document").classes("text-xl font-semibold")
            ui.label(f"{'Mark reviewed' if confirm else 'Reject'}: {record.display_name}")
            ui.label(
                "Your decision does not authenticate the document or mean the government accepted it."
            ).classes("orbix-muted")
            note = ui.input("Review note (required when marking reviewed)").classes("w-full")

            def commit() -> None:
                nonlocal busy
                if busy:
                    return
                busy = True
                saved = False
                try:
                    evidence_service.update_review(
                        record.evidence_id, EvidenceStatus.CONFIRMED if confirm else EvidenceStatus.REJECTED,
                        note.value or "", expected_updated_at=record.updated_at,
                    )
                    saved = True
                except (ValueError, OSError) as error:
                    ui.notify(f"Could not save your review: {error}", type="warning", timeout=7000)
                except sqlite3.Error:
                    logger.exception("Document review could not be saved.")
                    ui.notify("The review could not be saved. Please try again.", type="negative")
                finally:
                    busy = False
                if saved:
                    dialog.close()
                    ui.notify("Your document review was saved.", type="positive")
                    ui.navigate.to("/review")

            with ui.row().classes("w-full flex-wrap"):
                ui.button("Yes, save my choice", on_click=commit).props("color=cyan")
                ui.button("Go back", on_click=dialog.close).props("outline color=cyan")
        dialog.open()

    def fact_card(fact: BusinessFact) -> None:
        field_id = fact.field_id
        session = sessions[field_id]
        conflict = bool(
            fact.pending_transcript or fact.pending_evidence or fact.pending_corrections
            or fact.contradicts or fact.status is FactStatus.CONTRADICTORY
        )
        with ui.card().classes("w-full orbix-card orbix-review-row").props(f'id="review-{fact_review_anchor(field_id)}"'):
            ui.label(field_id.replace("_", " ").capitalize()).classes("font-semibold")
            if field_id == "annual_turnover" and isinstance(fact.value, (int, float)) and not isinstance(fact.value, bool):
                ui.label(format_inr(fact.value)).classes("orbix-review-value")
            else:
                ui.label(display_value(fact.value) if fact.value is not None else "No value recorded").classes("orbix-review-value")
            if TEST_FIXTURE_MODE:
                ui.label("Test information · fictional, not a real business").classes("orbix-example")
            elif fact.source_type == "synthetic_demo":
                ui.label("Example information · fictional, not your business").classes("orbix-example")
            elif fact.source_type in {"browser_speech_transcript", "edited_browser_speech_transcript",
                                      "typed_transcript", "simulated_speech_transcript"}:
                ui.label("You provided this in a transcript or conversation.").classes("orbix-muted")
            elif fact.source_type == "document_candidate":
                ui.label("This information came from an uploaded document.").classes("orbix-muted")
            else:
                ui.label("This information was saved in your business profile.").classes("orbix-muted")
            if conflict:
                ui.label("Different or corrected information needs a choice before it can be used.").classes("orbix-alert")
                if fact.pending_transcript:
                    ui.label(f"Other transcript value: {display_value(fact.pending_transcript.value)}")
                    ui.label(f"Where it came from: {fact.pending_transcript.source_type}").classes("orbix-muted")
                if fact.pending_evidence:
                    ui.label(f"Document value: {display_value(fact.pending_evidence.value)}")
                    ui.label(f"Document reference: {fact.pending_evidence.source_reference}").classes("orbix-muted")
            elif fact.value_qualifier == "approximate":
                ui.label("This amount is approximate. An exact reviewed amount is needed for calculations.").classes("orbix-alert")
            else:
                ui.label("Check this before it is used.").classes("orbix-muted")
            with ui.expansion("More details").classes("w-full"):
                ui.label(f"Where this information came from: {fact.source_type} · Status: {fact.status.value}")
                ui.label(f"Precision: {fact.value_qualifier or 'not specified'} · Recorded/updated: {fact.recorded_at.isoformat()}")
                if fact.source_utterance:
                    ui.label(f"Original excerpt: {fact.source_utterance}")
                ui.label(f"Document references: {', '.join(fact.evidence_ids) or 'none'}")
            if session:
                ui.label(f"Review in conversation {session[:8]} in the same browser tab.").classes("orbix-muted")
                ui.link("Open conversation review", "#conversation-review")
            elif conflict and (fact.pending_transcript or fact.pending_evidence) and not (
                fact.pending_corrections or fact.contradicts
            ):
                with ui.row().classes("w-full flex-wrap"):
                    ui.button("Keep existing information", on_click=lambda: ask_fact_review(fact, "existing")).props("outline color=cyan")
                    ui.button("Use the other information", on_click=lambda: ask_fact_review(fact, "alternative")).props("outline color=cyan")
            elif conflict or fact.status is not FactStatus.EXTRACTED:
                ui.link("Review details and corrections", f"/identity#detail-{fact_review_anchor(field_id)}")
            elif fact.source_type == "synthetic_demo" and field_id not in SYNTHETIC_DEMO_REVIEW_FIELDS:
                ui.link("Review this information", f"/identity#{fact_review_anchor(field_id)}")
            else:
                with ui.row().classes("w-full flex-wrap"):
                    ui.button("Use in example" if fact.source_type == "synthetic_demo" else "Confirm",
                              on_click=lambda: ask_fact_review(fact, "confirm")).props("color=cyan")
                    ui.button("Example is incorrect" if fact.source_type == "synthetic_demo" else "Incorrect",
                              on_click=lambda: ask_fact_review(fact, "reject")).props("outline color=cyan")

    def content() -> None:
        ui.label("Everything that needs your attention, in one place.").classes("orbix-muted")
        if held:
            ui.label(
                "A correction needs more detail. Requirements and document suggestions are paused until it is resolved."
            ).classes("orbix-alert").props('role="status"')
            ui.link("Continue the conversation", "/voice")
        with ui.element("div").classes("orbix-dashboard-grid"):
            summary_card("Information to confirm", str(summary.information_waiting), "Includes example information", "fact_check", "#review-information")
            summary_card("Documents to check", str(summary.documents_waiting), "Files waiting for review", "folder_open", "#review-documents")
            summary_card("Questions to answer", str(len(summary.clarifications) + len(profile.pending_correction_intents)), "Includes correction requests", "help_outline", "#review-questions")
            summary_card("Completed reviews", str(summary.completed_reviews), "Reviewed information and documents", "task_alt", "#review-completed")
        user_facts = [fact for fact in summary.facts if fact.source_type != "synthetic_demo"]
        with ui.card().classes("w-full orbix-card orbix-review-row"):
            ui.label("A good place to start").classes("orbix-eyebrow")
            if held:
                ui.label("Finish your correction first; other guidance is paused.")
                ui.link("Continue the conversation", "/voice")
            elif user_facts:
                ui.label(
                    "Check the test information before it is used in this scenario."
                    if TEST_FIXTURE_MODE else "Check the information you provided before it is used."
                )
                ui.link(
                    "Review test information" if TEST_FIXTURE_MODE else "Review your information",
                    f"#review-{fact_review_anchor(user_facts[0].field_id)}",
                )
            elif summary.documents_waiting:
                ui.label("Check the documents you added.")
                ui.link("See documents", "#review-documents")
            elif summary.facts:
                ui.label("The information below is fictional. Tell ORBIX about your own business instead.")
                ui.link("Talk or type to ORBIX", "/voice")
            elif summary.clarifications:
                ui.label("Answer a question to help clarify your next steps.")
                ui.link("See questions", "#review-questions")
            else:
                ui.label("Nothing needs your review right now.")
        with ui.element("h2").classes("text-2xl font-semibold m-0").props('id="review-information"'):
            ui.label("Information to confirm")
        if not summary.facts:
            ui.label("No information is waiting for confirmation.").classes("orbix-muted")
        for group_name, facts in group_review_facts(summary.facts).items():
            if not facts:
                continue
            with ui.expansion(f"{group_name} · {len(facts)}", icon="folder_open",
                              value=any(f.source_type != "synthetic_demo" for f in facts)).classes(
                                  "w-full orbix-card orbix-review-group"):
                for is_demo in (False, True):
                    group = [fact for fact in facts if (fact.source_type == "synthetic_demo") is is_demo]
                    if group:
                        ui.label(
                            "Test information — fictional" if TEST_FIXTURE_MODE else
                            "Example information — fictional" if is_demo else "Your information"
                        ).classes(
                            "font-semibold"
                        )
                    for fact in group:
                        fact_card(fact)
        if any(sessions.values()):
            with ui.expansion("Review conversation information", icon="chat", value=True).classes("w-full orbix-card").props('id="conversation-review"'):
                conversation_panel(repository, profile.profile_id, on_reviewed=lambda: ui.navigate.to("/review"))
        reviewed_facts = [
            fact for field_id, fact in profile.facts.items()
            if field_id != "schedule_1_screen" and fact.value is not None
            and fact.status in {FactStatus.CONFIRMED, FactStatus.REJECTED}
            and fact not in summary.facts
        ]
        reviewed_documents = [record for record in summary.documents
                              if record.status in {EvidenceStatus.CONFIRMED, EvidenceStatus.REJECTED}]
        with ui.expansion(f"Completed reviews · {summary.completed_reviews}", icon="task_alt").classes(
            "w-full orbix-card"
        ).props('id="review-completed"'):
            if correction_history:
                with ui.expansion("Recent correction decisions").classes("w-full"):
                    ui.label("The count above reflects current reviewed items, not the number of past decisions.").classes("orbix-muted")
                    for event in correction_history:
                        details = event["details"]
                        choice = "Kept original" if details.get("selection") == "original" else "Used correction"
                        ui.label(
                            f"{details.get('field_id', 'fact').replace('_', ' ').capitalize()} · {choice}"
                            f" · Reviewer: {details.get('reviewer', 'not recorded')} · {event['created_at']}"
                        )
            ui.link("View correction decision history", "/audit")
            if not reviewed_facts and not reviewed_documents:
                ui.label("No completed reviews yet.").classes("orbix-muted")
            if reviewed_facts:
                for is_demo in (False, True):
                    group = [fact for fact in reviewed_facts if (fact.source_type == "synthetic_demo") is is_demo]
                    if group:
                        ui.label(
                            "Test information — fictional" if TEST_FIXTURE_MODE else
                            "Fictional demo information" if is_demo else "Your information"
                        ).classes("font-semibold")
                    for fact in group:
                        with ui.card().classes("w-full orbix-card").props(f'id="review-{fact_review_anchor(fact.field_id)}"'):
                            ui.label(fact.field_id.replace("_", " ").capitalize()).classes("font-semibold")
                            ui.label(display_value(fact.value))
                            ui.label(
                                f"{'Confirmed' if fact.status is FactStatus.CONFIRMED else 'Rejected'}"
                                + (" · fictional demo, not verification" if is_demo else "")
                            ).classes("orbix-muted")
                            ui.link("View full details", f"/identity#{fact_review_anchor(fact.field_id)}")
            for record in reviewed_documents:
                ui.label(f"{record.display_name} · {'Reviewed' if record.status is EvidenceStatus.CONFIRMED else 'Rejected'}")
                ui.link("Open document and details", f"/evidence#document-{record.evidence_id.encode('utf-8').hex()}")
        with ui.element("h2").classes("text-2xl font-semibold m-0").props('id="review-documents"'):
            ui.label("Your documents")
        waiting_documents = [record for record in summary.documents
                             if record.status not in {EvidenceStatus.CONFIRMED, EvidenceStatus.REJECTED}]
        if not waiting_documents:
            ui.label("No documents are waiting for review.").classes("orbix-muted")
        for record in waiting_documents:
            with ui.card().classes("w-full orbix-card orbix-review-row"):
                ui.label(record.display_name).classes("text-lg font-semibold")
                label = {
                    EvidenceStatus.CONFIRMED: "Reviewed",
                    EvidenceStatus.REJECTED: "Rejected",
                    EvidenceStatus.UNREADABLE: "Could not read — please check the file",
                    EvidenceStatus.CONFLICTING: "Conflicting information needs attention",
                }.get(record.status, "Needs your review")
                ui.label(label).classes("orbix-muted")
                ui.label("Reviewing a document does not establish authenticity or government acceptance.").classes("orbix-muted")
                if record.status not in {EvidenceStatus.CONFIRMED, EvidenceStatus.REJECTED}:
                    with ui.row().classes("w-full flex-wrap"):
                        ui.button("Mark reviewed", on_click=lambda record=record: ask_document_review(record, True)).props("color=cyan")
                        ui.button("This is incorrect", on_click=lambda record=record: ask_document_review(record, False)).props("outline color=cyan")
                ui.link("Open document and details", f"/evidence#document-{record.evidence_id.encode('utf-8').hex()}")
        if missing_documents:
            with ui.expansion("Documents not yet linked").classes("w-full orbix-card"):
                ui.label("These checklist items have no linked file. Their applicability may still be unresolved.")
                for item in missing_documents.values():
                    ui.label(f"{item.description} · applicability: {item.applicability.value}")
                ui.link("Go to My Documents", "/evidence")
        questions_heading = ui.element("h2").classes("text-2xl font-semibold m-0")
        if not summary.clarifications:
            questions_heading.props('id="review-questions"')
        with questions_heading:
            ui.label("Questions to answer")
        if not summary.clarifications and not held:
            ui.label("No other questions are currently listed.").classes("orbix-muted")
        if summary.clarifications:
            with ui.expansion(f"Questions to answer · {len(summary.clarifications)}", icon="help_outline").classes(
                "w-full orbix-card"
            ).props('id="review-questions"'):
                for issue in summary.clarifications:
                    with ui.card().classes("w-full orbix-card orbix-review-row"):
                        ui.label(issue.title.replace("Review business fact:", "Please check:").replace("_", " ")).classes("font-semibold")
                        ui.label(issue.recommended_question or issue.description)
                        with ui.expansion("More details").classes("w-full"):
                            ui.label(issue.description)
                            ui.label(issue.why_it_matters)
                        ui.link("Answer this question", "/resolve")

    page_shell("/review", "Review & Confirm", content)

    async def reveal_linked_review() -> None:
        try:
            await ui.run_javascript("""
                return (() => {
                    const reveal = () => {
                        if (!location.hash) return;
                        const target = document.getElementById(decodeURIComponent(location.hash.slice(1)));
                        if (!target) return;
                        const sections = [];
                        for (let node = target; node; node = node.parentElement) {
                            if (node.classList.contains('q-expansion-item')) sections.unshift(node);
                        }
                        for (const section of sections) {
                            const toggle = section.querySelector('.q-item[aria-expanded="false"]');
                            if (toggle) toggle.click();
                        }
                        setTimeout(() => target.scrollIntoView({block: 'start'}), 200);
                    };
                    window.addEventListener('hashchange', reveal);
                    reveal();
                    return true;
                })()
            """, timeout=10)
        except TimeoutError:
            ui.notify("Could not open the linked review. Expand its section to find it.", type="warning")

    ui.timer(0.2, reveal_linked_review, once=True)


@orbix_page("/resolve")
def resolve() -> None:
    profile, rules, sources = catalog_state()
    if assessment_hold_page(profile, "/resolve", "Resolve · Clarification and Escalation"):
        return
    evaluations = evaluate_current(profile, rules, sources)
    issues = build_clarification_issues(profile, evaluations, sources)

    def create_case(issue: ClarificationIssue) -> None:
        draft = build_mock_draft(
            profile,
            evaluations,
            [
                evidence.evidence_id
                for evidence in evidence_service.list_records()
                if evidence.status is EvidenceStatus.CONFIRMED
            ],
            sources,
            issue=issue,
        )
        request = render_mock_clarification_request(profile, draft, issue, sources)
        case = ClarificationCase(
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            title=issue.title,
            issue=issue,
            draft_request=request,
        )
        repository.save_clarification_case(case.model_dump(mode="json"))
        ui.notify("Mock clarification case saved.", type="positive")
        ui.navigate.to("/resolve")

    def close_case(record: dict[str, Any]) -> None:
        case = dict(record)
        case["status"] = "reviewed"
        repository.save_clarification_case(case)
        ui.notify("Case marked reviewed.", type="positive")
        ui.navigate.to("/resolve")

    def content() -> None:
        ui.label(
            "Resolve issues without guessing. Drafts contain confirmed facts only and do not invent authority contact details."
        ).classes("orbix-muted")
        ui.label(f"{len(issues)} current review item(s)").classes("text-xl font-semibold")
        for issue in issues:
            render_issue(issue)
            ui.button(
                "Create mock clarification case",
                on_click=lambda issue=issue: create_case(issue),
            ).props("outline color=cyan")
        ui.label("Saved cases").classes("text-xl font-semibold")
        cases = repository.list_clarification_cases()
        if not cases:
            ui.label("No clarification cases saved.").classes("orbix-muted")
        for case in cases:
            with ui.card().classes("w-full orbix-card"):
                ui.label(f"{case['title']} · {case['status']}").classes("font-semibold")
                ui.label(case["issue"]["description"])
                if case.get("draft_request"):
                    ui.textarea("Mock request draft", value=case["draft_request"]).classes(
                        "w-full"
                    ).props("readonly autogrow")
                if case["status"] == "open":
                    ui.button(
                        "Mark reviewed",
                        on_click=lambda case=case: close_case(case),
                    ).props("outline color=cyan")

    page_shell("/resolve", "Resolve · Clarification and Escalation", content)


@orbix_page("/dossier")
def dossier_page() -> None:
    def content() -> None:
        ui.label("Assessment date").classes("font-semibold")
        assessment_date_picker = ui.date(
            value=current_assessment_date().isoformat()
        )
        assessment_view = ui.column().classes("w-full gap-4")

        def render_assessment() -> None:
            try:
                selected_date = resolve_assessment_date(assessment_date_picker.value)
            except ValueError as error:
                ui.notify(str(error), type="negative")
                return

            try:
                profile, rules, sources, evaluations, issues, dossier = current_dossier(selected_date)
            except AssessmentOnHoldError as error:
                assessment_view.clear()
                with assessment_view:
                    ui.label(str(error)).classes("w-full orbix-alert")
                return
            assessment_view.clear()
            with assessment_view:
                ui.label(
                    f"{assessment_type_label(dossier.assessment_type)} · "
                    f"{dossier.assessment_date.isoformat()}"
                ).classes("text-lg font-semibold text-cyan-200")
                if dossier.assessment_warning:
                    ui.label(dossier.assessment_warning).classes("text-amber-200")
                ui.label(
                    f"Profile {dossier.profile_id} · Version {dossier.profile_version} · "
                    f"Generated {dossier.generated_at.isoformat()}"
                ).classes("orbix-muted")
                ui.label(
                    "This is a regulatory-readiness aid, not a government approval, legal certification, or submission."
                ).classes("text-amber-200")
                with ui.card().classes("w-full orbix-card"):
                    ui.label(profile.business_name or "Business name not provided").classes(
                        "text-xl font-semibold"
                    )
                    if not profile.confirmed_value("business_name")[0]:
                        ui.label("Profile name is not a confirmed fact.").classes("text-amber-200")
                    ui.label(dossier.journey)
                    ui.label(f"Pathway: {dossier.pathway_status}")
                    ui.label(
                        f"Unconfirmed facts: "
                        f"{', '.join(dossier.missing_or_unconfirmed_facts) or 'None'}"
                    )
                    ui.label("Confirmed synthetic scenario inputs").classes("font-semibold")
                    if not dossier.confirmed_synthetic_facts:
                        ui.label("None").classes("orbix-muted")
                    for field_id, value in dossier.confirmed_synthetic_facts.items():
                        ui.label(f"{field_id}: {display_value(value)}")
                    other_confirmed = {
                        field_id: value for field_id, value in dossier.confirmed_facts.items()
                        if field_id not in dossier.confirmed_synthetic_facts
                    }
                    ui.label(
                        "Confirmed test information — not real-world verification"
                        if TEST_FIXTURE_MODE else "Other confirmed facts"
                    ).classes("font-semibold")
                    if not other_confirmed:
                        ui.label("None").classes("orbix-muted")
                    for field_id, value in other_confirmed.items():
                        ui.label(f"{field_id}: {display_value(value)}")
                if not dossier.requirements:
                    ui.label(
                        "No live regulatory findings exist because no rule is activated. "
                        "The source register does not itself determine eligibility."
                    ).classes("orbix-muted")
                for item in dossier.requirements:
                    with ui.card().classes("w-full orbix-card"):
                        ui.label(
                            f"{item.requirement_id}: {item.status.value}"
                        ).classes("font-semibold")
                        ui.label(item.description)
                        ui.label(" · ".join(item.reasons)).classes("orbix-muted")
                        ui.label(f"Sources: {', '.join(item.source_ids) or 'None'}")
                        if item.source_sections:
                            ui.label(
                                "Sections: "
                                + "; ".join(
                                    f"{source_id}: {section}"
                                    for source_id, section in item.source_sections.items()
                                )
                            ).classes("orbix-muted")
                ui.label("Document checklist").classes("text-xl font-semibold")
                if not dossier.document_checklist:
                    ui.label("No document checklist entries apply to this assessment.").classes(
                        "orbix-muted"
                    )
                for item in dossier.document_checklist:
                    with ui.card().classes("w-full orbix-card"):
                        ui.label(
                            f"{item.description} · {item.applicability.value}"
                        ).classes("font-semibold")
                        if item.source_applicability is not item.applicability:
                            ui.label(
                                "Source-list category: "
                                f"{item.source_applicability.value}; current applicability is not established."
                            ).classes("text-amber-200")
                        if item.condition:
                            ui.label(item.condition).classes("orbix-muted")
                        if item.source_sections:
                            ui.label(
                                "Sources: "
                                + "; ".join(
                                    f"{source_id}: {section}"
                                    for source_id, section in item.source_sections.items()
                                )
                            ).classes("orbix-muted")
                        if item.missing:
                            ui.label("No linked evidence is recorded.").classes("text-amber-200")
                        ui.label(f"Evidence: {item.evidence_status.value}").classes("orbix-muted")
                        for link in item.evidence_links:
                            ui.label(
                                f"{link.evidence_id} · {link.status} · {link.provenance} · profile v{link.profile_version or 'unknown'}"
                            ).classes("orbix-muted")
                ui.label("Evidence inventory").classes("text-xl font-semibold")
                if not dossier.evidence_inventory:
                    ui.label("No evidence uploaded.").classes("orbix-muted")
                for item in dossier.evidence_inventory:
                    ui.label(
                        f"{item.get('display_name')} · {item.get('status')} · "
                        f"{item.get('size_bytes')} bytes"
                    )
                ui.label("Limitations").classes("text-xl font-semibold")
                for limitation in dossier.limitations:
                    ui.label(f"• {limitation}").classes("orbix-muted")

                def save_mock_draft() -> None:
                    draft = build_mock_draft(
                        profile,
                        evaluations,
                        [
                            evidence.evidence_id
                            for evidence in evidence_service.list_records()
                            if evidence.status is EvidenceStatus.CONFIRMED
                        ],
                        sources,
                    )
                    repository.save_draft_record(
                        {
                            **draft.model_dump(mode="json"),
                            "draft_type": draft.draft_type,
                        }
                    )
                    ui.notify(
                        "Demonstration draft saved. It was not submitted.",
                        type="positive",
                    )

                with ui.row().classes("w-full flex-wrap"):
                    ui.button(
                        "Download JSON decision pack",
                        on_click=lambda: ui.download(
                            dossier_json_bytes(dossier),
                            "orbix-decision-pack.json",
                            "application/json",
                        ),
                    ).props("outline color=cyan")

                    def export_pdf() -> None:
                        with MeasuredOperation(repository, "dossier_pdf_export"):
                            content_bytes = dossier_pdf_bytes(dossier)
                        ui.download(
                            content_bytes,
                            "orbix-decision-pack.pdf",
                            "application/pdf",
                        )

                    ui.button(
                        "Download PDF decision pack",
                        on_click=export_pdf,
                    ).props("color=cyan")
                    ui.button(
                        "Save mock clarification draft",
                        on_click=save_mock_draft,
                    ).props("outline color=cyan")
                drafts = repository.list_draft_records()
                ui.label(
                    f"{len(drafts)} saved draft(s); no draft has been submitted."
                )

        ui.button(
            "Assess selected date",
            on_click=render_assessment,
        ).props("color=cyan")
        render_assessment()

    page_shell("/dossier", "Decision Dossier", content)


@orbix_page("/audit")
def audit() -> None:
    events = repository.list_events()
    source_reviews = repository.list_source_review_history()
    metrics = repository.list_metrics()

    def content() -> None:
        ui.label("Audit events omit document contents, secrets, and fact values.").classes(
            "orbix-muted"
        )
        ui.label("Profile and workflow events").classes("text-xl font-semibold")
        if not events:
            ui.label("No actions have been recorded.")
        for event in events:
            with ui.card().classes("w-full orbix-card"):
                ui.label(f"{event['event_type']} · {event['created_at']}").classes(
                    "font-semibold"
                )
                ui.label(
                    f"Profile {event['profile_id']} · Version {event['profile_version']}"
                )
                ui.label(json.dumps(event["details"], ensure_ascii=False)).classes("orbix-muted")
        ui.label("Source review history").classes("text-xl font-semibold")
        for record in source_reviews:
            ui.label(
                f"{record['source_id']} · {record['status']} · {record['created_at']}"
            )
        ui.label("Measured operations").classes("text-xl font-semibold")
        for metric in metrics:
            ui.label(
                f"{metric['operation']} · {metric['duration_ms']:.2f} ms · "
                f"{'success' if metric['success'] else 'failed'} · {metric['created_at']}"
            )

    page_shell("/audit", "Audit Trail and Evaluation", content)


@orbix_page("/settings")
def settings() -> None:
    profile, _, sources = catalog_state()
    speech = provider_status(os.environ.get("ORBIX_SPEECH_PROVIDER"))
    llm = provider_status(os.environ.get("ORBIX_LLM_PROVIDER"))

    def record_review(
        source_id: str,
        kind: SourceKind,
        status: str,
        reviewer: str,
        section: str,
        notes: str,
        inspected: bool,
        source_hash: str,
    ) -> None:
        try:
            selected_status = SourceVerificationStatus(status)
            if selected_status is SourceVerificationStatus.VERIFIED:
                if kind in {SourceKind.SYNTHETIC, SourceKind.SECONDARY}:
                    raise ValueError("Synthetic or secondary material cannot verify a regulatory source.")
                if not inspected or not section.strip() or not reviewer.strip() or not notes.strip():
                    raise ValueError(
                        "To mark verified, record the reviewer, inspected section, notes, and confirm content review."
                    )
            repository.record_source_review(
                source_id,
                {
                    "verification_status": selected_status.value,
                    "verification_date": datetime.now(timezone.utc).date().isoformat()
                    if selected_status is SourceVerificationStatus.VERIFIED
                    else None,
                    "relevant_section": section.strip() or None,
                    "verification_notes": notes.strip() or None,
                    "reviewer": reviewer.strip() or None,
                    "content_hash": source_hash.strip() or None,
                },
            )
        except ValueError as error:
            ui.notify(str(error), type="negative")
            return
        ui.notify("Source review recorded and audited.", type="positive")
        ui.navigate.to("/settings")

    def content() -> None:
        ui.label("Current configuration").classes("text-xl font-semibold")
        ui.label(f"{len(configured_rules)} activated regulatory rules")
        ui.label(
            f"{sum(source.verification_status is SourceVerificationStatus.VERIFIED for source in sources)} verified official sources · "
            f"{sum(source.verification_status is not SourceVerificationStatus.VERIFIED for source in sources)} requiring review"
        )
        ui.label(f"Private data directory: {DATA_DIR}")
        ui.label(f"Evidence limit: {MAX_UPLOAD_BYTES // (1024 * 1024)} MB per file")
        ui.label("Speech provider").classes("font-semibold")
        ui.label(f"{speech.provider}: {speech.message}")
        ui.label("LLM provider").classes("font-semibold")
        ui.label(f"{llm.provider}: {llm.message}")
        ui.label(
            "No LLM provider is configured. No regulatory eligibility decision or source verification is delegated to an LLM."
        ).classes("orbix-muted")
        ui.label(
            "Privacy: this is a local demonstration. Avoid uploading unnecessary sensitive information. "
            "Files remain under the private data directory; ORBIX does not transmit documents to a cloud provider."
        ).classes("text-amber-200")
        ui.label("Source verification review").classes("text-xl font-semibold")
        for source in sources:
            with ui.card().classes("w-full orbix-card"):
                ui.label(f"{source.title} · {source.verification_status.value}").classes(
                    "font-semibold"
                )
                if source.official_url:
                    ui.link("Open source", source.official_url).props("target=_blank")
                ui.label(source.verification_notes or "No verification notes.")
                status = ui.select(
                    options=[item.value for item in SourceVerificationStatus],
                    value=source.verification_status.value,
                    label="Review status",
                )
                reviewer = ui.input("Reviewer")
                section = ui.input(
                    "Exact section/page inspected",
                    value=source.relevant_section or "",
                ).classes("w-full")
                notes = ui.input(
                    "Review notes",
                    value=source.verification_notes or "",
                ).classes("w-full")
                source_hash = ui.input(
                    "Content SHA-256 (if verified)",
                    value=source.content_hash or "",
                ).classes("w-full")
                inspected = ui.checkbox("I retrieved and inspected the actual source content")
                ui.button(
                    "Record source review",
                    on_click=lambda source=source, status=status, reviewer=reviewer, section=section, notes=notes, inspected=inspected, source_hash=source_hash: record_review(
                        source.source_id,
                        source.source_kind,
                        status.value,
                        reviewer.value or "",
                        section.value or "",
                        notes.value or "",
                        inspected.value,
                        source_hash.value or "",
                    ),
                ).props("color=cyan")
        ui.label(
            "Optional speech and LLM providers are not installed or configured. Provider failures cannot produce success-shaped fallbacks."
        ).classes("orbix-muted")

    page_shell("/settings", "Settings and Source Governance", content)


host = os.environ.get("ORBIX_HOST", "127.0.0.1")
port = int(os.environ.get("ORBIX_PORT", "8080"))
ui.run(title="ORBIX", dark=False, reload=False, host=host, port=port, **tls_options)
