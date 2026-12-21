import json
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from orbix.domain import BusinessProfile, RegulatoryRule, SourceReference

T = TypeVar("T", bound=BaseModel)
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _load_models(path: Path, model: type[T]) -> list[T]:
    with path.open(encoding="utf-8") as file:
        records = json.load(file)
    if not isinstance(records, list):
        raise ValueError(f"{path.name} must contain a JSON list.")
    return [model.model_validate(record) for record in records]


def load_catalog() -> tuple[list[RegulatoryRule], list[SourceReference]]:
    return (
        _load_models(DATA_DIR / "rules.json", RegulatoryRule),
        _load_models(DATA_DIR / "sources.json", SourceReference),
    )


def load_demo_profile() -> BusinessProfile:
    path = DATA_DIR / "demo_profile.json"
    with path.open(encoding="utf-8") as file:
        return BusinessProfile.model_validate(json.load(file))
