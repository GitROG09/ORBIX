"""Copy the ORBIX rule engine and catalogue into docs/engine for the GitHub Pages demo.

Run after changing any listed file: python tools/sync_pages_engine.py
tests/test_pages_site.py fails if the copies differ from their sources.
"""

import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "docs" / "engine"
COPIED_FILES = (
    "orbix/__init__.py",
    "orbix/catalog.py",
    "orbix/database_safety.py",
    "orbix/domain.py",
    "orbix/dossier.py",
    "orbix/scenario.py",
    "data/rules.json",
    "data/sources.json",
    "data/demo_profile.json",
)
BRIDGE = "orbix_web.py"


def main() -> None:
    for relative in COPIED_FILES:
        target = ENGINE / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    manifest = {"copied_files": list(COPIED_FILES), "bridge": BRIDGE}
    (ENGINE / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Copied {len(COPIED_FILES)} files to {ENGINE}")


if __name__ == "__main__":
    main()
