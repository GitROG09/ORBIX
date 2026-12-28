from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4

from orbix.domain import BusinessProfile
from orbix.database_safety import validate_database_path


class ProfileAccessError(PermissionError):
    pass


class ProfileMetadataConflictError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProfileAccess:
    profile_id: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class TabProfileAccess(ProfileAccess):
    session_id: str = field(repr=False)


@dataclass(frozen=True)
class ProfileMetadata:
    profile_id: str
    display_name: str
    status: str
    created_at: str
    updated_at: str


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ProfileFoundation:
    """Offline migration and narrowly scoped profile access; not a UI authentication API."""

    def __init__(self, path: Path) -> None:
        self.path = validate_database_path(path)
        if not self.path.is_file():
            raise FileNotFoundError("The existing database is unavailable.")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(validate_database_path(self.path))
        connection.row_factory = sqlite3.Row
        return connection

    def migrate(self, legacy_profile_id: str) -> str | None:
        """Run offline with all legacy app instances stopped; return the setup code once."""
        if not isinstance(legacy_profile_id, str) or not legacy_profile_id.strip():
            raise ValueError("An existing profile is required.")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            migrated = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version=4"
            ).fetchone()
            if migrated:
                marker = connection.execute(
                    "SELECT legacy_profile_id FROM profile_security_state WHERE id=1"
                ).fetchone()
                if marker is None or marker["legacy_profile_id"] != legacy_profile_id:
                    raise ValueError("The migrated legacy profile does not match.")
                return None
            code = secrets.token_urlsafe(32)
            self._migrate_data(connection, legacy_profile_id, _digest(code))
            return code

    def _migrate_data(
        self, connection: sqlite3.Connection, profile_id: str, claim_hash: str,
    ) -> None:
        rows = connection.execute(
            "SELECT DISTINCT profile_id FROM business_profiles"
        ).fetchall()
        if len(rows) != 1 or rows[0]["profile_id"] != profile_id:
            raise ValueError("Existing profile ownership is ambiguous.")
        if connection.execute(
            "SELECT 1 FROM conversation_sessions WHERE profile_id != ? LIMIT 1", (profile_id,)
        ).fetchone():
            raise ValueError("Conversation ownership is ambiguous.")
        if connection.execute(
            """SELECT 1 FROM conversation_messages m LEFT JOIN conversation_sessions s
               ON s.session_id=m.session_id WHERE s.session_id IS NULL LIMIT 1"""
        ).fetchone():
            raise ValueError("Conversation ownership is ambiguous.")
        for table in ("evidence_documents", "clarification_cases", "draft_records", "scenario_runs"):
            for record in connection.execute(f"SELECT record_json FROM {table}"):
                try:
                    data = json.loads(record["record_json"])
                except (TypeError, json.JSONDecodeError) as error:
                    raise ValueError(f"{table} ownership is ambiguous.") from error
                if not isinstance(data, dict) or data.get("profile_id") != profile_id:
                    raise ValueError(f"{table} ownership is ambiguous.")
        if connection.execute(
            """SELECT 1 FROM audit_events WHERE profile_id != ?
               AND NOT (profile_id='source_catalog' AND event_type='source_review_recorded')
               LIMIT 1""", (profile_id,),
        ).fetchone():
            raise ValueError("Audit ownership is ambiguous.")
        versions = connection.execute(
            """SELECT profile_json, created_at FROM business_profiles
               WHERE profile_id=? ORDER BY profile_version""", (profile_id,),
        ).fetchall()
        for row in versions:
            if BusinessProfile.model_validate_json(row["profile_json"]).profile_id != profile_id:
                raise ValueError("Profile ownership is ambiguous.")
        profile = BusinessProfile.model_validate_json(versions[-1]["profile_json"])
        name = (profile.business_name or "").strip() or "Existing business"
        connection.execute(
            """CREATE TABLE profile_registry (
               profile_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
               status TEXT NOT NULL CHECK(status IN ('active', 'archived')),
               created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
        )
        connection.execute(
            """CREATE TABLE profile_claims (
               profile_id TEXT PRIMARY KEY, code_hash TEXT NOT NULL, claimed_at TEXT)"""
        )
        connection.execute(
            """CREATE TABLE profile_grants (
               profile_id TEXT NOT NULL, token_hash TEXT NOT NULL,
               created_at TEXT NOT NULL, PRIMARY KEY(profile_id, token_hash))"""
        )
        connection.execute(
            """CREATE TABLE profile_security_state (
               id INTEGER PRIMARY KEY CHECK(id=1), legacy_profile_id TEXT NOT NULL)"""
        )
        connection.execute(
            "INSERT INTO profile_registry VALUES (?, ?, 'active', ?, ?)",
            (profile_id, name, versions[0]["created_at"], versions[-1]["created_at"]),
        )
        connection.execute("INSERT INTO profile_claims VALUES (?, ?, NULL)", (profile_id, claim_hash))
        connection.execute("INSERT INTO profile_security_state VALUES (1, ?)", (profile_id,))
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (4, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )

    @staticmethod
    def _authorize(connection: sqlite3.Connection, access: ProfileAccess) -> None:
        if connection.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
            raise ProfileAccessError("Legacy profile access is unavailable.")
        if (
            not isinstance(access, ProfileAccess) or not isinstance(access.token, str)
            or not 1 <= len(access.token) <= 256
        ):
            raise ProfileAccessError("Profile access is unavailable.")
        row = connection.execute(
            """SELECT g.token_hash FROM profile_grants g JOIN profile_registry p
               ON p.profile_id=g.profile_id
               WHERE g.profile_id=? AND p.status='active'""", (access.profile_id,),
        ).fetchall()
        token_hash = _digest(access.token)
        if not any(hmac.compare_digest(item["token_hash"], token_hash) for item in row):
            raise ProfileAccessError("Profile access is unavailable.")

    def claim(self, profile_id: str, code: str) -> ProfileAccess:
        if not isinstance(code, str) or not 1 <= len(code) <= 256:
            raise ProfileAccessError("Profile access is unavailable.")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
                raise ProfileAccessError("Legacy profile access is unavailable.")
            row = connection.execute(
                "SELECT code_hash, claimed_at FROM profile_claims WHERE profile_id=?", (profile_id,)
            ).fetchone()
            if row is None or row["claimed_at"] is not None or not hmac.compare_digest(
                row["code_hash"], _digest(code),
            ):
                raise ProfileAccessError("Profile access is unavailable.")
            token = secrets.token_urlsafe(32)
            now = datetime.now(timezone.utc).isoformat()
            connection.execute("UPDATE profile_claims SET claimed_at=? WHERE profile_id=?", (now, profile_id))
            connection.execute("INSERT INTO profile_grants VALUES (?, ?, ?)", (profile_id, _digest(token), now))
            version = connection.execute(
                "SELECT MAX(profile_version) FROM business_profiles WHERE profile_id=?", (profile_id,)
            ).fetchone()[0]
            if version is None:
                raise ProfileAccessError("Profile access is unavailable.")
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_access_claimed', ?, ?, '{}', ?)""", (profile_id, version, now),
            )
            return ProfileAccess(profile_id, token)

    def create_profile(self, display_name: str) -> ProfileAccess:
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 120:
            raise ValueError("A business display name of at most 120 characters is required.")
        name = display_name.strip()
        profile_id = str(uuid4())
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc).isoformat()
        profile = BusinessProfile(profile_id=profile_id, business_name=name)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
                raise ProfileAccessError("Legacy profile access is unavailable.")
            connection.execute(
                "INSERT INTO profile_registry VALUES (?, ?, 'active', ?, ?)", (profile_id, name, now, now)
            )
            connection.execute("INSERT INTO profile_grants VALUES (?, ?, ?)", (profile_id, _digest(token), now))
            connection.execute(
                "INSERT INTO business_profiles VALUES (?, 1, ?, ?)",
                (profile_id, profile.model_dump_json(), now),
            )
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_initialized', ?, 1, '{}', ?)""", (profile_id, now),
            )
        return ProfileAccess(profile_id, token)

    def get_metadata(self, access: ProfileAccess) -> ProfileMetadata:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            self._authorize(connection, access)
            row = connection.execute(
                "SELECT * FROM profile_registry WHERE profile_id=?", (access.profile_id,)
            ).fetchone()
        return ProfileMetadata(**dict(row))

    def rename_profile(
        self, access: ProfileAccess, display_name: str, *, expected_updated_at: str,
    ) -> ProfileMetadata:
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 120:
            raise ValueError("A business display name of at most 120 characters is required.")
        if not isinstance(expected_updated_at, str) or not expected_updated_at:
            raise ValueError("A current profile update timestamp is required.")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._authorize(connection, access)
            current = connection.execute(
                "SELECT updated_at FROM profile_registry WHERE profile_id=?", (access.profile_id,)
            ).fetchone()
            if current is None or current["updated_at"] != expected_updated_at:
                raise ProfileMetadataConflictError("Profile changed; reload before renaming.")
            previous = datetime.fromisoformat(current["updated_at"])
            now = max(datetime.now(timezone.utc), previous + timedelta(microseconds=1)).isoformat()
            cursor = connection.execute(
                """UPDATE profile_registry SET display_name=?, updated_at=?
                   WHERE profile_id=? AND updated_at=?""",
                (display_name.strip(), now, access.profile_id, expected_updated_at),
            )
            if cursor.rowcount != 1:
                raise ProfileMetadataConflictError("Profile changed; reload before renaming.")
            version = connection.execute(
                "SELECT MAX(profile_version) FROM business_profiles WHERE profile_id=?", (access.profile_id,)
            ).fetchone()[0]
            if version is None:
                raise ProfileAccessError("Profile access is unavailable.")
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_display_name_changed', ?, ?, '{}', ?)""",
                (access.profile_id, version, now),
            )
            row = connection.execute(
                "SELECT * FROM profile_registry WHERE profile_id=?", (access.profile_id,)
            ).fetchone()
        return ProfileMetadata(**dict(row))

    def load_profile(self, access: ProfileAccess) -> BusinessProfile:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            self._authorize(connection, access)
            row = connection.execute(
                """SELECT profile_json FROM business_profiles WHERE profile_id=?
                   ORDER BY profile_version DESC LIMIT 1""", (access.profile_id,),
            ).fetchone()
        if row is None:
            raise ProfileAccessError("Profile access is unavailable.")
        return BusinessProfile.model_validate_json(row["profile_json"])

    def get_evidence_record(self, access: ProfileAccess, evidence_id: str) -> dict:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            self._authorize(connection, access)
            row = connection.execute(
                """SELECT record_json FROM evidence_documents
                   WHERE evidence_id=? AND json_extract(record_json, '$.profile_id')=?""",
                (evidence_id, access.profile_id),
            ).fetchone()
        if row is None:
            raise ProfileAccessError("Evidence is unavailable for this profile.")
        return json.loads(row["record_json"])

    def read_conversation(self, access: ProfileAccess, conversation_access: object) -> dict:
        from orbix.database import ConversationAccess, ProfileRepository

        if (
            not isinstance(access, ProfileAccess)
            or not isinstance(conversation_access, ConversationAccess)
            or conversation_access.profile_id != access.profile_id
        ):
            raise ProfileAccessError("Conversation is unavailable for this profile.")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            self._authorize(connection, access)
            session = ProfileRepository._conversation_session(connection, conversation_access)
            rows = connection.execute(
                """SELECT version, message_id, profile_version, text, interpretation_json, created_at
                   FROM conversation_messages WHERE session_id=? ORDER BY version""",
                (conversation_access.session_id,),
            ).fetchall()
        return {
            "session_id": conversation_access.session_id, "profile_id": access.profile_id,
            "version": session["version"],
            "messages": [
                {"version": row["version"], "message_id": row["message_id"],
                 "profile_version": row["profile_version"], "text": row["text"],
                 "interpretation": json.loads(row["interpretation_json"]),
                 "role": json.loads(row["interpretation_json"]).get("role", "user"),
                 "source_type": json.loads(row["interpretation_json"]).get("source_type", "typed_transcript"),
                 "created_at": row["created_at"]}
                for row in rows
            ],
        }

    def list_audit_events(self, access: ProfileAccess) -> list[dict]:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            self._authorize(connection, access)
            rows = connection.execute(
                """SELECT event_type, profile_id, profile_version, details_json, created_at
                   FROM audit_events WHERE profile_id=? ORDER BY event_id DESC LIMIT 100""",
                (access.profile_id,),
            ).fetchall()
        return [
            {"event_type": row["event_type"], "profile_id": row["profile_id"],
             "profile_version": row["profile_version"], "details": json.loads(row["details_json"]),
             "created_at": row["created_at"]}
            for row in rows
        ]


class TabProfileFoundation(ProfileFoundation):
    """Profile access bound to a server-issued session and an eight-hour grant."""

    @staticmethod
    def _credential_row(connection: sqlite3.Connection, access: ProfileAccess) -> sqlite3.Row:
        if (
            not isinstance(access, TabProfileAccess)
            or not isinstance(access.profile_id, str)
            or not isinstance(access.token, str)
            or not isinstance(access.session_id, str)
            or not 1 <= len(access.token) <= 256
            or not 1 <= len(access.session_id) <= 256
        ):
            raise ProfileAccessError("Profile access is unavailable.")
        if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=8").fetchone():
            raise ProfileAccessError("Grant lineage upgrade is required.")
        row = connection.execute(
            """SELECT * FROM profile_tab_grants WHERE profile_id=? AND session_hash=?""",
            (access.profile_id, _digest(access.session_id)),
        ).fetchone()
        if row is None or not hmac.compare_digest(row["token_hash"], _digest(access.token)):
            raise ProfileAccessError("Profile access is unavailable.")
        return row

    @staticmethod
    def _authorize(connection: sqlite3.Connection, access: ProfileAccess) -> None:
        row = TabProfileFoundation._credential_row(connection, access)
        seen: set[tuple[str, str]] = set()
        now = datetime.now(timezone.utc)
        while row is not None:
            key = (row["profile_id"], row["session_hash"])
            if key in seen:
                raise ProfileAccessError("Profile access is unavailable.")
            seen.add(key)
            profile = connection.execute(
                "SELECT status FROM profile_registry WHERE profile_id=?", (row["profile_id"],),
            ).fetchone()
            if (
                profile is None or profile["status"] != "active" or row["revoked_at"] is not None
                or datetime.fromisoformat(row["expires_at"]) <= now
            ):
                raise ProfileAccessError("Profile access is unavailable.")
            parent_profile, parent_session = row["parent_profile_id"], row["parent_session_hash"]
            if parent_profile is None and parent_session is None:
                return
            if parent_profile is None or parent_session is None:
                raise ProfileAccessError("Profile access is unavailable.")
            row = connection.execute(
                "SELECT * FROM profile_tab_grants WHERE profile_id=? AND session_hash=?",
                (parent_profile, parent_session),
            ).fetchone()
        raise ProfileAccessError("Profile access is unavailable.")

    def create_profile(
        self, display_name: str, *, access: TabProfileAccess | None = None,
        request_id: str | None = None,
    ) -> TabProfileAccess:
        if not isinstance(access, TabProfileAccess):
            raise ProfileAccessError("Creating profiles requires an authorized scoped workflow.")
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 120:
            raise ValueError("A business display name of at most 120 characters is required.")
        try:
            parsed_request = UUID(request_id) if isinstance(request_id, str) else None
            if parsed_request is None or parsed_request.version != 4 or str(parsed_request) != request_id:
                raise ValueError
        except ValueError as error:
            raise ValueError("A UUIDv4 creation request identifier is required.") from error
        name = display_name.strip()
        request_hash = _digest(request_id)
        name_hash = _digest(name)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._authorize(connection, access)
            session_hash = _digest(access.session_id)
            if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=7").fetchone():
                raise ProfileAccessError("Profile creation upgrade is required.")
            existing = connection.execute(
                """SELECT name_hash, created_profile_id FROM profile_creation_requests
                   WHERE creator_profile_id=? AND creator_session_hash=? AND request_hash=?""",
                (access.profile_id, session_hash, request_hash),
            ).fetchone()
            if existing is not None:
                if not hmac.compare_digest(existing["name_hash"], name_hash):
                    raise ValueError("This creation request was used for a different business name.")
                created = self._creation_access(access, request_id, existing["created_profile_id"])
                self._authorize(connection, created)
                return created
            parent = connection.execute(
                "SELECT expires_at FROM profile_tab_grants WHERE profile_id=? AND session_hash=?",
                (access.profile_id, session_hash),
            ).fetchone()
            profile_id = str(uuid4())
            created = self._creation_access(access, request_id, profile_id)
            now = datetime.now(timezone.utc).isoformat()
            profile = BusinessProfile(profile_id=profile_id, business_name=name)
            connection.execute(
                "INSERT INTO profile_registry VALUES (?, ?, 'active', ?, ?)", (profile_id, name, now, now),
            )
            connection.execute(
                "INSERT INTO business_profiles VALUES (?, 1, ?, ?)",
                (profile_id, profile.model_dump_json(), now),
            )
            connection.execute(
                """INSERT INTO profile_tab_grants
                   (profile_id, session_hash, token_hash, created_at, expires_at, revoked_at,
                    parent_profile_id, parent_session_hash)
                   VALUES (?, ?, ?, ?, ?, NULL, ?, ?)""",
                (profile_id, _digest(created.session_id), _digest(created.token), now, parent["expires_at"],
                 access.profile_id, session_hash),
            )
            connection.execute(
                "INSERT INTO profile_creation_requests VALUES (?, ?, ?, ?, ?)",
                (access.profile_id, session_hash, request_hash, name_hash, profile_id),
            )
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_initialized', ?, 1, '{}', ?)""", (profile_id, now),
            )
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_access_granted', ?, 1, '{}', ?)""", (profile_id, now),
            )
        return created

    @staticmethod
    def _creation_access(parent: TabProfileAccess, request_id: str, profile_id: str) -> TabProfileAccess:
        context = f"orbix-profile-creation-v1\0{request_id}\0{profile_id}\0".encode()
        key = parent.token.encode()
        return TabProfileAccess(
            profile_id,
            hmac.new(key, context + b"token", hashlib.sha256).hexdigest(),
            hmac.new(key, context + b"session", hashlib.sha256).hexdigest(),
        )

    def claim(self, profile_id: str, code: str) -> TabProfileAccess:
        if not isinstance(profile_id, str) or not isinstance(code, str) or not 1 <= len(code) <= 256:
            raise ProfileAccessError("Profile access is unavailable.")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=8").fetchone():
                raise ProfileAccessError("Grant lineage upgrade is required.")
            row = connection.execute(
                """SELECT c.code_hash, c.claimed_at FROM profile_claims c
                   JOIN profile_registry p ON p.profile_id=c.profile_id
                   WHERE c.profile_id=? AND p.status='active'""",
                (profile_id,),
            ).fetchone()
            if row is None or row["claimed_at"] is not None or not hmac.compare_digest(
                row["code_hash"], _digest(code),
            ):
                raise ProfileAccessError("Profile access is unavailable.")
            now = datetime.now(timezone.utc)
            token, session_id = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            connection.execute(
                "UPDATE profile_claims SET claimed_at=? WHERE profile_id=?", (now.isoformat(), profile_id)
            )
            connection.execute(
                """INSERT INTO profile_tab_grants
                   (profile_id, session_hash, token_hash, created_at, expires_at, revoked_at)
                   VALUES (?, ?, ?, ?, ?, NULL)""",
                (profile_id, _digest(session_id), _digest(token), now.isoformat(),
                 (now + timedelta(hours=8)).isoformat()),
            )
            version = connection.execute(
                "SELECT MAX(profile_version) FROM business_profiles WHERE profile_id=?", (profile_id,)
            ).fetchone()[0]
            if version is None:
                raise ProfileAccessError("Profile access is unavailable.")
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_access_granted', ?, ?, '{}', ?)""",
                (profile_id, version, now.isoformat()),
            )
        return TabProfileAccess(profile_id, token, session_id)

    def revoke(self, access: TabProfileAccess) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._credential_row(connection, access)
            if row["revoked_at"] is not None:
                return
            connection.execute(
                "UPDATE profile_tab_grants SET revoked_at=? WHERE profile_id=? AND session_hash=?",
                (now, access.profile_id, _digest(access.session_id)),
            )
            version = connection.execute(
                "SELECT MAX(profile_version) FROM business_profiles WHERE profile_id=?", (access.profile_id,)
            ).fetchone()[0]
            if version is None:
                raise ProfileAccessError("Profile access is unavailable.")
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_access_revoked', ?, ?, '{}', ?)""",
                (access.profile_id, version, now),
            )

    def issue_additional_tab(self, access: TabProfileAccess) -> TabProfileAccess:
        now = datetime.now(timezone.utc).isoformat()
        token, session_id = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._authorize(connection, access)
            parent = connection.execute(
                "SELECT expires_at FROM profile_tab_grants WHERE profile_id=? AND session_hash=?",
                (access.profile_id, _digest(access.session_id)),
            ).fetchone()
            connection.execute(
                """INSERT INTO profile_tab_grants
                   (profile_id, session_hash, token_hash, created_at, expires_at, revoked_at,
                    parent_profile_id, parent_session_hash)
                   VALUES (?, ?, ?, ?, ?, NULL, ?, ?)""",
                (access.profile_id, _digest(session_id), _digest(token), now, parent["expires_at"],
                 access.profile_id, _digest(access.session_id)),
            )
            version = connection.execute(
                "SELECT MAX(profile_version) FROM business_profiles WHERE profile_id=?",
                (access.profile_id,),
            ).fetchone()[0]
            if version is None:
                raise ProfileAccessError("Profile access is unavailable.")
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_access_granted', ?, ?, '{}', ?)""",
                (access.profile_id, version, now),
            )
        return TabProfileAccess(access.profile_id, token, session_id)

    def _write_fact(
        self, access: TabProfileAccess, expected_version: int,
        prepare: Callable[[BusinessProfile], tuple[BusinessProfile, str, dict[str, Any]]],
    ) -> BusinessProfile:
        from orbix.database import ProfileRepository, ProfileVersionConflictError

        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A positive profile version is required.")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._authorize(connection, access)
            row = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id=? ORDER BY profile_version DESC LIMIT 1""", (access.profile_id,),
            ).fetchone()
            if row is None:
                raise ProfileAccessError("Profile access is unavailable.")
            if row["profile_version"] != expected_version:
                raise ProfileVersionConflictError(access.profile_id, expected_version, row["profile_version"])
            previous = BusinessProfile.model_validate_json(row["profile_json"])
            updated, event, details = prepare(previous)
            updated = BusinessProfile.model_validate(updated.model_dump())
            if updated.profile_id != access.profile_id:
                raise ProfileAccessError("Profile access is unavailable.")
            ProfileRepository._validate_approximation_transitions(previous, updated)
            ProfileRepository._validate_conflict_transitions(previous, updated, event, details)
            return ProfileRepository._insert_profile_version(
                connection, updated, expected_version + 1, event, details,
                datetime.now(timezone.utc).isoformat(),
            )

    def add_manual_fact(
        self, access: TabProfileAccess, text: str, *, expected_version: int,
    ) -> BusinessProfile:
        from orbix.fact_extraction import parse_typed_transcript
        from orbix.workflows import prepare_transcript_candidate

        if not isinstance(text, str) or not text.strip() or len(text) > 4000 or len(text.splitlines()) != 1:
            raise ValueError("Provide one supported fact.")
        candidates = parse_typed_transcript(text)
        if len(candidates) != 1:
            raise ValueError("Provide one supported fact.")
        candidate = candidates[0].model_copy(update={"source_reference": f"manual-entry:{uuid4()}"})
        return self._write_fact(
            access, expected_version, lambda profile: prepare_transcript_candidate(profile, candidate)
        )

    def review_manual_fact(
        self, access: TabProfileAccess, field_id: str, *, confirm: bool, reviewer: str,
        expected_version: int,
    ) -> BusinessProfile:
        from orbix.workflows import prepare_candidate_review

        def prepare(profile: BusinessProfile) -> tuple[BusinessProfile, str, dict[str, Any]]:
            fact = profile.facts.get(field_id)
            if (
                fact is None or fact.source_type != "typed_transcript"
                or not isinstance(fact.source_reference, str)
                or not fact.source_reference.startswith("manual-entry:")
            ):
                raise ValueError("This fact requires its original review workflow.")
            return prepare_candidate_review(profile, field_id, reviewer=reviewer, confirm=confirm)

        return self._write_fact(access, expected_version, prepare)

    def resolve_manual_fact_conflict(
        self, access: TabProfileAccess, field_id: str, *, choose_candidate: bool,
        reviewer: str, expected_version: int,
    ) -> BusinessProfile:
        from orbix.workflows import resolve_transcript_conflict

        def prepare(profile: BusinessProfile) -> tuple[BusinessProfile, str, dict[str, Any]]:
            fact = profile.facts.get(field_id)
            candidate = fact.pending_transcript if fact else None
            if (
                candidate is None or candidate.source_type != "typed_transcript"
                or not isinstance(candidate.source_reference, str)
                or not candidate.source_reference.startswith("manual-entry:")
            ):
                raise ValueError("This conflict requires its original review workflow.")
            return resolve_transcript_conflict(
                profile, field_id, choose_candidate=choose_candidate, reviewer=reviewer,
            )

        return self._write_fact(access, expected_version, prepare)
