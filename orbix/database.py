import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orbix.domain import BusinessProfile


class ProfileRepository:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(__file__).resolve().parent.parent / "data" / "orbix.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS business_profiles (
                    profile_id TEXT NOT NULL,
                    profile_version INTEGER NOT NULL,
                    profile_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, profile_version)
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    profile_version INTEGER NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def load_latest(self, profile_id: str) -> BusinessProfile | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT profile_json FROM business_profiles
                WHERE profile_id = ?
                ORDER BY profile_version DESC LIMIT 1
                """,
                (profile_id,),
            ).fetchone()
        return BusinessProfile.model_validate_json(row["profile_json"]) if row else None

    def load_or_create(self, initial: BusinessProfile) -> BusinessProfile:
        profile = self.load_latest(initial.profile_id)
        if profile is not None:
            return profile
        return self.save(initial, "profile_initialized", {"source": "demo_profile"})

    def save(
        self,
        profile: BusinessProfile,
        event_type: str,
        details: dict[str, Any],
    ) -> BusinessProfile:
        latest = self.load_latest(profile.profile_id)
        versioned = profile.model_copy(
            update={"profile_version": latest.profile_version + 1 if latest else 1},
            deep=True,
        )
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO business_profiles
                    (profile_id, profile_version, profile_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    versioned.profile_id,
                    versioned.profile_version,
                    versioned.model_dump_json(),
                    timestamp,
                ),
            )
            connection.execute(
                """
                INSERT INTO audit_events
                    (event_type, profile_id, profile_version, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    versioned.profile_id,
                    versioned.profile_version,
                    json.dumps(details, ensure_ascii=True),
                    timestamp,
                ),
            )
        return versioned

    def record_event(
        self,
        event_type: str,
        profile_id: str,
        profile_version: int,
        details: dict[str, Any],
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO audit_events
                    (event_type, profile_id, profile_version, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    profile_id,
                    profile_version,
                    json.dumps(details, ensure_ascii=True),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT event_type, profile_id, profile_version, details_json, created_at
                FROM audit_events ORDER BY event_id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "event_type": row["event_type"],
                "profile_id": row["profile_id"],
                "profile_version": row["profile_version"],
                "details": json.loads(row["details_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]
