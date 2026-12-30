# ORBIX

**Intelligence that connects the dots.**

| | |
|---|---|
| Event | EY Techathon 7.0 · Problem Statement 3: AI for Every Business |
| Team | KAIROS: Gitesh Patil, Vaibhavi Khilare |
| Live demo | <https://gitrog09.github.io/ORBIX/> (see [GitHub Pages demo](#github-pages-demo)) |
| Full app | Runs locally with `python main.py`; see [Run locally](#run-locally) |

## Hackathon submission overview

Small food businesses struggle to work out which FSSAI registration or licence
path may apply to them, what information is still missing, and which documents
to prepare. ORBIX turns structured business inputs and a limited plain-language
conversation into a provenance-aware profile with reviewable facts, evaluates
that profile against a narrow set of source-backed FSSAI candidate rules, and
produces a readiness dossier for human review.

- **Deterministic decisions.** Only code evaluates applicability. A language
  model may at most propose candidate facts; the default build connects no live
  model and uses a deterministic demo provider.
- **Sources first.** Every rule cites official FSSAI or FoSCoS sources. Missing,
  unverified or secondary sources block a conclusion.
- **Unknown is not false.** Missing, approximate or unconfirmed facts leave a
  requirement unresolved.
- **People confirm.** Extracted facts are candidates until a person confirms
  them; each Schedule 1 item needs a reviewer and a reason.
- **No false authority.** ORBIX never submits applications or claims government
  approval.

There are two ways to see it:

1. **GitHub Pages demo.** A static page that runs the real ORBIX rule engine in
   the browser and needs no installation.
2. **Full app.** The NiceGUI application with conversation, document intake,
   profile and evidence review, source governance, scenarios, dossier exports
   and audit history. It runs locally. Some scoped multi-profile capabilities
   are experimental/backend-only; the README's migration section describes
   the workflows that remain blocked.


## Architecture and implementation boundaries

The implementation is deliberately split between fact collection, deterministic
evaluation, persistence, and presentation. Conversation or document extraction
can suggest facts; neither is allowed to decide a regulatory pathway.

| Layer | Implementation | Responsibility |
|---|---|---|
| UI and orchestration | `main.py`, `orbix/conversation_ui.py`, scoped UI modules | NiceGUI pages, user actions, review flows and page-level orchestration |
| Domain and rules | `orbix/domain.py` | Pydantic domain models, fact states, source/rule validation, condition evaluation and Schedule 1 screening |
| Fact extraction | `orbix/fact_extraction.py` | Limited deterministic English transcript parsing, turnover parsing and correction detection |
| Conversation boundary | `orbix/conversation.py`, `orbix/providers.py` | Consent-aware message handling, strict provider-payload validation, candidate creation and explicit review; default provider is offline/fake |
| Evidence | `orbix/evidence.py` | File signature/size checks, SHA-256 duplicate detection, local text extraction, candidate linking and reviewer decisions |
| Persistence and access | `orbix/database.py`, `orbix/profile_store.py`, `orbix/database_safety.py` | SQLite version history, audit events, optimistic concurrency, scoped capabilities and disposable-test database guards |
| Decision output | `orbix/workflows.py`, `orbix/dossier.py`, `orbix/exports.py` | Clarification issues, review drafts, readiness dossier and PDF/JSON serialization |
| Static demo | `docs/`, `orbix/orbix_web.py`, `tools/sync_pages_engine.py` | Pyodide browser bridge and a generated copy of the deterministic engine/catalogue |

### Assessment flow

1. A user supplies typed information, a supported English transcript, or a
   document. Original conversation text is stored only after explicit consent.
2. The parser/provider boundary returns candidate facts with source context.
   Server-side validation rejects unsupported fields and malformed provider
   output. Document text and extracted values remain untrusted.
3. A reviewer explicitly confirms or rejects candidates. Conflicts, approximate
   turnover, incomplete Schedule 1 assessments, and stale profile versions
   block dependent conclusions.
4. The domain evaluator checks configured conditions against confirmed facts,
   rule dependencies, effective dates, and source verification status. Unknown
   inputs remain unresolved; they are not silently treated as false.
5. The dossier and exports preserve findings, unresolved items, source
   references, and review context for a person to inspect.

The rule engine is deterministic; the current conversation implementation is
not a general-purpose AI assistant. The configured provider interfaces do not
mean a live LLM or speech backend is available. Browser SpeechRecognition is a
separate browser capability and its availability and data handling depend on
the browser.

### Current rule catalogue

The checked-in catalogue is intentionally narrow. It includes a Schedule 1
Central Licensing candidate, conditional turnover candidates for confirmed
General manufacturing new applications dated on or after 2026-04-01, a
conditional grains/cereals/pulses milling State Licence candidate, an
existing-FBO migration review hold, and an indicative General manufacturing
Schedule 2 document checklist. Each candidate still requires the specified
facts, source checks and human review. The catalogue does not classify a
product from a description or provide a complete licence determination.


## GitHub Pages demo

GitHub Pages serves static files only, so it cannot run the NiceGUI server,
its live connection or SQLite. The site in `docs/` instead runs the unchanged
ORBIX engine (`domain.py`, `dossier.py`, `scenario.py`, `workflows.py` and
`catalog.py`, with the bundled rules, sources and fictional demo profile) in
the browser through [Pyodide](https://pyodide.org/) v0.29.5 (Python 3.13).
Visitors start from a fictional sample, which is labelled as fictional demo
data in the form, the results and the export, or work through four steps:
business details, financial information, the Schedule 1 screen and
confirmation. Results lead with the overall assessment, possible pathways,
missing information and next actions taken from the app's own clarification
questions. Collapsible sections then give each rule's condition checks and
official sources, and the document checklist. A turnover what-if comparison
and a downloadable JSON dossier, labelled with the assessment date, data
source and the statuses as shown on screen, follow. A kind of business that the catalogue does not cover is
reported as outside the current catalogue rather than as a regulatory
conclusion.

Nothing is stored or sent to a server. The engine loads only when the demo is
on screen or a visitor starts the check. The first load downloads about 7.5 MB
from `cdn.jsdelivr.net` (Pyodide, pinned with a Subresource Integrity hash, and
its checksummed packages). The page needs WebAssembly and access to that CDN.

To publish it, open the repository's **Settings → Pages**, choose **Deploy from
a branch**, select `main` and the `/docs` folder, and save. The site appears at
<https://gitrog09.github.io/ORBIX/> after GitHub finishes the deployment.

To preview it locally:

```powershell
python -m http.server 8000 --directory docs
```

Then open <http://127.0.0.1:8000/>.

The engine files in `docs/engine/` are copies. After changing any of them in
`orbix/` or `data/`, run `python tools/sync_pages_engine.py`, which also
regenerates `docs/engine/form_metadata.json` so the form can render before the
engine loads. `tests/test_pages_site.py` fails while a copy or the metadata is
stale.

## About this prototype

ORBIX is a prototype regulatory-readiness workflow for the team's selected
FSSAI food-business registration/licensing demonstration journey. The FSSAI
journey is a team-selected demo, not an organizer-prescribed journey. The
original EY organizer task-pack PDF is not available in this workspace; do not
treat the project as a complete implementation of organizer requirements.

ORBIX separates fact collection from regulatory evaluation. Only deterministic
code evaluates configured rules. Unknown or unconfirmed facts and unsupported
sources remain unresolved. ORBIX does not submit government applications,
authenticate uploaded documents, provide legal certification, or claim
government approval.

## Current status and regulatory boundary

- `data/rules.json` contains a small, source-backed set of FSSAI licensing
  candidates and a conditional manufacturer document checklist. It is not a
  complete regulatory catalogue and does not determine a final licence.
- `data/sources.json` contains inspected official references and references
  pending further review. The pending FoSCoS document page and snack-category
  direction do not support active rules.
- A fresh download of the 2026-03-27 FAQ had a SHA-256 mismatch with its
  pre-existing source record. That record was left unchanged; active rules cite
  a separately identified 2026-12-21 retrieval. The checksum discrepancy still
  merits reconciliation.
- The product's FoSCoS kind of business, application context/date, turnover,
  and complete Schedule 1 screen must be confirmed before a threshold
  candidate can be considered. Synthetic profile values are not used as
  confirmed facts.
- `data/sources/` contains a dated FSSAI amendment-index snapshot and a manifest
  linking inspected official documents to their source IDs, URLs, and SHA-256
  hashes. Full source PDFs are not redistributed in the repository. The
  official index listed amendments dated 10 March and 23 June 2026 on the
  retrieval date; this does not establish complete legal currency beyond that
  review.
- `data/demo/rules.json` and `data/demo/sources.json` are isolated synthetic
  fixtures. They are only evaluated through the explicitly enabled demo
  workflow and must never be copied into the real regulatory catalogue.
- The organizer requirements currently available to the team were supplied as
  conversation text. The original task-pack PDF and any additional organizer
  source/evidence pack remain unavailable here.

## Features

- For an explicitly disposable fixture workspace, set `ORBIX_TEST_FIXTURE=1`
  together with separate `ORBIX_CONFIG_DIR` and `ORBIX_DATA_DIR` paths before
  starting ORBIX. Every page and exported dossier identifies the workspace as
  test data; confirmations are test decisions, not real-world verification.
  A configured profile containing a `test_fixture` fact also enables the
  warning. The flag does not create or isolate a database by itself. Without
  either marker, normal demo and production defaults are unchanged.
- Repeating an unresolved correction with the same value and precision keeps
  one pending correction. Conversation messages remain in history and point
  to the existing review; distinct proposed values remain available for review.
  Concurrent stale requests must be reloaded before retrying.
- Home links its summaries to the related pages and offers a resume action
  when the current tab retains valid access to a conversation. Fictional
  example information is not presented as the user's own business data.
- **Review & Confirm** groups information by business details, premises,
  activities, and products and turnover. Its counts show information waiting
  for review, documents awaiting review, distinct questions plus pending
  correction intents, and completed decisions. Reviewed decisions are
  collapsed by default. Fictional examples are identified separately.
  Missing checklist documents are shown separately because an unresolved
  pathway does not establish that they are required.
- Review decisions are individual and require an explicit confirmation.
  Document confirmation requires a review note; a document changed since the
  page loaded must be reviewed again. Conversation candidates use their
  originating conversation's browser-tab access to preserve ownership; open
  the conversation review in the same tab where it was created. Complex
  corrections and clarifications continue in the existing detailed workflows.
- Profile facts retain provenance and confirmation status; profile saves use
  optimistic concurrency and reject stale edits.
- In Business Identity, explicitly confirm or reject each populated synthetic
  demonstration input. Confirmation preserves its synthetic provenance and
  does not verify a real-world fact; the dossier lists confirmed synthetic
  inputs separately. Saved user-provided facts and candidates are listed
  separately with their source and review status. Standalone candidates can
  be confirmed or rejected there; conversation candidates are reviewed in
  their originating conversation in the same tab. Unknown facts and Schedule 1
  still need separate review.
- The deterministic evaluator uses the current calendar date by default and
  supports historical assessments and explicitly labelled future simulations.
  Future effective rules remain unresolved until their effective date.
- The FSSAI turnover bands are shown only as conditional candidates for
  confirmed General manufacturing new applications dated on or after
  2026-04-01, after a complete Schedule 1 screen. Existing FBO migration
  remains unresolved because the reviewed FAQ states no migration deadline.
- The candidate rules use `application_context` (`new_application` or
  `existing_fbo`), strict ISO `application_date`, a confirmed FoSCoS
  `kind_of_business`, and a `schedule_1_screen` with individual assessments
  for all ten items I-X. Each applicable or not-applicable assessment needs a
  reviewer and supporting rationale or evidence ID. A legacy match list,
  including `[]`, never establishes completion.
- The dossier distinguishes required, conditional, optional, and unresolved
  source-listed documents. Uncertain pathway applicability does not turn a
  document into a mandatory missing item.
- Link evidence explicitly to a checklist ID in Evidence Centre. Only linked
  evidence marked confirmed with a review note can satisfy an item; pending,
  rejected, unreadable and conflicting evidence remain visible separately.
  Unambiguous legacy links are labelled with their provenance. Review does not
  authenticate a document or establish FSSAI acceptance.
- The intelligence and source-review workflows keep missing or unverified
  material unresolved and record source-review history and audit events.
- Evidence intake accepts PDF, PNG, JPG, and JPEG files up to 10 MB. Files are
  stored in the local data directory, hashed for duplicate detection, and
  text-extracted locally. Extracted facts are candidates requiring human
  confirmation; extraction does not authenticate a document. OCR is attempted
  for image-only pages when local Tesseract is available. Deduplication is
  currently global: an identical file already stored for a different profile
  cannot yet be uploaded, and its record is not returned.
- Talk to ORBIX provides a chat composer after starting or recovering a
  consented conversation. Type or edit a message and use **Send** or Enter
  (Shift+Enter adds a line);
  the attachment button opens the existing document intake and review workflow.
  The conversation sidebar lists only conversations recoverable in the current
  tab. Fact and correction decisions open review dialogs and require an
  identified reviewer. Profile documents remain profile-scoped rather than
  being attributed to an individual conversation.
  Uploading does not confirm document validity. The composer can use browser-provided
  SpeechRecognition when the browser supports it. Browser speech processing,
  language support, and data handling vary; the interface warns users before
  use. Start and Stop control one recognition session; late results and
  results arriving after manual transcript edits are discarded. Extracted
  candidates require review. The previous standalone extraction workflow is
  available under **Advanced transcript tools**. Use `field:value` lines (annual
  turnover as ungrouped rupees, explicitly marked INR, or a lakh/crore amount), or supported
  English expressions such as `My turnover is around 80 lakh` and
  `My annual business turnover is ₹1,00,00,000`. Annual turnover statements
  can be combined with supported English introductions such as
  `I run a textile manufacturing business in Nashik` or
  `I own a small bakery in Pune`. The original wording remains in the source
  for review; a business description does not establish a licence or product
  category. Conversations linked to the same profile share profile facts, so
  differing values are held for conflict review rather than silently replaced.
  Annual turnover statements
  may use ungrouped rupee amounts or valid Indian comma grouping; unqualified
  bare amounts require explicit currency or an annual turnover statement. For these
  expressions lakh and crore denote INR; other currencies and units are not
  accepted. Approximate turnover remains unavailable to rules even after review
  until an exact value is supplied and confirmed. Hindi and Marathi natural
  language extraction is not supported. A differing transcript value is held
  alongside the existing fact until the user explicitly confirms one in
  Business Identity. Speech metrics
  record browser outcomes but include listening time and are not an isolated
  recognition-latency measure. No speech or LLM provider is configured by
  default.
- Conversation messages distinguish typed, quick-reply, browser-speech, edited browser-speech
  and explicitly simulated-speech sources. Quick replies submit the displayed answer
  through the same review workflow as typed messages; they do not confirm a fact.
  Edited speech retains its original
  recognized transcript in the consented conversation. After starting or
  recovering a consented conversation, **Send** submits the editable message
  directly; it does not confirm a
  fact. A duplicate value is not saved as another profile fact, and links to
  the existing record for review. The local UI marks a
  browser recognition callback as browser speech; a browser can be modified or
  simulated, so this is not proof of microphone use or speaker identity. There
  is no simulated-speech UI; the simulated source is for controlled service
  callers and tests.
- Five isolated demo scenarios illustrate changes, missing facts, ambiguity,
  unmet conditions, and source conflicts. Scenario results distinguish missing
  facts from confirmed unmet conditions and show condition-level values.
  Scenario 5 compares incompatible equality claims from two synthetic fixtures
  about the same single-valued demo fact and requirement. It leaves the finding
  and other synthetic findings that depend on the disputed fact unresolved,
  and prepares an unsubmitted human-review escalation; neither fixture is
  regulatory authority. This is not general detection of conflicts between
  real regulatory documents.
  Sample documents are visibly marked synthetic and are not valid government
  records.
- Resolve mock clarification drafts reuse the selected issue's question and
  context, limit unresolved facts and citations to linked items, and preserve
  synthetic-input provenance. Pending sources are labeled and are not treated
  as authority; drafts are not submitted.
  Resolve, dossier, audit, and settings views support review workflows.
  The Dossier page accepts a selected assessment date and records it in the
  decision pack. Future-date results are hypothetical and do not predict future
  legislation. PDF and JSON exports are drafts for human review, not
  applications or official determinations.

## Conversational safety foundation

The programmatic conversation pipeline accepts a consented user message,
requests a structured interpretation, validates it against a server-side field
allowlist and the existing deterministic parser, and returns reviewable
candidates or an explicit failure/clarification. Recognized turnover corrections
may add a blocking state to the associated profile, atomically with the
message; they do not automatically replace or confirm a fact. The pipeline does
not evaluate rules, select product categories or licence pathways, verify
sources, or submit anything. The Voice page connects this pipeline to the
offline deterministic fake provider; it is not a live model.

`orbix/providers.py` defines the asynchronous `ConversationProvider`
interface and an offline `FakeConversationProvider`. Instantiate the fake
programmatically with `FakeConversationProvider("normal")`, `"ambiguity"`,
`"contradiction"`, `"incomplete_correction"`, `"malformed"`, `"failure"`,
`"timeout"`, `"unknown_field"`, `"invalid_field_id"`, or `"unsupported"`.
These are deterministic test fixtures, not a language model. Setting
`ORBIX_LLM_PROVIDER` does not activate the fake or any other provider.
There is **no real LLM integration** in this phase.

The strict provider response contains an intent, candidate field/value,
exact/approximate/unknown qualifier, source quote, optional provider-supported
confidence, and clarification status/reason. Unknown fields and non-allowlisted
fact IDs are rejected; independently valid candidates remain reviewable when a
different candidate is invalid. The server verifies candidates against the current
message; provider output cannot assign confirmation, provenance, reviewers,
timestamps, regulatory conclusions, or operational actions. Session/message
IDs, message timestamps, profile-version snapshots and review state are
server-controlled. Supported candidates are persisted as unconfirmed facts or
conflicts, not authoritative facts. `ConversationService.review_candidate`
requires an explicit decision, reviewer, current conversation version, and
current profile version. Reviews advance both versions; call `get_state` to
recover them. Conversation correction and conflict reviews also validate the
session capability and versions within the profile update transaction.

The offline fake's limited English interpreter is connected to the conversation
service, including server-chosen turnover and constitution follow-ups.
`ConversationService.get_state` recovers pending reviews and the last
follow-up from persisted session data. Follow-up grounding looks back at most
ten turns; after longer interruptions the user must restate the field.
Recognized city-only locations are stored as `operating_location`, not as a
full premises address. Rejecting a competing transcript candidate leaves the conflict
blocked until the existing conflict-selection workflow explicitly resolves it.

Original conversation messages are retained verbatim only after explicit
storage consent. Incomplete corrections and multiline corrections require
clarification rather than silently discarding a later statement. A supported
single-turn English turnover correction can refer to an unambiguous previous
turnover candidate, but remains unconfirmed and requires review. This is
limited pattern matching, not general conversation or multilingual
understanding. Approximate turnover remains excluded from regulatory
evaluation, and the clarification requests an exact value. An exact turnover
requires an explicit review with reviewer and reason; ordinary profile saves
cannot remove the qualifier or alter its value and provenance. Profile history
and an atomic audit event retain the previous value and source.

Recognized corrections or differing statements block the affected existing
confirmed or extracted fact pending review. Original conversation messages
remain in the consented session; candidate facts retain their source references
and relevant utterance text. Review requires
the current profile version. Business Identity can explicitly select the
original or a complete correction. An incomplete correction cannot be selected
as a replacement; the original remains selectable when one exists. Deleting
the conversation first removes its stored message content and prevents
selecting its correction; the original value may still be reviewed. Correction
recognition is intentionally limited; an unrecognized or unassociated
statement cannot be guaranteed to block a fact. The Voice page also retains
its separate transcript extraction workflow; when its correction-storage
consent is granted, both utterances are retained until review or deletion.

Pending corrections carry their target field and block only that fact. An
explicitly identified business-constitution correction can be reviewed and
resolved in Business Identity; only the supported, unambiguous constitution
values can be selected as replacements. Other recognized fields are blocked
pending review, but their corrected values are not yet parsed. Fieldless
conversation corrections without an unambiguous previous turnover candidate
require clarification instead of assuming turnover. Legacy stored correction
records without a target are interpreted as turnover records. A recognized
correction without an identifiable target creates a persisted assessment hold
without changing individual fact availability. The same owner can identify a
single target or explicitly cancel one pending intent through the conversation
service. Fresh rule evaluation, scenario comparison and dossier generation are
blocked until all unidentified intents are resolved. Existing assessment pages
show a hold warning; they do not provide a conversation interface.

Rule findings can depend on several facts or explicit prerequisite rules: for
example, the existing turnover screening conditions also reference application
context, application date, kind of business, and the Schedule 1 screen.
An unresolved input may make such a finding unresolved; it does not change
the confirmation status or provenance of the other facts.

Scenario simulations cannot replace approximate facts or facts that have
unresolved transcript, evidence, contradiction, or correction blocks. Resolve
the fact through its review workflow before proposing a different value in a
simulation. Saving a simulation requires the profile version used for the
comparison still to be current; reload and repeat the comparison after a
profile change.

When document candidates differ, the current and incoming values and source
references are retained in a conflict requiring explicit selection in Business
Identity. For annual turnover only, a plain numeric string and its numeric
equivalent are compared numerically; unsupported amounts are not normalized.
Selecting evidence does not authenticate a document. Older conflicts recorded
only as evidence IDs without a stored candidate cannot use this selection
workflow and remain blocked for manual reconciliation. Only one new competing
document alternative can be retained at a time; resolve it before adding more.

### Consent, isolation and retention

`ProfileRepository.create_conversation(profile_id, owner_id, consent=True)`
creates a session with a server-generated bearer capability; reads, writes and
deletion check the session, profile, owner and capability. Concurrent writes
require the expected conversation version. Each message records the latest
profile version at storage time, and conversation events are audited
atomically without message content. Provider failures are recorded as failures,
not successful answers; consented original messages are retained even when
interpretation fails. A pending unidentified correction survives session deletion;
the same owner must identify or cancel it in another consented session.

The caller must already have authorized the owner for the profile: the local
demo has no authenticated user identity or production-grade tenant isolation.
The Voice interface uses one local profile owner and retains each conversation
capability in browser `sessionStorage`, not `localStorage` or a URL. Refresh
and reopening sessions work only while the tab retains the capability; closing
the tab normally loses it. Browser duplicate-tab or opener behavior can copy
session storage. A missing or invalid capability cannot be replaced by the UI.
Starting a new consented conversation does not reset the shared profile.
If corrections to the same field originate in multiple sessions, conversation
review refuses to resolve them together; use the existing Business Identity
review workflow. Do not expose this unauthenticated local demo to untrusted users.
Treat the bearer capability as a secret. Conversation text is stored in
plaintext in the local SQLite database. `delete_conversation` logically removes
the session and messages while retaining audit metadata; it does not guarantee
physical erasure from SQLite files or backups. The latest profile scrubs
unreviewed candidate values and transcript text from the deleted session;
explicitly confirmed profile values remain, without their transcript text.
Historical profile versions can still contain prior values and utterances.
There is no automatic expiry,
retention scheduler or user-facing deletion screen. Deletion is the current
programmatic way to withdraw storage consent.

Provider calls use a bounded timeout and no automatic retries. Re-sending the
most recent failed message creates a visibly numbered retry linked to its
original attempt. A retry is rejected after one succeeds, and a correction
retry retains the original hold rather than creating duplicate holds. A newly
entered message is not a retry and may describe a new operation.
When storage is available,
metrics record fixed
provider/model identifiers, latency, success or failure category, and token
usage only when supplied by the provider; prompts and document text are not
included. The fake reports no token counts, and cost estimation is not
implemented. Fake-provider tests exercise error handling, isolation and
multilingual text preservation, not recognition or translation accuracy.
Real microphone, Hindi/Marathi language understanding, spoken responses and
live-provider behavior have not been validated by these tests.

## Experimental profile foundation

`orbix.profile_store.ProfileFoundation` provides an explicit, offline-only
version 4 migration and scoped profile reads. Stop every legacy ORBIX process
before migrating; this prerequisite is not enforced by an interprocess lock.
Migration rejects ambiguous ownership and rolls back on failure. It does not
run automatically and does not restore backups.

An experimental version 5 access upgrade invalidates version 4 grants and
unused setup codes, without changing business records. Stop all ORBIX instances
and, using a local OS account authorized to administer the database, run:

```powershell
python -m orbix.profile_admin --database C:\path\test.sqlite3 upgrade
python -m orbix.profile_admin --database C:\path\test.sqlite3 upgrade-evidence
python -m orbix.profile_admin --database C:\path\test.sqlite3 upgrade-creation
python -m orbix.profile_admin --database C:\path\test.sqlite3 upgrade-lineage
python -m orbix.profile_admin --database C:\path\test.sqlite3 recover --profile-id PROFILE_ID
python -m orbix.profile_admin --database C:\path\test.sqlite3 review-source
```

Each command asks the operator to confirm that the application is offline.
The exclusive SQLite transaction prevents overlapping database transactions,
but cannot detect an idle old process or prevent it from restarting; stopping
all instances is an operator responsibility. Recovery revokes the profile's
existing tab grants and prints a one-time code to the local terminal. Keep the
code private and do not use a logged terminal. Do not restore an old backup to
recover access after later writes. Do not restart an older ORBIX version after
the lineage upgrade: older code cannot enforce grant ancestry.

The version 5 backend issues hashed, server-session-bound capabilities with an
absolute eight-hour lifetime. Additional grants cannot outlive their parent.
Version 6 rebuilds evidence metadata transactionally, preserving existing
records and enforcing unique hashes per profile and unique storage keys.
Ambiguous ownership or unsupported custom evidence indexes or triggers stop
the migration. Evidence writes require version 6. Version 7 adds a transactional
profile-creation request table; it requires version 6 and does not alter
existing profiles or grants.

Version 8 requires version 5 and can be applied before or after versions 6 and
7. Since older grants do not reliably record their parents, it transactionally
revokes every previously unrevoked grant, preserves the grant rows, and records
per-profile audit events. Existing access requires explicit offline recovery;
the migration does not restore access. A recovered grant is a new root.
The offline source-review command requires version 8, an explicit offline
confirmation, and an inspection confirmation before marking a source verified.
Scoped dossiers still apply global reviews only as restrictions.

After versions 7 and 8, `TabProfileFoundation.create_profile(name, access=access,
request_id=request_id)` requires an active existing profile grant and a
canonical UUIDv4 request ID. Any valid grant holder can create a separate
profile, but cannot access other existing profiles. Retries with the same
request ID, original grant and name return the same new grant; another name is
rejected. Different requests may use the same display name. Creation, the
hashed initial grant and audit events commit together. The new credentials are
derived from the creator's secret and the request and profile identifiers, so
retries do not require storing raw credentials. The new grant expires
no later than the creator's current grant. A retry is not recoverable through a
different or revoked creator grant; use offline recovery for a lost new grant.
New-profile and additional-tab grants record their parent. Every authorization
checks the complete lineage, so a revoked, expired, missing, or inactive
ancestor invalidates all descendants without deleting or rewriting their
records. The check takes time proportional to lineage depth. Revocation is
idempotent and commits with its audit event.

Authorization and protected reads use the same SQLite transaction snapshot;
writes and revocations serialize. In-flight reads that acquired an earlier
snapshot can finish after revocation commits, particularly in WAL mode.
Authorization checks started after the commit reject the revoked lineage.

`ProfileRepository(path, profile_access=access)` exposes scoped conversation
and evidence operations. Every protected transaction revalidates the profile
grant; conversation operations also require their separate conversation
capability. Existing conversation interpretation, candidate review and
correction workflows are reused. Standalone assistant messages have an explicit
role and a caller-supplied UUID for idempotent retries. Evidence review uses
optimistic timestamps, and file reads verify SHA-256 integrity.
Scoped evidence confirmations and rejections require a reviewer name, recorded
with the decision in the profile's audit history. Names are self-asserted, not
authenticated or identity-verified. Older review events may not
include a reviewer; ORBIX does not infer one.

`ScopedDossierService(path, access)` builds a dossier or JSON/PDF export from
an authorized, consistent profile snapshot. It uses only that profile's
evidence and audit history. Global source-review records may restrict a
source's verification status, but cannot upgrade an unverified source or
contribute their free-text notes. The existing `build_dossier` and export byte
functions are pure serializers, not authorization entry points; do not expose
them directly to clients as scoped endpoints. The scoped service does not
include uploaded file contents and does not persist export files or metadata.

`orbix.profile_tab` provides session-storage transport, keeps multiple
profile grants per tab, and validates restored or selected credentials
server-side. The NiceGUI application shows a profile-access gate on every
existing page for a migrated database. Version 8 grants already stored in the
tab can be selected explicitly; the gate checks access when listing and
selecting profiles and periodically clears expired or revoked selections.
Switching clears the previous conversation selection. To redeem a one-time
code, first stop ORBIX and have a trusted local administrator run the offline
`recover` command shown above. The version 4 setup code is invalidated by the
version 5 upgrade, so the first code usable on version 8 is also issued by
offline recovery. Restart ORBIX with an operator-provided trusted HTTPS
certificate and key:

```powershell
$env:ORBIX_TLS_CERTFILE = "C:\path\certificate.pem"
$env:ORBIX_TLS_KEYFILE = "C:\path\private-key.pem"
python main.py
```

Open the HTTPS address in the browser and enter the profile ID and one-time
code at the gate. Protect the private key and use a certificate trusted by
the browser. Code redemption is disabled on HTTP, including loopback HTTP;
the application must itself terminate TLS. Supplying only one TLS setting
prevents startup. ORBIX does not save the code in browser storage, logs or
audit events; the resulting capability is saved only in the tab's session
storage. Browser extensions and password managers are outside this control.
If delivery fails, the application attempts to revoke the new grant and
offline recovery may be necessary. There is no online administrator recovery.

The browser onboarding endpoint permits five attempts per minute across the
application process, including successful and malformed attempts. This
in-memory limit resets on restart and is not coordinated across processes;
it can be exhausted by another caller and is not production-grade abuse
protection.

A normally
opened new tab starts without access; opener-created tabs discard inherited
ORBIX credentials. Session storage is not strong tab identity: browser tab
cloning, copied credentials or malicious same-origin scripts can replay them,
and server-side session binding cannot distinguish such a replay. This is not
a replacement for production authentication.

On a migrated database, Talk to ORBIX uses the active profile grant and a
separate conversation capability for each chat. Conversations created in this
tab can be recovered in the same tab after refresh or application restart.
Switching profiles clears the active conversation; only conversations whose
capabilities are available and valid for the selected profile are listed.
Losing tab storage can prevent recovery. Conversation renaming and deletion
are not available in this scoped interface.

The scoped chat includes browser speech recognition, editable transcripts,
typed input and a cancel action. Recognized and edited speech retain their
provenance when sent. Recognition requires browser support and microphone
permission and may use a browser speech service; ORBIX does not store audio.
Speech provenance is browser-reported, not proof of microphone origin.
The scoped voice page offers a Speech diagnostics panel. After a recognition
attempt, refresh it to see browser support, secure-context and microphone
permission status, language, observed start/end events, native error category,
and whether a transcript was received. It does not display or log the transcript
or audio. Permission status may be unavailable, and a native network error does
not identify which part of the browser speech service failed.
Switching profile or conversation cancels pending recognition. The advanced
transcript tool previews candidates only: send the message to the scoped
conversation for candidate or correction review. Business interpretation is
English only; recognition availability depends on the browser and language.

On migrated databases with the version 6 evidence upgrade, My Documents uses
the selected profile's grant to upload, preview, download, link and review documents.
Documents are shared across that profile's conversations, not transferred
between profiles. New checklist links, including legacy workflow links, must
exactly match catalogue evidence IDs. Existing records are not rewritten. Uploads
await human review or are marked unreadable; neither upload nor review proves
authenticity or compliance. Profile changes discard the displayed document
state and prevent pending operations from committing after the switch. Evidence
access requires offline version 6 migration if it has not already been applied.
Downloads are prepared off the UI thread and revalidate the profile grant and
document before being queued. A profile switch or disconnect during preparation
cancels delivery. NiceGUI sends the bytes to the browser over its existing
connection; once queued or delivered, they cannot be reliably recalled by a
subsequent switch or revocation. Filenames are sanitized independently of the
random storage key, and downloads use the generic binary MIME type.

The other legacy business workflows remain blocked on migrated databases.
Scoped profile creation and dossier/export workflows are backend-only. Do not
migrate a working database until the remaining workflows are integrated;
multi-profile support is not complete.

## Run locally

Use Python 3.11 or newer:

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py
```

Open the local URL printed by NiceGUI. The default binding is
`127.0.0.1:8080`. Optional process environment variables:

- `ORBIX_HOST` and `ORBIX_PORT` select the local interface binding.
- `ORBIX_CONFIG_DIR` selects the directory containing `demo_profile.json`,
  `rules.json`, and `sources.json`.
- `ORBIX_DATA_DIR` selects the directory for the SQLite database and private
  evidence files. It defaults to the repository's `data` directory.
- `ORBIX_SPEECH_PROVIDER` and `ORBIX_LLM_PROVIDER` only report provider status;
  provider integrations are not implemented in this build.

Select the same environment in VS Code via **Python: Select Interpreter** so
Pylance resolves the installed dependencies. In the inspected development
environment, the application and pytest used Python 3.13, while Pylance was
set to a separate Python 3.15 installation without NiceGUI. Selecting the
project environment resolves that mismatch; no packages were installed into
the other interpreter.

Run the test suite with:

```powershell
python -m pytest -q
```

The pytest bootstrap creates a unique disposable directory outside the
repository before importing application code. It sets `ORBIX_TEST_MODE=1`,
`ORBIX_TEST_ROOT`, and `ORBIX_DATA_DIR`; subprocesses must inherit these
variables and the test bootstrap's `PYTHONPATH`, which also guards direct
SQLite connections in Python subprocesses. To configure an isolated test or
browser launcher independently,
create a dedicated existing directory outside the repository, place a
`.orbix-disposable-test-root` marker in it, and set those variables before
importing ORBIX. The data directory must already exist inside that root.
Test-mode database paths must be absolute, within that approved root, and
must not be hard-linked. Never mark an existing real data directory as
disposable. Normal local execution without test mode retains its configured
database behavior.

The test runner writes a JSON report of initial and final hashes for each
disposable database and its WAL and rollback-journal sidecars. A test declares
each database before opening it, either with `register_test_database` (an
explicit purpose and a `read_only`, `writes`, or justified `exempt`
expectation) or with a `database_read_only` or `database_writes` marker.
Several test modules apply `database_writes` to every test in the module, so a
new test there that opens an undeclared database is treated as writing it. A
read-only test in such a module must call
`register_test_database(..., expectation="read_only")` before opening the
database; adding the `database_read_only` marker is rejected as conflicting.
Python subprocesses may open only databases the parent test declared before
starting them. The runner records every child the test process starts through
`subprocess.Popen` (including `subprocess.run`), confirms it has stopped
before hashing, and reports its return code and whether it exited or was
terminated by the test. Framework self-tests that
deliberately create invalid files use a separate disposable root that is
removed afterwards and excluded from the session scan.

The run fails unless the report is complete: no missing expectation, purpose,
or owner; no change to a read-only database; no database whose final hash could
not be taken; no leftover `-journal`, `-wal`, or `-shm` file; no SQLite open
outside a test; no subprocess still running when its test finished; no
interrupted session; no unregistered SQLite file and no link or unreadable
entry in the test root. A nested pytest session must use its own disposable
root. Hashes are not atomic snapshots of concurrently written
files, and a SQLite header check does not prove database integrity. Processes
started through `multiprocessing`, asyncio subprocesses on Windows,
`os.system`, `os.spawn*`, and processes started by a subprocess are not
tracked. Hard-link alias rejection is tested. Symlink alias rejection is
unverified on Windows machines that deny symlink creation (WinError 1314),
where its test is skipped. Automation that discards the test
environment, skips Python startup (for example with `-S`), or uses native
SQLite outside Python's audit hooks must provide its own isolation.

Check Python syntax with:

```powershell
python -m compileall -q orbix main.py tests
```

## Safe configuration

Only configure a real rule when its applicability conditions and wording are
supported by inspected source material. The current rules are narrow
candidates, not a complete determination. For each proposed rule:

1. Establish the relevant business facts and application context. Unconfirmed
   facts must not be used to reach a conclusion.
2. Register the source and verify the cited section against the actual
   official or organizer-provided material.
3. Configure only source-supported conditions, dependencies, and evidence;
   preserve conditional and unresolved document applicability.
4. Add focused tests for applicable, inapplicable, conditional, and unresolved
   outcomes, including missing or unverified sources.

The evaluator rejects duplicate rule and requirement identifiers, unsupported
or type-incompatible conditions, circular dependency conclusions, unresolved
facts, and unverified/non-authoritative sources rather than treating unknown
information as false. Synthetic fixtures remain separate from real rules.

## Project layout

- `main.py` — NiceGUI pages and workflow wiring.
- `orbix/domain.py` — typed models and deterministic rule evaluation.
- `orbix/database.py` — SQLite persistence, version history, audit, and
  optimistic concurrency.
- `orbix/catalog.py` — configuration loading and persisted source-review
  overrides.
- `orbix/evidence.py` — local evidence intake, extraction, and review.
- `orbix/workflows.py`, `orbix/scenario.py`, and `orbix/demo.py` — review and
  synthetic demonstration workflows.
- `orbix/dossier.py` and `orbix/exports.py` — decision-pack model and exports.
- `data/sources/` — inspected official source documents and amendment-index
  snapshot used by the limited FSSAI candidate catalogue.
- `orbix/providers.py` — structured interpretation contract and offline fake;
  real providers remain unconfigured.
- `orbix/conversation.py` — consent-bound conversation interpretation and
  server-side validation.
- `tests/` — domain, persistence, evidence, workflow, export and GitHub Pages
  site tests.
- `docs/` — the static GitHub Pages site. `docs/engine/` holds copies of the
  rule engine and catalogue, `orbix_web.py` (the bridge used in the browser)
  and the generated `form_metadata.json`.
- `tools/sync_pages_engine.py` — refreshes the engine copies and form metadata
  in `docs/engine/`.

No government submission, OCR service, external speech provider, or LLM
integration is configured in the default build.
