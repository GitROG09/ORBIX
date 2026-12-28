"""Copy the ORBIX rule engine and catalogue into docs/engine for the GitHub Pages demo.

Run after changing any listed file: python tools/sync_pages_engine.py
tests/test_pages_site.py fails if the copies or form metadata are stale.
"""

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "docs" / "engine"
COPIED_FILES = (
    "orbix/__init__.py",
    "orbix/catalog.py",
    "orbix/database_safety.py",
    "orbix/domain.py",
    "orbix/dossier.py",
    "orbix/fact_extraction.py",
    "orbix/scenario.py",
    "orbix/workflows.py",
    "data/rules.json",
    "data/sources.json",
    "data/demo_profile.json",
)
BRIDGE = "orbix_web.py"
FORM_METADATA = "form_metadata.json"


def static_metadata() -> dict:
    """Form choices and catalogue summary, so the page can render before the engine loads."""
    sys.path[:0] = [str(ENGINE)]
    import orbix_web

    return {
        **json.loads(orbix_web.form_metadata()),
        "catalogue": json.loads(orbix_web.catalogue_summary()),
    }


def main() -> None:
    for relative in COPIED_FILES:
        target = ENGINE / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    manifest = {"copied_files": list(COPIED_FILES), "bridge": BRIDGE}
    (ENGINE / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (ENGINE / FORM_METADATA).write_text(json.dumps(static_metadata(), indent=2) + "\n", encoding="utf-8")
    print(f"Copied {len(COPIED_FILES)} files and wrote {FORM_METADATA} in {ENGINE}")


if __name__ == "__main__":
    main()
