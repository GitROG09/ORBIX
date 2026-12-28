"use strict";

const PYODIDE_VERSION = "0.29.5";
const PYODIDE_URL = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;
const ENGINE_ROOT = "/home/pyodide/orbix-engine";
const OTHER_KIND = "__other__";
const SAMPLE_APPLICATION_DATE = "2027-01-15";

const STATUS_ORDER = ["applicable", "conditional", "unresolved", "inapplicable"];
const STATUS_LABELS = {
  applicable: "Applicable",
  conditional: "Candidate · human review required",
  unresolved: "Unresolved · more information needed",
  inapplicable: "Not applicable · conditions not met",
};
const COUNT_LABELS = { applicable: "Applicable", conditional: "Candidates", unresolved: "Unresolved", inapplicable: "Not applicable" };
const FIELD_LABELS = {
  application_context: "Application type",
  application_date: "Application date",
  kind_of_business: "Kind of business",
  annual_turnover: "Annual turnover",
  schedule_1_screen: "Schedule 1 screen",
  schedule_1_matches: "Schedule 1 matches",
  schedule_1_no_central_match: "No Schedule 1 central-licence item",
};
const CONTEXT_LABELS = { new_application: "New licence or registration application", existing_fbo: "Existing food business operator (FBO)" };
const STATE_LABELS = { unreviewed: "Unreviewed", applicable: "Applicable", not_applicable: "Not applicable", requires_human_review: "Needs human review" };
const OPERATOR_LABELS = { eq: "=", ne: "≠", in: "one of", not_in: "not one of", gt: ">", gte: "≥", lt: "<", lte: "≤", contains: "contains" };
const CONDITION_LABELS = { met: "Met", not_met: "Not met", missing: "Missing", unconfirmed: "Not confirmed", ambiguous: "Ambiguous", contradictory: "Conflicting", rejected: "Rejected", invalid: "Cannot compare" };
const APPLICABILITY_LABELS = { required: "Required", conditional: "Conditional", optional: "Optional", unresolved: "Unresolved" };

let bridge = null;
let metadata = null;
let lastResult = null;

const $ = (selector) => document.querySelector(selector);

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === false || value === null || value === undefined) continue;
    if (name === "className") node.className = value;
    else node.setAttribute(name, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function safeLink(url, text) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return el("a", { href: parsed.href, target: "_blank", rel: "noopener noreferrer" }, text);
    }
  } catch (error) {
    // Not a URL; show the text only.
  }
  return el("span", {}, text);
}

function formatInr(value) {
  const amount = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 }).format(value);
  if (value >= 1e7) return `₹${amount} (₹${Number((value / 1e7).toFixed(2))} crore)`;
  if (value >= 1e5) return `₹${amount} (₹${Number((value / 1e5).toFixed(2))} lakh)`;
  return `₹${amount}`;
}

function humanise(text) {
  const value = String(text).replaceAll("_", " ").replace(/\bfbo\b/gi, "FBO");
  return value.charAt(0).toUpperCase() + value.slice(1);
}

function shortTitle(requirementId) {
  return humanise(requirementId.replace(/^FSSAI-LR-/, "").replaceAll("-", " ").toLowerCase()).replace(/\bfbo\b/gi, "FBO");
}

function displayValue(fieldId, value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (fieldId === "annual_turnover" && typeof value === "number") return formatInr(value);
  if (Array.isArray(value)) return value.length ? value.join(", ") : "None";
  if (typeof value === "object") return `${Object.keys(value).length} item(s) recorded`;
  if (fieldId === "application_context") return CONTEXT_LABELS[value] || value;
  if (fieldId === "kind_of_business") return humanise(value);
  return String(value);
}

function setStatus(state, text) {
  const status = $("#engine-status");
  status.classList.toggle("ready", state === "ready");
  status.classList.toggle("failed", state === "failed");
  $("#engine-status-text").textContent = text;
  $("#retry-engine").hidden = state !== "failed";
}

async function fetchText(path) {
  const response = await fetch(path, { cache: "no-cache" });
  if (!response.ok) throw new Error(`Could not load ${path} (HTTP ${response.status}).`);
  return response.text();
}

async function loadEngine() {
  setStatus("loading", `Loading Python in your browser (Pyodide ${PYODIDE_VERSION})…`);
  if (typeof loadPyodide !== "function") {
    throw new Error("The Pyodide runtime could not be downloaded. Check your connection or content blockers.");
  }
  const pyodide = await loadPyodide({ indexURL: PYODIDE_URL });
  setStatus("loading", "Loading Pydantic and time-zone data…");
  await pyodide.loadPackage(["pydantic", "tzdata"], { messageCallback: () => {} });
  setStatus("loading", "Loading the ORBIX rule engine and catalogue…");
  const manifest = JSON.parse(await fetchText("engine/manifest.json"));
  const files = [...manifest.copied_files, manifest.bridge];
  const contents = await Promise.all(files.map((file) => fetchText(`engine/${file}`)));
  files.forEach((file, index) => {
    const path = `${ENGINE_ROOT}/${file}`;
    pyodide.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
    pyodide.FS.writeFile(path, contents[index]);
  });
  pyodide.runPython(`import sys\nsys.path.insert(0, ${JSON.stringify(ENGINE_ROOT)})`);
  bridge = pyodide.pyimport("orbix_web");
  metadata = JSON.parse(bridge.form_metadata());
  const summary = JSON.parse(bridge.catalogue_summary());
  const python = pyodide.runPython("import sys; sys.version.split()[0]");
  const statuses = Object.entries(summary.source_statuses).map(([name, count]) => `${count} ${name}`).join(", ");
  buildForm();
  setStatus("ready", `Engine ready · ${summary.rules} rules · ${summary.sources} sources (${statuses}) · Python ${python}`);
  window.orbixDemo = { assess: (answers) => JSON.parse(bridge.assess(JSON.stringify(answers))), get lastResult() { return lastResult; } };
}

function buildForm() {
  const contexts = $("#application_context");
  contexts.replaceChildren(el("option", { value: "" }, "Not provided"),
    ...metadata.application_contexts.map((value) => el("option", { value }, CONTEXT_LABELS[value] || humanise(value))));
  const kinds = $("#kind_of_business");
  kinds.replaceChildren(el("option", { value: "" }, "Not provided"),
    ...metadata.kinds_of_business.map((value) => el("option", { value }, humanise(value))),
    el("option", { value: OTHER_KIND }, "Another kind of business…"));
  $("#schedule_1_rows").replaceChildren(...metadata.schedule_1_criteria.map(({ code, name }) => {
    const id = `schedule_1_${code}`;
    return el("div", { className: "schedule-row" },
      el("span", { className: "code" }, code),
      el("label", { for: id }, name),
      el("select", { id, "data-code": code },
        ...metadata.schedule_1_states.map((state) => el("option", { value: state }, STATE_LABELS[state] || humanise(state)))));
  }));
  document.querySelectorAll("#readiness-form input, #readiness-form select, #readiness-form button, #presets button")
    .forEach((control) => { control.disabled = false; });
}

function scheduleCodes() {
  return metadata.schedule_1_criteria.map((criterion) => criterion.code);
}

function updateTurnoverDisplay() {
  const input = $("#annual_turnover");
  const display = $("#turnover_display");
  if (input.validity.badInput) display.textContent = "Enter a number of rupees.";
  else if (input.value === "") display.textContent = "Not provided";
  else if (Number(input.value) < 0) display.textContent = "Turnover cannot be negative.";
  else display.textContent = formatInr(Number(input.value));
}

function collectAnswers() {
  const turnoverInput = $("#annual_turnover");
  if (turnoverInput.validity.badInput || (turnoverInput.value !== "" && !Number.isFinite(turnoverInput.valueAsNumber))) {
    return { error: "Enter the annual turnover as a number of rupees, or leave it blank." };
  }
  const kindChoice = $("#kind_of_business").value;
  const schedule = {};
  document.querySelectorAll("#schedule_1_rows select").forEach((select) => { schedule[select.dataset.code] = select.value; });
  return {
    confirm: $("#confirm").checked,
    application_context: $("#application_context").value,
    application_date: $("#application_date").value,
    kind_of_business: kindChoice === OTHER_KIND ? $("#kind_of_business_other").value.trim() : kindChoice,
    annual_turnover: turnoverInput.value === "" ? null : turnoverInput.valueAsNumber,
    turnover_precision: $("#turnover_precision").value,
    schedule_1: schedule,
    schedule_1_reviewer: $("#schedule_1_reviewer").value,
    schedule_1_basis: $("#schedule_1_basis").value,
    assessment_date: $("#assessment_date").value,
  };
}

function applyAnswers(answers) {
  $("#confirm").checked = answers.confirm === true;
  $("#application_context").value = answers.application_context || "";
  $("#application_date").value = answers.application_date || "";
  const kind = answers.kind_of_business || "";
  const known = kind === "" || metadata.kinds_of_business.includes(kind);
  $("#kind_of_business").value = known ? kind : OTHER_KIND;
  $("#kind_of_business_other").value = known ? "" : kind;
  $("#kind_other_field").hidden = known;
  $("#annual_turnover").value = answers.annual_turnover ?? "";
  $("#turnover_precision").value = answers.turnover_precision || "exact";
  document.querySelectorAll("#schedule_1_rows select").forEach((select) => {
    select.value = (answers.schedule_1 || {})[select.dataset.code] || "unreviewed";
  });
  $("#schedule_1_reviewer").value = answers.schedule_1_reviewer || "";
  $("#schedule_1_basis").value = answers.schedule_1_basis || "";
  $("#assessment_date").value = answers.assessment_date || "";
  updateTurnoverDisplay();
}

function presetAnswers(name) {
  const screened = Object.fromEntries(scheduleCodes().map((code) => [code, "not_applicable"]));
  const base = {
    confirm: true,
    application_context: "new_application",
    application_date: SAMPLE_APPLICATION_DATE,
    kind_of_business: "general_manufacturing",
    annual_turnover: 10000000,
    turnover_precision: "exact",
    schedule_1: screened,
    schedule_1_reviewer: "Demo reviewer (fictional)",
    schedule_1_basis: "Fictional sample answer for the ORBIX demo",
    assessment_date: "",
  };
  return {
    registration: base,
    state: { ...base, annual_turnover: 200000000 },
    central: { ...base, annual_turnover: 600000000 },
    dairy: { ...base, kind_of_business: "", annual_turnover: 30000000, schedule_1: { ...screened, I: "applicable" } },
    existing: { ...base, application_context: "existing_fbo" },
    approximate: { ...base, turnover_precision: "approximate" },
  }[name];
}

function evaluate() {
  const answers = collectAnswers();
  if (answers.error) {
    renderError(answers.error);
    return;
  }
  const result = JSON.parse(bridge.assess(JSON.stringify(answers)));
  lastResult = result;
  if (!result.ok) renderError(result.error);
  else renderResult(result);
}

function renderError(message) {
  lastResult = { ok: false, error: message };
  $("#results").replaceChildren(el("div", { className: "notice error", role: "alert" }, `ORBIX could not evaluate these answers: ${message}`));
}

function renderResult(result) {
  const dossier = result.dossier;
  $("#results").replaceChildren(
    pathwayBanner(dossier),
    countsRow(dossier.requirements),
    factsCard(result.facts, result.schedule_1_unresolved),
    requirementsCard(dossier),
    checklistCard(dossier),
    whatIfCard(),
    limitationsCard(dossier),
  );
}

function pathwayBanner(dossier) {
  const text = dossier.pathway_status;
  const kind = text.startsWith("Unresolved") ? "unresolved" : text.startsWith("Candidate") ? "candidate" : "evaluated";
  const assessed = `Assessed as of ${dossier.assessment_date} (${humanise(dossier.assessment_type)})`;
  const noneMatched = dossier.requirements.length > 0 && dossier.requirements.every((item) => item.status === "inapplicable");
  return el("div", { className: "result-stack" },
    el("div", { className: `pathway ${kind}` }, text,
      el("div", { className: "small muted" }, assessed),
      dossier.assessment_warning ? el("div", { className: "small" }, dossier.assessment_warning) : null),
    noneMatched ? el("div", { className: "notice", role: "note" },
      "None of the catalogue’s candidate rules matched these answers. This does not mean that no FSSAI registration or licence is needed: the catalogue covers only a few candidate pathways, so seek human review.") : null);
}

function countsRow(requirements) {
  return el("div", { className: "counts" }, STATUS_ORDER.map((status) => el("div", { className: "count" },
    el("strong", {}, requirements.filter((item) => item.status === status).length),
    el("span", { className: `pill ${status}` }, COUNT_LABELS[status]))));
}

function factsCard(facts, scheduleUnresolved) {
  const rows = Object.entries(facts).map(([fieldId, fact]) => {
    const value = fieldId === "schedule_1_screen"
      ? `${10 - scheduleUnresolved.length} of 10 items resolved`
      : displayValue(fieldId, fact.value);
    const note = fact.qualifier === "approximate" ? " (approximate)" : "";
    return el("tr", {},
      el("td", {}, FIELD_LABELS[fieldId] || humanise(fieldId)),
      el("td", {}, value + note),
      el("td", {}, humanise(fact.status)),
      el("td", {}, el("span", { className: `pill ${fact.relied_upon ? "verified" : "unverified"}` }, fact.relied_upon ? "Relied upon" : "Not relied upon")));
  });
  return el("div", { className: "card" },
    el("h3", {}, "Facts the engine received"),
    el("p", { className: "small muted" }, "Only confirmed, exact facts are relied upon. The fictional demo profile’s example facts are never treated as confirmed."),
    el("div", { className: "table-wrap compact" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Fact"), el("th", {}, "Value"), el("th", {}, "Status"), el("th", {}, "Used?"))),
      el("tbody", {}, rows))));
}

function requirementsCard(dossier) {
  const sources = Object.fromEntries(dossier.sources.map((source) => [source.source_id, source]));
  const ordered = [...dossier.requirements].sort((a, b) => STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(b.status));
  return el("div", { className: "card" },
    el("h3", {}, "Findings"),
    el("p", { className: "small muted" }, "Open a finding to see the checks performed and the official sources behind the rule."),
    el("div", { className: "result-stack" }, ordered.map((item) => requirementDetails(item, sources))));
}

function requirementDetails(item, sources) {
  const conditions = item.condition_evaluations.length ? el("div", {},
    el("h4", {}, "Checks"),
    el("div", { className: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Fact"), el("th", {}, "Rule needs"), el("th", {}, "Confirmed value"), el("th", {}, "Result"), el("th", {}, "Why"))),
      el("tbody", {}, item.condition_evaluations.map((check) => el("tr", {},
        el("td", {}, FIELD_LABELS[check.field_id] || humanise(check.field_id)),
        el("td", {}, `${OPERATOR_LABELS[check.operator] || check.operator} ${displayValue(check.field_id, check.expected_value)}`),
        el("td", {}, displayValue(check.field_id, check.actual_value)),
        el("td", {}, CONDITION_LABELS[check.status] || humanise(check.status)),
        el("td", {}, check.explanation))))))) : null;
  const reasons = item.reasons.length ? el("div", {}, el("h4", {}, "Reasons"), el("ul", {}, item.reasons.map((reason) => el("li", {}, reason)))) : null;
  const sourceItems = item.source_ids.map((sourceId) => {
    const source = sources[sourceId];
    if (!source) return el("li", {}, `${sourceId} (not registered)`);
    const verified = source.verification_status === "verified";
    const section = item.source_sections[sourceId] || source.relevant_section;
    return el("li", {},
      source.official_url ? safeLink(source.official_url, source.title) : el("span", {}, source.title), " ",
      el("span", { className: `pill ${verified ? "verified" : "unverified"}` }, humanise(source.verification_status)),
      el("div", { className: "small muted" }, [source.issuing_authority, section ? `Section: ${section}` : null, source.retrieval_date ? `Retrieved ${source.retrieval_date}` : null].filter(Boolean).join(" · ")));
  });
  return el("details", { className: "requirement", open: item.status === "applicable" || item.status === "conditional" },
    el("summary", {}, el("span", {}, el("span", { className: `pill ${item.status}` }, STATUS_LABELS[item.status] || item.status)),
      el("span", { className: "title" }, shortTitle(item.requirement_id)),
      el("span", { className: "small muted" }, item.description)),
    el("div", { className: "requirement-body" },
      item.human_review_required ? el("div", { className: "notice small" }, "Human review is required before relying on this finding.") : null,
      reasons, conditions,
      el("div", {}, el("h4", {}, "Official sources"), el("ul", { className: "source-list" }, sourceItems)),
      item.evidence_requirements.length ? el("p", { className: "small muted" }, `${item.evidence_requirements.length} source-listed documents appear in the document checklist.`) : null));
}

function checklistCard(dossier) {
  if (!dossier.document_checklist.length) return null;
  const groups = ["required", "conditional", "optional", "unresolved"].map((applicability) => {
    const items = dossier.document_checklist.filter((item) => item.applicability === applicability);
    if (!items.length) return null;
    return el("div", {},
      el("h4", {}, `${APPLICABILITY_LABELS[applicability]} (${items.length})`),
      el("ul", {}, items.map((item) => el("li", {}, item.description, item.condition ? el("span", { className: "small muted" }, ` · ${item.condition}`) : null))));
  });
  return el("div", { className: "card" },
    el("h3", {}, "Document checklist"),
    el("p", { className: "small muted" }, "Listed from the cited sources. An unresolved or candidate pathway does not make a document mandatory. Uploading and reviewing documents is available in the full app."),
    groups);
}

function whatIfCard() {
  const input = el("input", { id: "what_if_turnover", type: "number", min: "0", step: "1", inputmode: "numeric", placeholder: "e.g. 200000000" });
  const output = el("div", { "aria-live": "polite" });
  const button = el("button", { className: "secondary", type: "button" }, "Compare");
  button.addEventListener("click", () => {
    if (input.value === "" || !Number.isFinite(input.valueAsNumber)) {
      output.replaceChildren(el("div", { className: "notice error" }, "Enter a turnover in rupees to compare."));
      return;
    }
    const answers = collectAnswers();
    if (answers.error) {
      output.replaceChildren(el("div", { className: "notice error" }, answers.error));
      return;
    }
    const result = JSON.parse(bridge.compare_turnover(JSON.stringify(answers), input.valueAsNumber));
    if (!result.ok) {
      output.replaceChildren(el("div", { className: "notice error" }, result.error));
      return;
    }
    const changes = result.requirement_changes.map((change) => el("li", {}, shortTitle(change.requirement_id), ": ",
      el("span", { className: `pill ${change.before}` }, COUNT_LABELS[change.before]), " → ",
      el("span", { className: `pill ${change.after}` }, COUNT_LABELS[change.after])));
    output.replaceChildren(
      changes.length ? el("ul", {}, changes) : el("p", {}, "No requirement would change status."),
      el("p", { className: "small muted" }, `${result.unchanged_count} findings unchanged. Original answers preserved: ${result.original_profile_preserved ? "yes (checked by the engine)" : "NO"}.`));
  });
  return el("div", { className: "card what-if" },
    el("h3", {}, "What if the turnover were different?"),
    el("p", { className: "small muted" }, "Compares your current answers with a hypothetical exact, confirmed turnover using ORBIX’s scenario engine. Your answers are not changed."),
    el("div", { className: "row" }, el("div", { className: "field" }, el("label", { for: "what_if_turnover" }, "Hypothetical turnover (₹)"), input), button),
    output);
}

function limitationsCard(dossier) {
  const download = el("button", { className: "secondary", type: "button" }, "Download readiness dossier (JSON)");
  download.addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(dossier, null, 2)], { type: "application/json" });
    const link = el("a", { href: URL.createObjectURL(blob), download: "orbix-readiness-dossier.json" });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });
  return el("div", { className: "card" },
    el("h3", {}, "Limitations"),
    el("ul", {}, dossier.limitations.map((item) => el("li", {}, item)),
      el("li", {}, "The catalogue is a small set of candidate rules, not a complete FSSAI catalogue. “Not applicable” means only that a candidate rule’s conditions are not met.")),
    download);
}

function bindForm() {
  $("#readiness-form").addEventListener("submit", (event) => {
    event.preventDefault();
    evaluate();
  });
  $("#annual_turnover").addEventListener("input", updateTurnoverDisplay);
  $("#kind_of_business").addEventListener("change", (event) => {
    $("#kind_other_field").hidden = event.target.value !== OTHER_KIND;
  });
  $("#mark_not_applicable").addEventListener("click", () => {
    document.querySelectorAll("#schedule_1_rows select").forEach((select) => {
      if (select.value === "unreviewed") select.value = "not_applicable";
    });
  });
  $("#clear").addEventListener("click", () => {
    applyAnswers({});
    document.querySelectorAll("#presets button").forEach((button) => button.setAttribute("aria-pressed", "false"));
    evaluate();
  });
  document.querySelectorAll("#presets button").forEach((button) => {
    button.setAttribute("aria-pressed", "false");
    button.addEventListener("click", () => {
      document.querySelectorAll("#presets button").forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
      applyAnswers(presetAnswers(button.dataset.preset));
      evaluate();
    });
  });
  $("#retry-engine").addEventListener("click", () => window.location.reload());
}

async function start() {
  bindForm();
  try {
    await loadEngine();
    evaluate();
  } catch (error) {
    setStatus("failed", `The ORBIX engine could not start: ${error.message || error}`);
    $("#results").replaceChildren(el("div", { className: "notice error", role: "alert" },
      "The in-browser engine needs JavaScript, WebAssembly and access to cdn.jsdelivr.net. You can still run the full app locally (see below)."));
  }
}

document.addEventListener("DOMContentLoaded", start);
