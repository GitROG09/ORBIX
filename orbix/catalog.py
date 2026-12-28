import json
import os
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from orbix.domain import BusinessProfile, RegulatoryRule, SourceReference
from orbix.database_safety import DatabaseIsolationError, test_mode_enabled, validate_database_path

T = TypeVar("T", bound=BaseModel)
DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def get_config_dir() -> Path:
    return Path(os.environ.get("ORBIX_CONFIG_DIR", DEFAULT_DATA_DIR)).expanduser().resolve()


def get_data_dir() -> Path:
    value = os.environ.get("ORBIX_DATA_DIR")
    if test_mode_enabled() and not value:
        raise DatabaseIsolationError("An explicit disposable data directory is required.")
    directory = Path(value or DEFAULT_DATA_DIR).expanduser()
    if test_mode_enabled():
        return validate_database_path(directory / "orbix.sqlite3").parent
    return directory.resolve()


def _load_models(path: Path, model: type[T]) -> list[T]:
    with path.open(encoding="utf-8") as file:
        records = json.load(file)
    if not isinstance(records, list):
        raise ValueError(f"{path.name} must contain a JSON list.")
    return [model.model_validate(record) for record in records]


def load_catalog() -> tuple[list[RegulatoryRule], list[SourceReference]]:
    return (
        _load_models(get_config_dir() / "rules.json", RegulatoryRule),
        _load_models(get_config_dir() / "sources.json", SourceReference),
    )


def load_demo_profile() -> BusinessProfile:
    path = get_config_dir() / "demo_profile.json"
    with path.open(encoding="utf-8") as file:
        return BusinessProfile.model_validate(json.load(file))


def apply_source_overrides(
    sources: list[SourceReference],
    overrides: dict[str, dict[str, object]],
) -> list[SourceReference]:
    review_fields = {
        "verification_status",
        "verification_date",
        "relevant_section",
        "content_hash",
        "verification_notes",
    }
    return [
        SourceReference.model_validate(
            {
                **source.model_dump(mode="json"),
                **{
                    key: value
                    for key, value in overrides.get(source.source_id, {}).items()
                    if key in review_fields
                },
            }
        )
        for source in sources
    ]
