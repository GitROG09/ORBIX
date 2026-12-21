# ORBIX

**Intelligence that connects the dots.**

ORBIX is a prototype regulatory-navigation platform for one organizer-prescribed
Indian MSME journey. It separates language interpretation from regulatory
evaluation: only deterministic code evaluates verified rules, and the platform
does not submit government applications or claim official approval.

## Current status

The workspace was empty when implementation began. This first increment provides:

- Typed business facts, profile, source, rule, and evaluation models.
- A deterministic evaluator that requires confirmed facts and verified sources.
- Scenario comparison that preserves the original profile.
- A draft dossier model and a minimal NiceGUI interface.
- An intentionally empty rule and source catalogue. An empty catalogue is not a
  conclusion that any requirement is inapplicable.

The app must remain unconfigured until the organizer's fictional business
profile, prescribed journey, official material, conditions, and document list
are available. No real regulatory content is guessed.

## Run locally

```powershell
python --version  # Python 3.11 or newer
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py
```

Open the local URL printed by NiceGUI. Run tests with:

```powershell
python -m pytest
```

## Configuration boundary

`data\demo_profile.json`, `data\rules.json`, and `data\sources.json` are
placeholders, not a real journey configuration. Before adding rule entries:

1. Confirm the single prescribed journey and organizer-provided business profile.
2. Register official or organizer-provided source material and verify its
   relevant sections.
3. Define only conditions and documents supported by those sources.
4. Add tests for applicable, inapplicable, conditional, and unresolved cases.

Rule entries use the Pydantic-validated model shape below; these values are
illustrative schema only and do not describe an actual regulation:

```json
{
  "rule_id": "RULE_FROM_SOURCE",
  "requirement_id": "REQ_FROM_SOURCE",
  "description": "Requirement wording supported by the source",
  "conditions": [
    {"field_id": "organizer_field_id", "operator": "eq", "value": "source_value"}
  ],
  "condition_logic": "all",
  "conditional": false,
  "dependencies": [],
  "source_ids": ["SOURCE_FROM_TASK_PACK"],
  "verification_status": "verified"
}
```

Supported operators are `eq`, `ne`, `in`, `not_in`, `gt`, `gte`, `lt`, `lte`,
and `contains`. Set `conditional` only when the verified source describes a
conditional requirement. Source entries must use a matching `source_id`,
descriptive `title`, and `verification_status`; set a source to `verified` only
after a human has checked the cited section. A rule with unverified/missing
sources or unconfirmed facts evaluates as unresolved.

Regulatory outputs remain drafts for human review. They are not official
determinations, legal advice, or government submissions.
