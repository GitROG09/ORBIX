"use strict";

const PYODIDE_VERSION = "0.29.5";
const PYODIDE_URL = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;
const PYODIDE_INTEGRITY = "sha384-VR47TfKeAmT7vMej7bwOVg0tHTQLLGMSIpsXtFMCZG5OpKZSIXoSLtGY//qHcxc6";
const ENGINE_ROOT = "/home/pyodide/orbix-engine";
const OTHER_KIND = "__other__";
const SAMPLE_APPLICATION_DATE = "2027-01-15";
const STEP_COUNT = 4;
const FETCH_ATTEMPTS = 3;

const STATUS_ORDER = ["applicable", "conditional", "unresolved", "outside", "inapplicable"];
const STATUS_LABELS = {
  applicable: "Applicable",
  conditional: "Candidate · human review required",
  unresolved: "Unresolved · more information needed",
  outside: "Outside current catalogue · not assessed",
  inapplicable: "Candidate rule’s conditions not met",
};
const COUNT_LABELS = {
  applicable: "Applicable",
  conditional: "Candidates",
  unresolved: "Unresolved",
  outside: "Outside catalogue",
  inapplicable: "Conditions not met",
};
const STATUS_NOTE = "These statuses describe only the candidate rules currently configured in ORBIX. They do not establish that no other regulatory requirement applies.";
const FIELD_LABELS = {
  application_context: "Application type",
  application_date: "Application date",
  kind_of_business: "Kind of business",
  annual_turnover: "Annual turnover",
  schedule_1_screen: "Schedule 1 screen",
  schedule_1_matches: "Schedule 1 matches",
  schedule_1_no_central_match: "No Schedule 1 central-licence item",
};
const KIND_LABELS = { general_manufacturing: "General manufacturing", grains_cereals_pulses_milling: "Grains, cereals and pulses milling" };
const CONTEXT_LABELS = { new_application: "New licence or registration application", existing_fbo: "Existing food business operator (FBO)" };
const STATE_LABELS = { unreviewed: "Not reviewed yet", applicable: "Applies", not_applicable: "Does not apply", requires_human_review: "Needs human review" };
const OPERATOR_LABELS = { eq: "=", ne: "≠", in: "one of", not_in: "not one of", gt: ">", gte: "≥", lt: "<", lte: "≤", contains: "contains" };
const CONDITION_LABELS = { met: "Met", not_met: "Not met", missing: "Missing", unconfirmed: "Not confirmed", ambiguous: "Ambiguous", contradictory: "Conflicting", rejected: "Rejected", invalid: "Cannot compare" };
const APPLICABILITY_LABELS = { required: "Required", conditional: "Conditional", optional: "Optional", unresolved: "Unresolved" };
const NOT_PROVIDED = "Not provided · stays unresolved";

let bridge = null;
let metadata = null;
let lastResult = null;
let enginePromise = null;
let engineInfo = null;
let currentStep = 1;
let dataSource = { kind: "user", label: null, edited: false };
let evaluationSeq = 0;
let evaluationsWaiting = 0;

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));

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
  return humanise(requirementId.replace(/^FSSAI-LR-/, "").replaceAll("-", " ").toLowerCase());
}

function kindLabel(value) {
  return KIND_LABELS[value] || humanise(value);
}

// Suggests, never substitutes: free text is only assessed under a catalogue kind if the user picks it.
function similarCoveredKind(text) {
  const key = (value) => String(value).toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const wanted = key(text);
  if (!wanted || !metadata) return null;
  return metadata.kinds_of_business.find((kind) => key(kind) === wanted || key(kindLabel(kind)) === wanted) || null;
}

function updateOtherKindHint() {
  const match = similarCoveredKind($("#kind_of_business_other").value);
  $("#kind_other_hint").textContent = match
    ? `This looks like “${kindLabel(match)}”, which is in the catalogue. Choose it from the list above to have it assessed; typed text is treated as a different category.`
    : "This category is outside the current catalogue, so ORBIX will not assess rules that depend on it.";
}

function displayValue(fieldId, value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (fieldId === "annual_turnover" && typeof value === "number") return formatInr(value);
  if (Array.isArray(value)) return value.length ? value.join(", ") : "None";
  if (typeof value === "object") return `${Object.keys(value).length} item(s) recorded`;
  if (fieldId === "application_context") return CONTEXT_LABELS[value] || value;
  if (fieldId === "kind_of_business") return kindLabel(value);
  return String(value);
}

/* ---------- Engine loading (on demand) ---------- */

function setStatus(state, text) {
  const status = $("#engine-status");
  status.classList.toggle("ready", state === "ready");
  status.classList.toggle("failed", state === "failed");
  $("#engine-status-text").textContent = text;
  $("#retry-engine").hidden = state !== "failed";
}

async function fetchText(path) {
  // Retry network errors and HTTP 5xx, which GitHub Pages can return briefly; other errors are permanent.
  for (let attempt = 1; ; attempt += 1) {
    let transient = true;
    let failure;
    try {
      const response = await fetch(path, { cache: "no-cache" });
      if (response.ok) return await response.text();
      transient = response.status >= 500;
      failure = `HTTP ${response.status}`;
    } catch (error) {
      failure = error.message || String(error);
    }
    if (!transient || attempt >= FETCH_ATTEMPTS) throw new Error(`Could not load ${path} (${failure}).`);
    await new Promise((resolve) => setTimeout(resolve, 500 * attempt));
  }
}

function loadScript(src, integrity) {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = src;
    script.integrity = integrity;
    script.crossOrigin = "anonymous";
    script.onload = () => resolve();
    script.onerror = () => {
      script.remove();
      reject(new Error("The Pyodide runtime could not be downloaded. Check your connection or content blockers."));
    };
    document.head.append(script);
  });
}

function setLoadingStep(step, text, started) {
  const progress = $("#engine-progress");
  progress.hidden = false;
  progress.value = step - 1;
  setStatus("loading", `Step ${step} of 3 · ${text} (${Math.round((performance.now() - started) / 1000)} s)`);
}

async function loadEngine() {
  const started = performance.now();
  let step = [1, `Downloading the Python runtime (Pyodide ${PYODIDE_VERSION})…`];
  setLoadingStep(...step, started);
  const timer = setInterval(() => setLoadingStep(...step, started), 1000);
  try {
    if (typeof loadPyodide !== "function") await loadScript(`${PYODIDE_URL}pyodide.js`, PYODIDE_INTEGRITY);
    const pyodide = await loadPyodide({ indexURL: PYODIDE_URL });
    step = [2, "Loading Pydantic and time-zone data…"];
    setLoadingStep(...step, started);
    await pyodide.loadPackage(["pydantic", "tzdata"], { messageCallback: () => {} });
    step = [3, "Loading the ORBIX rule engine and catalogue…"];
    setLoadingStep(...step, started);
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
    const summary = JSON.parse(bridge.catalogue_summary());
    const python = pyodide.runPython("import sys; sys.version.split()[0]");
    engineInfo = { pyodide: PYODIDE_VERSION, python };
    const statuses = Object.entries(summary.source_statuses).map(([name, count]) => `${count} ${name}`).join(", ");
    const seconds = ((performance.now() - started) / 1000).toFixed(1);
    $("#engine-progress").hidden = true;
    $("#load-engine").hidden = true;
    setStatus("ready", `Engine ready in ${seconds} s · ${summary.rules} rules · ${summary.sources} sources (${statuses}) · Python ${python}`);
    window.orbixDemo = { assess: (answers) => JSON.parse(bridge.assess(JSON.stringify(answers))), get lastResult() { return lastResult; } };
  } finally {
    clearInterval(timer);
  }
}

function ensureEngine() {
  if (!enginePromise) {
    $("#load-engine").hidden = true;
    enginePromise = loadEngine().catch((error) => {
      enginePromise = null;
      $("#engine-progress").hidden = true;
      setStatus("failed", `The ORBIX engine could not start: ${error.message || error}`);
      $("#results").replaceChildren(el("div", { className: "notice error", role: "alert" },
        "The in-browser engine needs JavaScript, WebAssembly and access to cdn.jsdelivr.net. You can still run the full app locally."));
      throw error;
    });
  }
  return enginePromise;
}

function startEngine() {
  if (!metadata) return;
  ensureEngine().then(() => {
    if (!lastResult && !evaluationsWaiting) evaluate();
  }, () => {});
}

function observeDemo() {
  if (!("IntersectionObserver" in window)) return;
  // Start only once the demo is on screen, so visitors who never reach it download nothing.
  const observer = new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) {
      observer.disconnect();
      startEngine();
    }
  });
  observer.observe($("#demo"));
}

/* ---------- Form ---------- */

function buildForm() {
  $("#application_context").replaceChildren(el("option", { value: "" }, "Not provided"),
    ...metadata.application_contexts.map((value) => el("option", { value }, CONTEXT_LABELS[value] || humanise(value))));
  $("#kind_of_business").replaceChildren(el("option", { value: "" }, "Not provided"),
    ...metadata.kinds_of_business.map((value) => el("option", { value }, kindLabel(value))),
    el("option", { value: OTHER_KIND }, "Another kind of business (not in the current catalogue)"));
  $("#schedule_1_rows").replaceChildren(...metadata.schedule_1_criteria.map(({ code, name }) => {
    const id = `schedule_1_${code}`;
    return el("div", { className: "schedule-row" },
      el("span", { className: "code", "aria-hidden": "true" }, code),
      el("label", { for: id }, el("span", { className: "visually-hidden" }, `Item ${code}: `), name),
      el("select", { id, "data-code": code },
        ...metadata.schedule_1_states.map((state) => el("option", { value: state }, STATE_LABELS[state] || humanise(state)))));
  }));
  const reference = metadata.schedule_1_reference;
  if (reference) {
    $("#schedule-1-reference").replaceChildren("Check each item, including its exact wording and capacity thresholds, in the official regulation: ",
      safeLink(reference.url, reference.title), ` (${reference.section}).`);
  }
  $$("#readiness-form input, #readiness-form select, #readiness-form button, #presets button, #load-engine")
    .forEach((control) => { control.disabled = false; });
  showStep(1, false);
  updateScheduleProgress();
}

function scheduleCodes() {
  return metadata.schedule_1_criteria.map((criterion) => criterion.code);
}

function showStep(step, focus = true) {
  currentStep = Math.min(Math.max(step, 1), STEP_COUNT);
  $$(".step-panel").forEach((panel) => { panel.hidden = Number(panel.dataset.panel) !== currentStep; });
  $$(".steps button").forEach((button) => {
    const value = Number(button.dataset.step);
    if (value === currentStep) button.setAttribute("aria-current", "step");
    else button.removeAttribute("aria-current");
    button.classList.toggle("done", value < currentStep);
  });
  $("#step-progress").value = currentStep;
  $("#step-progress").textContent = `Step ${currentStep} of ${STEP_COUNT}`;
  $("#step-count").textContent = `Step ${currentStep} of ${STEP_COUNT}`;
  $("#step-back").disabled = currentStep === 1;
  $("#step-next").hidden = currentStep === STEP_COUNT;
  if (currentStep === STEP_COUNT) renderAnswerSummary();
  if (focus) $(`#step-${currentStep}-title`).focus();
}

function turnoverInput() {
  const input = $("#annual_turnover");
  if (input.validity.badInput || (input.value !== "" && !Number.isFinite(input.valueAsNumber))) {
    return { error: "Enter the annual turnover as a number of rupees, or leave it blank." };
  }
  if (input.value !== "" && input.valueAsNumber < 0) return { error: "Annual turnover cannot be negative." };
  return { value: input.value === "" ? null : input.valueAsNumber };
}

function updateTurnoverDisplay() {
  const turnover = turnoverInput();
  const display = $("#turnover_display");
  display.classList.toggle("field-error", Boolean(turnover.error));
  display.textContent = turnover.error || (turnover.value === null ? "Not provided" : formatInr(turnover.value));
}

function updateScheduleProgress() {
  const states = $$("#schedule_1_rows select").map((select) => select.value);
  const assessed = states.filter((state) => state !== "unreviewed").length;
  const signed = $("#schedule_1_reviewer").value.trim() && $("#schedule_1_basis").value.trim();
  const note = assessed && !signed ? " · add the reviewer and reason, or these items stay unresolved" : "";
  $("#schedule-progress").textContent = `${assessed} of ${states.length} items assessed${note}`;
}

function collectAnswers() {
  const turnover = turnoverInput();
  if (turnover.error) return { error: turnover.error };
  const kindChoice = $("#kind_of_business").value;
  const schedule = {};
  $$("#schedule_1_rows select").forEach((select) => { schedule[select.dataset.code] = select.value; });
  return {
    confirm: $("#confirm").checked,
    application_context: $("#application_context").value,
    application_date: $("#application_date").value,
    kind_of_business: kindChoice === OTHER_KIND ? $("#kind_of_business_other").value.trim() : kindChoice,
    annual_turnover: turnover.value,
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
  updateOtherKindHint();
  $("#annual_turnover").value = answers.annual_turnover ?? "";
  $("#turnover_precision").value = answers.turnover_precision || "exact";
  $$("#schedule_1_rows select").forEach((select) => {
    select.value = (answers.schedule_1 || {})[select.dataset.code] || "unreviewed";
  });
  $("#schedule_1_reviewer").value = answers.schedule_1_reviewer || "";
  $("#schedule_1_basis").value = answers.schedule_1_basis || "";
  $("#assessment_date").value = answers.assessment_date || "";
  updateTurnoverDisplay();
  updateScheduleProgress();
  if (currentStep === STEP_COUNT) renderAnswerSummary();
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

function dataLabelText(source = dataSource) {
  if (source.kind !== "sample") return null;
  return `Fictional demo data · ${source.label}${source.edited ? " (edited)" : ""}`;
}

function setDataSource(kind, label = null) {
  dataSource = { kind, label, edited: false };
  updateDataLabels();
}

function updateDataLabels() {
  // Only the form's label follows edits; a result keeps the label of the answers it was evaluated from.
  const text = dataLabelText();
  const badge = $("#form-data-label");
  badge.hidden = !text;
  badge.textContent = text || "";
  $$("#presets button").forEach((button) => {
    button.setAttribute("aria-pressed", String(dataSource.kind === "sample" && button.textContent === dataSource.label));
  });
}

function renderAnswerSummary() {
  const turnover = turnoverInput();
  const row = (label, value, step) => [
    el("dt", {}, label),
    el("dd", {}, el("span", {}, value), " ", el("button", { type: "button", className: "link-button", "data-goto": step }, "Edit")),
  ];
  const kind = $("#kind_of_business").value === OTHER_KIND ? $("#kind_of_business_other").value.trim() : $("#kind_of_business").value;
  const kindText = kind ? `${kindLabel(kind)}${metadata.kinds_of_business.includes(kind) ? "" : " (not in the current catalogue)"}` : NOT_PROVIDED;
  const context = $("#application_context").value;
  const turnoverText = turnover.error ? turnover.error
    : turnover.value === null ? NOT_PROVIDED
      : `${formatInr(turnover.value)}${$("#turnover_precision").value === "approximate" ? " · approximate, so ORBIX will not rely on it" : ""}`;
  const states = $$("#schedule_1_rows select").map((select) => select.value);
  const assessed = states.filter((state) => state !== "unreviewed").length;
  const signed = $("#schedule_1_reviewer").value.trim() && $("#schedule_1_basis").value.trim();
  const scheduleText = !assessed ? NOT_PROVIDED
    : `${assessed} of ${states.length} items assessed${signed ? ` · reviewer: ${$("#schedule_1_reviewer").value.trim()}` : " · reviewer or reason missing, so it stays unresolved"}`;
  $("#answer-summary").replaceChildren(
    ...row("Kind of business", kindText, 1),
    ...row("Application type", context ? CONTEXT_LABELS[context] || humanise(context) : NOT_PROVIDED, 1),
    ...row("Application date", $("#application_date").value || NOT_PROVIDED, 1),
    ...row("Annual turnover", turnoverText, 2),
    ...row("Schedule 1", scheduleText, 3),
  );
}

/* ---------- Evaluation ---------- */

async function evaluate({ announce = true, reveal = false } = {}) {
  const seq = ++evaluationSeq;
  const early = collectAnswers();
  if (early.error) {
    renderError(early.error);
    return;
  }
  if (!bridge) {
    $("#results").replaceChildren(el("div", { className: "card muted" }, "Your answers will be evaluated as soon as the engine has loaded…"));
    evaluationsWaiting += 1;
    try {
      await ensureEngine();
    } catch (error) {
      return;
    } finally {
      evaluationsWaiting -= 1;
    }
    // Another sample, "Clear all answers" or a new submission made while the engine loaded supersedes this one.
    if (seq !== evaluationSeq) return;
  }
  // Read the answers and their data-source label together, after any wait, so the result matches both.
  const answers = collectAnswers();
  if (answers.error) {
    renderError(answers.error);
    return;
  }
  const source = { ...dataSource };
  const result = JSON.parse(bridge.assess(JSON.stringify(answers)));
  lastResult = result;
  if (!result.ok) {
    renderError(result.error);
    return;
  }
  renderResult(result, source);
  if (announce) $("#results-announcer").textContent = `Assessment updated: ${headline(result)}.`;
  if (reveal && window.matchMedia("(max-width: 900px)").matches) $("#results").scrollIntoView({ block: "start" });
}

function renderError(message) {
  lastResult = { ok: false, error: message };
  $("#results").replaceChildren(el("div", { className: "notice error", role: "alert" }, `ORBIX could not evaluate these answers: ${message}`));
}

function displayStatus(item, coverage) {
  return coverage.outside_catalogue_requirements.includes(item.requirement_id) ? "outside" : item.status;
}

function headline(result) {
  return result.coverage.outside_catalogue_requirements.length
    ? "Outside the current catalogue — not assessed"
    : result.dossier.pathway_status;
}

function renderResult(result, source) {
  $("#results").replaceChildren(
    summaryCard(result, source),
    pathwaysCard(result),
    missingCard(result),
    actionsCard(result),
    detailsCard(result),
    checklistCard(result.dossier),
    whatIfCard(),
    limitationsCard(result, source),
  );
}

function summaryCard(result, source) {
  const { dossier, coverage } = result;
  const outside = coverage.outside_catalogue_requirements.length > 0;
  const text = headline(result);
  const tone = outside || text.startsWith("Unresolved") ? "unresolved" : text.startsWith("Candidate") ? "candidate" : "evaluated";
  const statuses = dossier.requirements.map((item) => displayStatus(item, coverage));
  const counts = STATUS_ORDER
    .filter((status) => !["applicable", "outside"].includes(status) || statuses.includes(status))
    .map((status) => el("div", { className: "count" },
      el("strong", {}, statuses.filter((value) => value === status).length),
      el("span", { className: `pill ${status}` }, COUNT_LABELS[status])));
  const label = dataLabelText(source);
  const kindNote = coverage.kind_covered === false
    ? `ORBIX’s catalogue has no candidate rules for the kind of business “${coverage.kind_of_business}”. ${outside
      ? "Rules that depend on the kind of business were not assessed for it, so their result is not a regulatory conclusion."
      : "Once confirmed, rules that depend on the kind of business will be marked as outside the catalogue."} Seek human guidance for this category.${similarCoveredKind(coverage.kind_of_business)
      ? ` If you meant “${kindLabel(similarCoveredKind(coverage.kind_of_business))}”, choose it from the list so it can be assessed.` : ""}`
    : null;
  const noneMatched = !outside && statuses.length > 0 && statuses.every((status) => status === "inapplicable");
  const covered = metadata.kinds_of_business.map(kindLabel).join("; ");
  return el("div", { className: "card summary-card" },
    el("div", { className: "summary-head" }, el("h3", {}, "Overall assessment"), label ? el("span", { className: "demo-badge" }, label) : null),
    el("p", { className: `pathway ${tone}` }, text),
    el("p", { className: "small muted" }, `Assessed as of ${dossier.assessment_date} (${humanise(dossier.assessment_type)})`,
      outside ? ` · Engine pathway status: ${dossier.pathway_status}` : null),
    dossier.assessment_warning ? el("p", { className: "notice small" }, dossier.assessment_warning) : null,
    el("div", { className: "counts" }, counts),
    el("p", { className: "small status-note" }, STATUS_NOTE),
    kindNote ? el("p", { className: "notice", role: "note" }, kindNote) : null,
    noneMatched ? el("p", { className: "notice", role: "note" },
      "None of the catalogue’s candidate rules matched these answers. This does not mean that no FSSAI registration or licence is needed; seek human review.") : null,
    el("details", { className: "coverage" },
      el("summary", { className: "small" }, `Catalogue coverage: ${metadata.catalogue.rules} candidate rules · kinds of business covered: ${covered}`),
      el("ul", { className: "small" }, metadata.catalogue.requirement_ids.map((id) => el("li", {}, shortTitle(id))))));
}

function listsDocuments(item) {
  return item.evidence_requirements.length + item.required_evidence.length > 0;
}

function pathwaysCard(result) {
  const { dossier, coverage } = result;
  const candidates = dossier.requirements.filter((item) => ["applicable", "conditional"].includes(displayStatus(item, coverage)));
  const pathways = candidates.filter((item) => !listsDocuments(item));
  const checklists = candidates.filter(listsDocuments);
  const entries = (items) => el("ul", { className: "item-list" }, items.map((item) => el("li", {},
    el("div", {}, el("strong", {}, shortTitle(item.requirement_id)), " ",
      el("span", { className: `pill ${item.status}` }, STATUS_LABELS[item.status])),
    el("p", { className: "small muted" }, item.description))));
  return el("div", { className: "card" },
    el("h3", {}, "Potentially applicable pathways"),
    pathways.length ? entries(pathways) : el("p", { className: "muted" }, "No candidate pathway is indicated by the current answers."),
    checklists.length ? [el("h4", {}, "Candidate document checklists"), entries(checklists)] : null);
}

function missingCard(result) {
  const { dossier, coverage, facts } = result;
  const items = [];
  for (const [fieldId, fact] of Object.entries(facts)) {
    if (fieldId === "schedule_1_screen") {
      if (result.schedule_1_unresolved.length) {
        items.push([FIELD_LABELS[fieldId], `${10 - result.schedule_1_unresolved.length} of 10 items resolved; each item needs an assessment, a reviewer and a reason`]);
      }
    } else if (!fact.relied_upon) {
      const reason = fact.status === "missing" ? "not provided"
        : fact.source_type === "synthetic_demo" ? "not provided (the fictional example profile’s value is never relied upon)"
          : fact.qualifier === "approximate" ? "approximate, so ORBIX does not rely on it"
            : "provided but not confirmed";
      items.push([FIELD_LABELS[fieldId], reason]);
    }
  }
  if (coverage.kind_covered === false) items.push([FIELD_LABELS.kind_of_business, `“${coverage.kind_of_business}” is outside the current catalogue`]);
  const unresolved = dossier.requirements.filter((item) => displayStatus(item, coverage) === "unresolved");
  return el("div", { className: "card" },
    el("h3", {}, "Missing information and unresolved conditions"),
    items.length || unresolved.length
      ? [
        items.length ? el("ul", { className: "item-list" }, items.map(([label, reason]) => el("li", {}, el("strong", {}, label), ` · ${reason}`))) : null,
        unresolved.length ? el("p", { className: "small" }, el("strong", {}, `Unresolved findings (${unresolved.length}): `),
          unresolved.map((item) => shortTitle(item.requirement_id)).join("; ")) : null,
      ]
      : el("p", { className: "muted" }, "Nothing is missing for the configured candidate rules."));
}

function actionsCard(result) {
  const { dossier, coverage } = result;
  const actions = result.next_actions.map((action) => el("li", {}, action.question,
    el("span", { className: "small muted block" }, `Why: ${action.reason}`)));
  if (coverage.kind_covered === false) {
    actions.push(el("li", {}, `Seek human guidance for “${coverage.kind_of_business}”: ORBIX’s catalogue does not cover this kind of business yet.`));
  }
  const candidates = dossier.requirements.filter((item) => ["applicable", "conditional"].includes(displayStatus(item, coverage)));
  if (candidates.some((item) => !listsDocuments(item))) {
    actions.push(el("li", {}, "Ask a qualified person to review each candidate pathway against its official sources before relying on it."));
  }
  const checklists = candidates.filter(listsDocuments);
  if (checklists.length) {
    actions.push(el("li", {}, "Before preparing any documents, confirm with a qualified person which entries in the document checklist below apply to your business and licensing route. ORBIX does not authenticate documents.",
      el("span", { className: "small muted block" }, `Why: ${checklists.map((item) => item.description).join(" ")}`)));
  }
  return el("div", { className: "card" },
    el("h3", {}, "Recommended next actions"),
    actions.length ? el("ol", { className: "action-list" }, actions) : el("p", { className: "muted" }, "No further action is suggested by the configured candidate rules."));
}

function detailsCard(result) {
  const { dossier, coverage } = result;
  const sources = Object.fromEntries(dossier.sources.map((source) => [source.source_id, source]));
  const ordered = [...dossier.requirements].sort((a, b) =>
    STATUS_ORDER.indexOf(displayStatus(a, coverage)) - STATUS_ORDER.indexOf(displayStatus(b, coverage)));
  return el("details", { className: "card collapsible" },
    el("summary", {}, el("h3", { className: "inline-heading" }, `Detailed findings · ${ordered.length} rules, conditions and sources`)),
    el("p", { className: "small muted" }, "Open a finding to see what the rule says, each condition the engine checked and the official sources behind it."),
    el("div", { className: "result-stack" },
      factsDetails(result.facts, result.schedule_1_unresolved),
      ordered.map((item) => requirementDetails(item, sources, displayStatus(item, coverage)))));
}

function factsDetails(facts, scheduleUnresolved) {
  const rows = Object.entries(facts).map(([fieldId, fact]) => {
    const value = fieldId === "schedule_1_screen" ? `${10 - scheduleUnresolved.length} of 10 items resolved` : displayValue(fieldId, fact.value);
    return el("tr", {},
      el("td", { "data-label": "Fact" }, FIELD_LABELS[fieldId] || humanise(fieldId)),
      el("td", { "data-label": "Value" }, value + (fact.qualifier === "approximate" ? " (approximate)" : "")),
      el("td", { "data-label": "Status" }, humanise(fact.status)),
      el("td", { "data-label": "Used?" }, el("span", { className: `pill ${fact.relied_upon ? "verified" : "unverified"}` }, fact.relied_upon ? "Relied upon" : "Not relied upon")));
  });
  return el("details", { className: "requirement" },
    el("summary", {}, el("span", { className: "title" }, "Facts the engine received")),
    el("div", { className: "requirement-body" },
      el("p", { className: "small muted" }, "Only confirmed, exact facts are relied upon. The fictional profile’s example facts are never treated as confirmed."),
      el("div", { className: "table-wrap compact" }, el("table", {},
        el("thead", {}, el("tr", {}, el("th", {}, "Fact"), el("th", {}, "Value"), el("th", {}, "Status"), el("th", {}, "Used?"))),
        el("tbody", {}, rows)))));
}

function requirementDetails(item, sources, status) {
  const conditions = item.condition_evaluations.length ? el("div", {},
    el("h4", {}, "Conditions checked"),
    el("div", { className: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Fact"), el("th", {}, "Rule needs"), el("th", {}, "Confirmed value"), el("th", {}, "Result"), el("th", {}, "Why"))),
      el("tbody", {}, item.condition_evaluations.map((check) => el("tr", {},
        el("td", { "data-label": "Fact" }, FIELD_LABELS[check.field_id] || humanise(check.field_id)),
        el("td", { "data-label": "Rule needs" }, `${OPERATOR_LABELS[check.operator] || check.operator} ${displayValue(check.field_id, check.expected_value)}`),
        el("td", { "data-label": "Confirmed value" }, displayValue(check.field_id, check.actual_value)),
        el("td", { "data-label": "Result" }, CONDITION_LABELS[check.status] || humanise(check.status)),
        el("td", { "data-label": "Why" }, check.explanation))))))) : null;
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
  return el("details", { className: "requirement" },
    el("summary", {}, el("span", { className: "title" }, shortTitle(item.requirement_id)), " ",
      el("span", { className: `pill ${status}` }, STATUS_LABELS[status] || status)),
    el("div", { className: "requirement-body" },
      el("p", { className: "small" }, item.description),
      status === "outside" ? el("p", { className: "notice small" },
        `The engine’s own result was “${STATUS_LABELS[item.status]}”, because no candidate rule covers the confirmed kind of business. It is shown as not assessed.`) : null,
      item.human_review_required ? el("p", { className: "notice small" }, "Human review is required before relying on this finding.") : null,
      reasons, conditions,
      el("div", {}, el("h4", {}, "Official sources"), el("ul", { className: "source-list" }, sourceItems)),
      item.evidence_requirements.length ? el("p", { className: "small muted" }, `${item.evidence_requirements.length} source-listed documents appear in the document checklist.`) : null));
}

function checklistCard(dossier) {
  if (!dossier.document_checklist.length) return null;
  const ruleIds = new Set(dossier.document_checklist.map((item) => item.requirement_id));
  const rules = dossier.requirements.filter((item) => ruleIds.has(item.requirement_id));
  const groups = ["required", "conditional", "optional", "unresolved"].map((applicability) => {
    const items = dossier.document_checklist.filter((item) => item.applicability === applicability);
    if (!items.length) return null;
    return el("div", {},
      el("h4", {}, `${APPLICABILITY_LABELS[applicability]} (${items.length})`),
      el("ul", {}, items.map((item) => el("li", {}, item.description, item.condition ? el("span", { className: "small muted" }, ` · ${item.condition}`) : null))));
  });
  return el("details", { className: "card collapsible" },
    el("summary", {}, el("h3", { className: "inline-heading" }, `Document checklist · ${dossier.document_checklist.length} documents`)),
    el("p", { className: "small muted" }, "Listed from the cited sources. An unresolved or candidate pathway does not make a document mandatory. Uploading and reviewing documents is available in the full app."),
    rules.map((item) => el("p", { className: "small" }, el("strong", {}, `${shortTitle(item.requirement_id)}: `), item.description)),
    groups);
}

function whatIfCard() {
  const input = el("input", { id: "what_if_turnover", type: "number", min: "0", step: "1", inputmode: "numeric", placeholder: "e.g. 200000000" });
  const output = el("div", { "aria-live": "polite" });
  const button = el("button", { className: "secondary", type: "button" }, "Compare");
  button.addEventListener("click", () => {
    if (input.value === "" || !Number.isFinite(input.valueAsNumber) || input.valueAsNumber < 0) {
      output.replaceChildren(el("p", { className: "notice error" }, "Enter a non-negative turnover in rupees to compare."));
      return;
    }
    const answers = collectAnswers();
    if (answers.error) {
      output.replaceChildren(el("p", { className: "notice error" }, answers.error));
      return;
    }
    const result = JSON.parse(bridge.compare_turnover(JSON.stringify(answers), input.valueAsNumber));
    if (!result.ok) {
      output.replaceChildren(el("p", { className: "notice error" }, result.error));
      return;
    }
    const changes = result.requirement_changes.map((change) => el("li", {}, shortTitle(change.requirement_id), ": ",
      el("span", { className: `pill ${change.before}` }, COUNT_LABELS[change.before]), " → ",
      el("span", { className: `pill ${change.after}` }, COUNT_LABELS[change.after])));
    output.replaceChildren(
      changes.length ? el("ul", {}, changes) : el("p", {}, "No finding would change status."),
      el("p", { className: "small muted" }, `${result.unchanged_count} findings unchanged. Your answers were preserved: ${result.original_profile_preserved ? "yes (checked by the engine)" : "NO"}.`));
  });
  return el("div", { className: "card what-if" },
    el("h3", {}, "What if the turnover were different?"),
    el("p", { className: "small muted" }, "Compares your current answers with a hypothetical exact, confirmed turnover using ORBIX’s scenario engine. Your answers are not changed."),
    el("div", { className: "row" }, el("div", { className: "field" }, el("label", { for: "what_if_turnover" }, "Hypothetical turnover (₹)"), input), button),
    output);
}

function limitationsCard(result, source) {
  const { dossier } = result;
  const download = el("button", { className: "secondary", type: "button" }, "Download readiness dossier (JSON)");
  download.addEventListener("click", () => exportDossier(result, source));
  return el("div", { className: "card" },
    el("h3", {}, "Limitations"),
    el("ul", { className: "small" }, dossier.limitations.map((item) => el("li", {}, item)), el("li", {}, STATUS_NOTE)),
    download,
    el("p", { className: "small muted" }, "The export includes the assessment date, whether the answers are fictional demo data, and the catalogue coverage."));
}

function exportDossier(result, source) {
  const { dossier, coverage } = result;
  const fictional = source.kind === "sample";
  const payload = {
    orbix_web_demo_export: {
      exported_at: new Date().toISOString(),
      data_source: fictional ? (source.edited ? "fictional_sample_edited" : "fictional_sample") : "user_input",
      fictional_sample: fictional ? source.label : null,
      notice: fictional ? "FICTIONAL DEMO DATA. This is not a real business." : "Answers entered in the ORBIX web demo. ORBIX has not verified them.",
      assessment_date: dossier.assessment_date,
      assessment_type: dossier.assessment_type,
      headline_as_shown: headline(result),
      findings_as_shown: dossier.requirements.map((item) => ({
        requirement_id: item.requirement_id,
        shown_status: displayStatus(item, coverage) === "outside" ? "outside_catalogue_not_assessed" : item.status,
        engine_status: item.status,
      })),
      status_note: `${STATUS_NOTE} A finding shown as outside_catalogue_not_assessed is not a regulatory conclusion, whatever its engine_status.`,
      catalogue_coverage: coverage,
      engine: engineInfo,
      disclaimer: "Prototype decision-support draft, not an official determination. ORBIX submits no government application and grants no approval.",
    },
    dossier,
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const link = el("a", { href: URL.createObjectURL(blob), download: `orbix-readiness-${dossier.assessment_date}-${fictional ? "fictional-demo" : "user-input"}.json` });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

/* ---------- Wiring ---------- */

function bindForm() {
  const form = $("#readiness-form");
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    evaluate({ reveal: true });
  });
  form.addEventListener("input", (event) => {
    if (event.target.id === "annual_turnover") updateTurnoverDisplay();
    if (event.target.closest("#schedule_1_rows") || ["schedule_1_reviewer", "schedule_1_basis"].includes(event.target.id)) updateScheduleProgress();
    if (dataSource.kind === "sample" && !dataSource.edited) {
      dataSource.edited = true;
      updateDataLabels();
    }
  });
  $("#kind_of_business").addEventListener("change", (event) => {
    $("#kind_other_field").hidden = event.target.value !== OTHER_KIND;
  });
  $("#kind_of_business_other").addEventListener("input", updateOtherKindHint);
  $$(".steps button").forEach((button) => button.addEventListener("click", () => showStep(Number(button.dataset.step))));
  $("#step-back").addEventListener("click", () => showStep(currentStep - 1));
  $("#step-next").addEventListener("click", () => {
    if (currentStep === 2 && turnoverInput().error) {
      updateTurnoverDisplay();
      $("#annual_turnover").focus();
      return;
    }
    showStep(currentStep + 1);
  });
  $("#answer-summary").addEventListener("click", (event) => {
    const target = event.target.closest("[data-goto]");
    if (target) showStep(Number(target.dataset.goto));
  });
  $("#clear").addEventListener("click", () => {
    applyAnswers({});
    setDataSource("user");
    showStep(1);
    // Also replaces an evaluation that is still waiting for the engine.
    if (bridge || enginePromise) evaluate();
  });
  $$("#presets button").forEach((button) => {
    button.setAttribute("aria-pressed", "false");
    button.addEventListener("click", () => {
      applyAnswers(presetAnswers(button.dataset.preset));
      setDataSource("sample", button.textContent);
      showStep(STEP_COUNT, false);
      evaluate({ reveal: true });
    });
  });
  $("#retry-engine").addEventListener("click", () => {
    // Reload for a clean start if the form never loaded, or if a failure after the runtime script
    // loaded left Pyodide half-initialised.
    if (!metadata || typeof loadPyodide === "function") window.location.reload();
    else startEngine();
  });
  $("#load-engine").addEventListener("click", startEngine);
  form.addEventListener("focusin", startEngine, { once: true });
  $$('a[href="#demo"]').forEach((link) => link.addEventListener("click", startEngine));
}

async function start() {
  bindForm();
  try {
    metadata = JSON.parse(await fetchText("engine/form_metadata.json"));
  } catch (error) {
    $("#load-engine").hidden = true;
    setStatus("failed", `The readiness check could not load its form: ${error.message || error}`);
    return;
  }
  buildForm();
  setStatus("idle", "The live engine loads when you reach this section, or when you start the check.");
  observeDemo();
}

document.addEventListener("DOMContentLoaded", start);
