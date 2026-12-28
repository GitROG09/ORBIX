import json
import hashlib
import hmac
import re
import secrets
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, ContextManager
from uuid import UUID, uuid4

from orbix.catalog import get_data_dir, load_catalog
from orbix.domain import (
    BusinessFact, BusinessProfile, CONVERSATION_SOURCE_TYPES, FactStatus, PendingCorrection, PendingCorrectionIntent, SourceKind,
    SourceVerificationStatus, TRANSCRIPT_SOURCE_TYPES,
)
from orbix.profile_store import ProfileAccessError, TabProfileAccess, TabProfileFoundation
from orbix.database_safety import validate_database_path


class ConversationAccessError(PermissionError):
    pass


class ConversationConsentRequired(ValueError):
    pass


class ConversationVersionConflictError(RuntimeError):
    pass


class UnresolvedFactConflictError(ValueError):
    pass


@dataclass(frozen=True)
class ConversationAccess:
    session_id: str
    profile_id: str
    owner_id: str
    token: str = field(repr=False)


class ProfileVersionConflictError(RuntimeError):
    def __init__(
        self,
        profile_id: str,
        expected_version: int,
        actual_version: int | None,
    ) -> None:
        self.profile_id = profile_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Profile '{profile_id}' version conflict: expected version "
            f"{expected_version}, latest persisted version is {actual_version}. "
            "Reload the latest profile before saving."
        )


def _find_pending_correction(
    fact: BusinessFact, value: Any, qualifier: str | None, *,
    session_id: str | None = None, source_type: str | None = None,
    original_utterance: str | None = None, correction_utterance: str | None = None,
) -> PendingCorrection | None:
    return next((
        item for item in fact.pending_corrections
        if item.value == value and item.qualifier == qualifier and (
            value is not None or (
                correction_utterance is not None
                and item.session_id == session_id and item.source_type == source_type
                and item.original_utterance == original_utterance
                and item.correction_utterance == correction_utterance
            )
        )
    ), None)


def _validate_checklist_ids(identifiers: list[Any]) -> None:
    if not identifiers:
        return
    rules, _ = load_catalog()
    valid_ids = {item.evidence_id for rule in rules for item in rule.evidence_requirements}
    if any(not isinstance(identifier, str) or identifier not in valid_ids for identifier in identifiers):
        raise ValueError("A valid catalogue checklist identifier is required.")


class ProfileRepository:
    def __init__(self, path: Path | None = None, *, profile_access: TabProfileAccess | None = None) -> None:
        self.path = validate_database_path(path if path is not None else get_data_dir() / "orbix.sqlite3")
        self._profile_access = profile_access
        if profile_access is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()
        else:
            if path is None or not self.path.is_file():
                raise FileNotFoundError("The existing scoped database is unavailable.")
            with self._authorized_transaction():
                pass

    @contextmanager
    def _authorized_transaction(
        self, profile_id: str | None = None, *, write: bool = False,
        require_conversation: bool = False, conversation: ConversationAccess | None = None,
        commit_guard: Callable[[], ContextManager[None]] | None = None,
        no_wait: bool = False,
    ) -> Generator[sqlite3.Connection, None, None]:
        if self._profile_access is None:
            connection = self._connect()
        else:
            connection = sqlite3.connect(validate_database_path(self.path))
            connection.row_factory = sqlite3.Row
        with closing(connection):
            if no_wait:
                connection.execute("PRAGMA busy_timeout=0")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with commit_guard() if commit_guard else nullcontext(), connection:
                if self._profile_access is not None:
                    TabProfileFoundation._authorize(connection, self._profile_access)
                    if profile_id is not None and profile_id != self._profile_access.profile_id:
                        raise ProfileAccessError("Profile access is unavailable.")
                    if require_conversation and conversation is None:
                        raise ConversationAccessError("Conversation access is required.")
                    if conversation is not None and conversation.profile_id != self._profile_access.profile_id:
                        raise ProfileAccessError("Conversation is unavailable for this profile.")
                yield connection

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(validate_database_path(self.path))
        connection.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('profile_security_state', 'schema_migrations')"
                )
            }
            if "profile_security_state" in tables or (
                "schema_migrations" in tables
                and connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version=4"
                ).fetchone()
            ):
                raise ProfileAccessError(
                    "This database requires scoped profile access; legacy repository access is disabled."
                )
        except (sqlite3.Error, ProfileAccessError):
            connection.close()
            raise
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            schema = """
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
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS evidence_documents (
                    evidence_id TEXT PRIMARY KEY,
                    storage_key TEXT NOT NULL,
                    sha256 TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_catalog_records (
                    source_id TEXT PRIMARY KEY,
                    source_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_reviews (
                    source_id TEXT PRIMARY KEY,
                    review_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_review_history (
                    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    review_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS clarification_cases (
                    case_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS draft_records (
                    draft_id TEXT PRIMARY KEY,
                    draft_type TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scenario_runs (
                    simulation_id TEXT PRIMARY KEY,
                    record_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS provider_metrics (
                    metric_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    operation TEXT NOT NULL,
                    duration_ms REAL NOT NULL,
                    success INTEGER NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_sessions (
                    session_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    consent_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    session_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    message_id TEXT NOT NULL UNIQUE,
                    profile_version INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    interpretation_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (session_id, version)
                );
                CREATE INDEX IF NOT EXISTS idx_audit_profile
                    ON audit_events(profile_id, event_id DESC);
                CREATE INDEX IF NOT EXISTS idx_evidence_status
                    ON evidence_documents(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_cases_status
                    ON clarification_cases(status, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_metrics_operation
                    ON provider_metrics(operation, created_at DESC);
                INSERT INTO schema_migrations(version, applied_at)
                    SELECT pending.version, CURRENT_TIMESTAMP
                    FROM (SELECT 1 AS version UNION ALL SELECT 2 UNION ALL SELECT 3) AS pending
                    WHERE NOT EXISTS (
                        SELECT 1 FROM schema_migrations
                        WHERE schema_migrations.version = pending.version
                    );
                """
            # executescript commits pending transactions; execute each DDL statement instead.
            statement = ""
            for line in schema.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    connection.execute(statement)
                    statement = ""
            if statement.strip():
                raise ValueError("Incomplete database schema statement.")

    @staticmethod
    def _conversation_session(
        connection: sqlite3.Connection, access: ConversationAccess
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM conversation_sessions WHERE session_id = ?", (access.session_id,)
        ).fetchone()
        token_hash = hashlib.sha256(access.token.encode("utf-8")).hexdigest()
        if (
            row is None
            or row["owner_id"] != access.owner_id
            or row["profile_id"] != access.profile_id
            or not hmac.compare_digest(row["token_hash"], token_hash)
        ):
            raise ConversationAccessError("Conversation is unavailable for this session.")
        return row

    @classmethod
    def _authorize_conversation_review(
        cls, connection: sqlite3.Connection, access: ConversationAccess,
        expected_version: int | None, profile_id: str,
    ) -> None:
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("A valid conversation version is required.")
        session = cls._conversation_session(connection, access)
        if access.profile_id != profile_id:
            raise ConversationAccessError("Conversation is unavailable for this profile.")
        if session["version"] != expected_version:
            raise ConversationVersionConflictError("Conversation changed; reload before review.")

    @staticmethod
    def _conversation_audit(
        connection: sqlite3.Connection, access: ConversationAccess, event: str,
        details: dict[str, Any], timestamp: str,
    ) -> None:
        profile = connection.execute(
            "SELECT MAX(profile_version) AS version FROM business_profiles WHERE profile_id = ?",
            (access.profile_id,),
        ).fetchone()
        if profile["version"] is None:
            raise ValueError("The conversation profile no longer exists.")
        connection.execute(
            """INSERT INTO audit_events
               (event_type, profile_id, profile_version, details_json, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (event, access.profile_id, profile["version"], json.dumps(details), timestamp),
        )

    def create_conversation(
        self, profile_id: str, owner_id: str, *, consent: bool
    ) -> ConversationAccess:
        if consent is not True:
            raise ConversationConsentRequired("Explicit consent is required to store conversation content.")
        if (
            not profile_id.strip() or not owner_id.strip()
            or len(profile_id) > 200 or len(owner_id) > 200
        ):
            raise ValueError("A profile and owner are required.")
        access = ConversationAccess(str(uuid4()), profile_id, owner_id, secrets.token_urlsafe(32))
        token_hash = hashlib.sha256(access.token.encode("utf-8")).hexdigest()
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._authorized_transaction(profile_id, write=True) as connection:
            self._conversation_audit(
                connection, access, "conversation_created",
                {"session_id": access.session_id}, timestamp,
            )
            connection.execute(
                """INSERT INTO conversation_sessions
                   (session_id, profile_id, owner_id, token_hash, version, consent_at, created_at)
                   VALUES (?, ?, ?, ?, 0, ?, ?)""",
                (access.session_id, profile_id, owner_id, token_hash, timestamp, timestamp),
            )
        return access

    def conversation_message_session(self, profile_id: str, message_id: str) -> str | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT s.session_id FROM conversation_messages m
                   JOIN conversation_sessions s ON s.session_id = m.session_id
                   WHERE s.profile_id = ? AND m.message_id = ?""",
                (profile_id, message_id),
            ).fetchone()
        return row["session_id"] if row else None

    def read_conversation(self, access: ConversationAccess) -> dict[str, Any]:
        with self._authorized_transaction(access.profile_id, conversation=access) as connection:
            session = self._conversation_session(connection, access)
            rows = connection.execute(
                """SELECT version, message_id, profile_version, text, interpretation_json, created_at
                   FROM conversation_messages WHERE session_id = ? ORDER BY version""",
                (access.session_id,),
            ).fetchall()
        return {
            "session_id": access.session_id,
            "profile_id": access.profile_id,
            "version": session["version"],
            "messages": [
                {"version": row["version"], "message_id": row["message_id"],
                 "profile_version": row["profile_version"],
                 "text": row["text"], "interpretation": json.loads(row["interpretation_json"]),
                 "role": json.loads(row["interpretation_json"]).get("role", "user"),
                 "source_type": json.loads(row["interpretation_json"]).get("source_type", "typed_transcript"),
                 "created_at": row["created_at"]}
                for row in rows
            ],
        }

    @staticmethod
    def _pending_turnover_question(
        connection: sqlite3.Connection, session_id: str, version: int, depth: int = 0,
    ) -> bool:
        if version < 1 or depth >= 10:
            return False
        row = connection.execute(
            "SELECT text, interpretation_json FROM conversation_messages WHERE session_id=? AND version=?",
            (session_id, version),
        ).fetchone()
        if row is None:
            return False
        record = json.loads(row["interpretation_json"])
        if record.get("role") == "assistant":
            return ProfileRepository._pending_turnover_question(connection, session_id, version - 1, depth)
        if record.get("dialogue", {}).get("pending_field") != "annual_turnover":
            return False
        from orbix.fact_extraction import parse_conversational_transcript

        prior_pending = ProfileRepository._pending_turnover_question(
            connection, session_id, version - 1, depth + 1,
        )
        try:
            parsed = parse_conversational_transcript(
                row["text"], pending_field="annual_turnover" if prior_pending else None,
                allow_partial_conflicts=True,
            )
        except ValueError:
            return False
        if not parsed.facts:
            return prior_pending
        turnover = next((fact for fact in parsed.facts if fact.field_id == "annual_turnover"), None)
        return turnover is None or turnover.value_qualifier == "approximate"

    @staticmethod
    def _pending_constitution_question(
        connection: sqlite3.Connection, session_id: str, version: int, depth: int = 0,
    ) -> bool:
        if version < 1 or depth >= 10:
            return False
        row = connection.execute(
            "SELECT text, interpretation_json FROM conversation_messages WHERE session_id=? AND version=?",
            (session_id, version),
        ).fetchone()
        if row is None:
            return False
        record = json.loads(row["interpretation_json"])
        if record.get("role") == "assistant":
            return ProfileRepository._pending_constitution_question(connection, session_id, version - 1, depth)
        if record.get("dialogue", {}).get("pending_field") != "business_constitution":
            return False
        from orbix.fact_extraction import parse_conversational_transcript

        try:
            facts = parse_conversational_transcript(
                row["text"], pending_field="annual_turnover" if
                ProfileRepository._pending_turnover_question(connection, session_id, version - 1)
                else None,
                allow_partial_conflicts=True,
            ).facts
        except ValueError:
            return False
        if not facts:
            return ProfileRepository._pending_constitution_question(
                connection, session_id, version - 1, depth + 1,
            )
        return any(f.field_id == "annual_turnover" and f.value_qualifier != "approximate" for f in facts)

    def conversation_pending_field(self, access: ConversationAccess, expected_version: int) -> str | None:
        with self._authorized_transaction(access.profile_id, conversation=access) as connection:
            session = self._conversation_session(connection, access)
            if session["version"] != expected_version:
                raise ConversationVersionConflictError("Conversation changed; reload before continuing.")
            if self._pending_turnover_question(connection, access.session_id, expected_version):
                return "annual_turnover"
            if self._pending_constitution_question(connection, access.session_id, expected_version):
                return "business_constitution"
        return None

    def append_conversation_message(
        self, access: ConversationAccess, expected_version: int, text: str,
        interpretation: dict[str, Any], *, turnover_correction: dict[str, Any] | None = None,
        correction_field: str | None = None,
        expected_profile_version: int | None = None, source_type: str = "typed_transcript",
        original_recognized_text: str | None = None,
        retry_of: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(source_type, str) or source_type not in CONVERSATION_SOURCE_TYPES:
            raise ValueError("Invalid conversation input source.")
        if original_recognized_text is not None and (
            source_type in {"typed_transcript", "quick_reply"} or not isinstance(original_recognized_text, str)
            or not original_recognized_text.strip() or len(original_recognized_text) > 4000
        ):
            raise ValueError("Invalid original speech transcript.")
        interpretation = {
            **interpretation, "source_type": source_type,
            "original_recognized_text": original_recognized_text,
        }
        interpretation.pop("retry_of", None)
        interpretation.pop("existing_correction", None)
        interpretation.pop("existing_correction_id", None)
        interpretation.pop("role", None)
        if retry_of is not None and (not isinstance(retry_of, str) or not retry_of):
            raise ValueError("A valid retry message is required.")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("A non-empty message of at most 4000 characters is required.")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("A non-negative conversation version is required.")
        if turnover_correction is not None and correction_field is not None:
            raise ValueError("A correction must have one target field.")
        from orbix.fact_extraction import (
            correction_target_fields, correction_target_reply, has_correction, has_vague_correction_reference,
        )

        mentioned_fields = correction_target_fields(text)
        if has_correction(text) and len(mentioned_fields) == 1 \
                and turnover_correction is None and correction_field is None:
            target = next(iter(mentioned_fields))
            if target == "annual_turnover":
                from orbix.providers import parse_turnover_correction

                turnover_correction = {"force": True}
                try:
                    candidates = parse_turnover_correction(text)
                except ValueError:
                    candidates = []
                if candidates:
                    turnover_correction.update({
                        "value": candidates[0].value,
                        "qualifier": candidates[0].value_qualifier or "exact",
                    })
            else:
                correction_field = target
        if turnover_correction is not None and mentioned_fields and mentioned_fields != {"annual_turnover"}:
            raise ValueError("The correction target does not match annual turnover.")
        if correction_field is not None and (
            correction_field == "annual_turnover" or not has_correction(text)
            or mentioned_fields != {correction_field}
        ):
            raise ValueError("The correction target must be explicitly identified in the message.")
        message_id = str(uuid4())
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._authorized_transaction(access.profile_id, write=True, conversation=access) as connection:
            session = self._conversation_session(connection, access)
            if expected_version != session["version"]:
                raise ConversationVersionConflictError("Conversation changed; reload before adding a message.")
            if retry_of is not None:
                previous = connection.execute(
                    "SELECT text, interpretation_json FROM conversation_messages WHERE session_id=? AND message_id=?",
                    (access.session_id, retry_of),
                ).fetchone()
                original_record = json.loads(previous["interpretation_json"]) if previous else {}
                if (
                    previous is None or previous["text"] != text or not original_record.get("error")
                    or original_record.get("retry_of")
                    or original_record.get("source_type", "typed_transcript") != source_type
                    or original_record.get("original_recognized_text") != original_recognized_text
                ):
                    raise ValueError("Retry requires the original failed message and its input source.")
                rows = connection.execute(
                    "SELECT interpretation_json FROM conversation_messages WHERE session_id=?",
                    (access.session_id,),
                ).fetchall()
                if any(
                    record.get("retry_of") == retry_of and record.get("ok")
                    for row in rows if (record := json.loads(row["interpretation_json"]))
                ):
                    raise ValueError("This retry already succeeded.")
                interpretation["retry_of"] = retry_of
            retrying_correction = retry_of is not None and has_correction(text)
            if retry_of is None and turnover_correction is not None and has_correction(text) and not mentioned_fields:
                if has_vague_correction_reference(text):
                    raise ValueError("Identify the target field before recording a correction.")
                previous = connection.execute(
                    """SELECT version, text, interpretation_json FROM conversation_messages
                       WHERE session_id=? AND version<=?
                       AND COALESCE(json_extract(interpretation_json, '$.role'), 'user') != 'assistant'
                       ORDER BY version DESC LIMIT 1""",
                    (access.session_id, expected_version),
                ).fetchone()
                record = json.loads(previous["interpretation_json"]) if previous else {}
                interpretation_record = record.get("interpretation") or {}
                candidates = interpretation_record.get("candidates", [])
                if (
                    not record.get("ok") or len(candidates) != 1
                    or candidates[0].get("field_id") != "annual_turnover"
                ):
                    raise ValueError("Identify the target field before recording a correction.")
                from orbix.fact_extraction import parse_conversational_transcript
                from orbix.providers import parse_turnover_correction

                try:
                    previous_facts = (
                        parse_turnover_correction(previous["text"])
                        if has_correction(previous["text"]) else parse_conversational_transcript(
                            previous["text"], pending_field="annual_turnover"
                            if self._pending_turnover_question(
                                connection, access.session_id, previous["version"] - 1,
                            ) else None,
                            allow_partial_conflicts=True,
                        ).facts
                    )
                except ValueError as error:
                    raise ValueError("The previous correction target cannot be validated.") from error
                if not any(
                    item.field_id == "annual_turnover"
                    and item.value == candidates[0].get("value")
                    and (item.value_qualifier or "exact") == candidates[0].get("qualifier")
                    for item in previous_facts
                ):
                    raise ValueError("The previous correction target cannot be validated.")
            version = expected_version + 1
            profile_version = connection.execute(
                "SELECT MAX(profile_version) AS version FROM business_profiles WHERE profile_id = ?",
                (access.profile_id,),
            ).fetchone()["version"]
            if profile_version is None:
                raise ValueError("The conversation profile no longer exists.")
            if expected_profile_version is not None and expected_profile_version != profile_version:
                raise ProfileVersionConflictError(access.profile_id, expected_profile_version, profile_version)
            if retrying_correction:
                current = connection.execute(
                    "SELECT profile_json FROM business_profiles WHERE profile_id=? AND profile_version=?",
                    (access.profile_id, profile_version),
                ).fetchone()
                current_profile = BusinessProfile.model_validate_json(current["profile_json"])
                if not (
                    any(intent.message_id == retry_of for intent in current_profile.pending_correction_intents)
                    or any(
                        correction.message_id == retry_of and correction.session_id == access.session_id
                        for fact in current_profile.facts.values() for correction in fact.pending_corrections
                    )
                ):
                    raise ValueError("The original correction is no longer pending; start a new message.")
            if turnover_correction is not None and (not retrying_correction or interpretation.get("ok")):
                correction_value = turnover_correction.get("value")
                correction_qualifier = turnover_correction.get("qualifier")
                from orbix.fact_extraction import analyze_turnover_correction

                analyzed = analyze_turnover_correction(text)
                if correction_value is not None or correction_qualifier is not None:
                    from orbix.fact_extraction import has_correction, parse_conversational_transcript
                    from orbix.providers import parse_turnover_correction

                    parsed = (parse_turnover_correction(text) if has_correction(text)
                              else parse_conversational_transcript(
                                  text, pending_field="annual_turnover" if
                                  self._pending_turnover_question(connection, access.session_id, expected_version)
                                  else None,
                                  allow_partial_conflicts=True,
                              ).facts)
                    if not any(
                        item.field_id == "annual_turnover" and item.value == correction_value
                        and (item.value_qualifier or "exact") == correction_qualifier
                        for item in parsed
                    ):
                        raise ValueError("The correction does not match the original message.")
                row = connection.execute(
                    """SELECT profile_json FROM business_profiles
                       WHERE profile_id = ? AND profile_version = ?""",
                    (access.profile_id, profile_version),
                ).fetchone()
                profile = BusinessProfile.model_validate_json(row["profile_json"])
                fact = profile.facts.get("annual_turnover")
                if (
                    fact and fact.status is FactStatus.REJECTED
                    and not (fact.pending_corrections or fact.pending_transcript
                             or fact.pending_evidence or fact.contradicts)
                    and not has_correction(text) and turnover_correction.get("force") is not True
                ):
                    fact = None
                if fact is None and (has_correction(text) or turnover_correction.get("force") is True):
                    fact = BusinessFact(field_id="annual_turnover")
                changed_value = (
                    turnover_correction.get("value") is not None
                    and (turnover_correction["value"] != fact.value
                         or turnover_correction.get("qualifier") != (fact.value_qualifier or "exact"))
                ) if fact else False
                if (fact and (has_correction(text) or turnover_correction.get("force") is True
                              or (fact.value is not None and changed_value))):
                    duplicate = (
                        _find_pending_correction(
                                fact, correction_value, correction_qualifier, session_id=access.session_id,
                                source_type=source_type,
                                original_utterance=analyzed.original_utterance if analyzed else None,
                                correction_utterance=analyzed.correction_utterance if analyzed else text,
                        ) if interpretation.get("ok") and retry_of is None else None
                    )
                    if duplicate:
                        interpretation["existing_correction"] = True
                        interpretation["existing_correction_id"] = duplicate.message_id
                        interpretation["dialogue"] = {
                            "pending_field": None,
                            "response_text": "This correction already needs review. Review the existing correction.",
                        }
                    else:
                        notice = PendingCorrection(
                            field_id="annual_turnover",
                            session_id=access.session_id, message_id=message_id,
                            original_utterance=analyzed.original_utterance if analyzed else None,
                            correction_utterance=analyzed.correction_utterance if analyzed else text,
                            value=correction_value, qualifier=correction_qualifier,
                            source_type=source_type,
                        )
                        blocked = fact.model_copy(update={
                            "pending_corrections": [
                                *(item for item in fact.pending_corrections if item.message_id != retry_of),
                                notice,
                            ],
                        })
                        updated = BusinessProfile.model_validate(profile.model_copy(update={
                            "facts": {**profile.facts, "annual_turnover": blocked},
                        }).model_dump())
                        self._insert_profile_version(
                            connection, updated, profile_version + 1, "turnover_correction_pending",
                            {"field_id": "annual_turnover", "session_id": access.session_id,
                             "message_id": message_id}, timestamp,
                        )
                        profile_version += 1
                elif fact is None and correction_value is not None:
                    from orbix.workflows import prepare_transcript_candidate

                    candidate_fact = next(
                        item for item in parsed
                        if item.field_id == "annual_turnover" and item.value == correction_value
                        and (item.value_qualifier or "exact") == correction_qualifier
                    ).model_copy(update={
                        "source_reference": message_id, "source_utterance": text, "source_type": source_type,
                    })
                    updated, event_type, details = prepare_transcript_candidate(profile, candidate_fact)
                    self._insert_profile_version(
                        connection, updated, profile_version + 1, event_type, details, timestamp,
                    )
                    profile_version += 1
            elif correction_field is not None and (not retrying_correction or interpretation.get("ok")):
                from orbix.fact_extraction import parse_constitution_correction

                row = connection.execute(
                    """SELECT profile_json FROM business_profiles
                       WHERE profile_id = ? AND profile_version = ?""",
                    (access.profile_id, profile_version),
                ).fetchone()
                profile = BusinessProfile.model_validate_json(row["profile_json"])
                fact = profile.facts.get(correction_field) or BusinessFact(
                    field_id=correction_field, status=FactStatus.MISSING,
                )
                value = (
                    parse_constitution_correction(text)
                    if correction_field == "business_constitution" else None
                )
                duplicate = (
                    _find_pending_correction(
                            fact, value, None, session_id=access.session_id, source_type=source_type,
                            correction_utterance=text,
                    ) if interpretation.get("ok") and retry_of is None else None
                )
                if duplicate:
                    interpretation["existing_correction"] = True
                    interpretation["existing_correction_id"] = duplicate.message_id
                    interpretation["dialogue"] = {
                        "pending_field": None,
                        "response_text": "This correction already needs review. Review the existing correction.",
                    }
                else:
                    notice = PendingCorrection(
                        field_id=correction_field, session_id=access.session_id,
                        message_id=message_id, value=value, source_type=source_type,
                        correction_utterance=text,
                    )
                    blocked = fact.model_copy(update={
                        "pending_corrections": [
                            *(item for item in fact.pending_corrections if item.message_id != retry_of),
                            notice,
                        ],
                    })
                    updated = BusinessProfile.model_validate(profile.model_copy(update={
                        "facts": {**profile.facts, correction_field: blocked},
                    }).model_dump())
                    self._insert_profile_version(
                        connection, updated, profile_version + 1, "fact_correction_pending",
                        {"field_id": correction_field, "session_id": access.session_id,
                         "message_id": message_id}, timestamp,
                    )
                    profile_version += 1
            row = connection.execute(
                "SELECT profile_json FROM business_profiles WHERE profile_id = ? AND profile_version = ?",
                (access.profile_id, profile_version),
            ).fetchone()
            profile = BusinessProfile.model_validate_json(row["profile_json"])
            own_intents = [
                intent for intent in profile.pending_correction_intents if intent.owner_id == access.owner_id
            ]
            cancelling = bool(re.fullmatch(
                r"\s*(?:please\s+)?cancel\s+(?:the\s+|my\s+)?correction\s*[.!]?\s*",
                text, re.I,
            ))
            target_reply = (
                correction_target_reply(text) if not has_correction(text)
                else next(iter(mentioned_fields)) if len(mentioned_fields) == 1
                else None
            ) if own_intents else None
            if not retrying_correction and own_intents and (cancelling or target_reply):
                facts = dict(profile.facts)
                selected_intent = next(
                    (intent for intent in reversed(own_intents) if intent.session_id == access.session_id),
                    own_intents[-1],
                )
                if target_reply:
                    fact = facts.get(target_reply) or BusinessFact(field_id=target_reply)
                    original = connection.execute(
                        "SELECT interpretation_json FROM conversation_messages WHERE session_id=? AND message_id=?",
                        (selected_intent.session_id, selected_intent.message_id),
                    ).fetchone()
                    original_source = (
                        json.loads(original["interpretation_json"]).get("source_type", "typed_transcript")
                        if original else "typed_transcript"
                    )
                    notice = PendingCorrection(
                        field_id=target_reply, session_id=selected_intent.session_id,
                        message_id=selected_intent.message_id, source_type=original_source,
                    )
                    facts[target_reply] = fact.model_copy(update={
                        "pending_corrections": [*fact.pending_corrections, notice],
                    })
                profile = BusinessProfile.model_validate(profile.model_copy(update={
                    "facts": facts,
                    "pending_correction_intents": [
                        intent for intent in profile.pending_correction_intents
                        if intent.message_id != selected_intent.message_id
                    ],
                }).model_dump())
                self._insert_profile_version(
                    connection, profile, profile_version + 1,
                    "correction_intent_identified" if target_reply else "correction_intent_cancelled",
                    {"session_id": access.session_id, "field_id": target_reply,
                     "intent_message_id": selected_intent.message_id}, timestamp,
                )
                profile_version += 1
            elif not retrying_correction and has_correction(text) and turnover_correction is None and correction_field is None:
                profile = BusinessProfile.model_validate(profile.model_copy(update={
                    "pending_correction_intents": [
                        *profile.pending_correction_intents,
                        PendingCorrectionIntent(
                            session_id=access.session_id, message_id=message_id, owner_id=access.owner_id,
                        ),
                    ],
                }).model_dump())
                self._insert_profile_version(
                    connection, profile, profile_version + 1, "correction_intent_pending",
                    {"session_id": access.session_id, "message_id": message_id}, timestamp,
                )
                profile_version += 1
            if not has_correction(text):
                from orbix.fact_extraction import parse_conversational_transcript

                context_field = (
                    "annual_turnover"
                    if self._pending_turnover_question(connection, access.session_id, expected_version)
                    else "business_constitution"
                    if self._pending_constitution_question(connection, access.session_id, expected_version)
                    else None
                )
                extracted = parse_conversational_transcript(
                    text, pending_field=context_field, allow_partial_conflicts=True,
                )
                for ambiguous_field in extracted.ambiguous_fields:
                    old = profile.facts.get(ambiguous_field)
                    if old is None or old.value is None:
                        continue
                    notice = PendingCorrection(
                        field_id=ambiguous_field, session_id=access.session_id, message_id=message_id,
                        source_type=source_type,
                    )
                    profile = BusinessProfile.model_validate(profile.model_copy(update={
                        "facts": {**profile.facts, ambiguous_field: old.model_copy(update={
                            "pending_corrections": [*old.pending_corrections, notice],
                        })},
                    }).model_dump())
                    profile = self._insert_profile_version(
                        connection, profile, profile_version + 1, "fact_correction_pending",
                        {"field_id": ambiguous_field, "session_id": access.session_id,
                         "message_id": message_id}, timestamp,
                    )
                    profile_version += 1
            proposed = (interpretation.get("interpretation") or {}).get("candidates", [])
            if interpretation.get("ok") and proposed and not has_correction(text):
                from orbix.fact_extraction import fact_values_equivalent, parse_conversational_transcript
                from orbix.providers import InterpretationCandidate
                from orbix.workflows import prepare_transcript_candidate

                pending_field = (
                    "annual_turnover"
                    if self._pending_turnover_question(connection, access.session_id, expected_version)
                    else "business_constitution"
                    if self._pending_constitution_question(connection, access.session_id, expected_version)
                    else None
                )
                parsed = parse_conversational_transcript(
                    text, pending_field=pending_field, allow_partial_conflicts=True,
                ).facts
                for raw_candidate in proposed:
                    candidate = InterpretationCandidate.model_validate(raw_candidate)
                    if candidate.field_id == "annual_turnover":
                        continue
                    if candidate.source_quote not in text:
                        raise ValueError("The conversation candidate cannot be validated.")
                    fact = next((item for item in parsed if item.field_id == candidate.field_id
                                 and item.value == candidate.value), None)
                    quoted = parse_conversational_transcript(
                        candidate.source_quote, pending_field=pending_field, allow_partial_conflicts=True,
                    ).facts
                    if (
                        fact is None or candidate.qualifier != "exact"
                        or not any(item.field_id == candidate.field_id and item.value == candidate.value
                                   for item in quoted)
                    ):
                        raise ValueError("The conversation candidate cannot be validated.")
                    old = profile.facts.get(candidate.field_id)
                    if (
                        old and (
                            old.contradicts or old.pending_transcript or old.pending_evidence
                            or old.pending_corrections or old.status is FactStatus.CONTRADICTORY
                            or (old.value is not None and old.status is not FactStatus.REJECTED
                                and fact_values_equivalent(candidate.field_id, old.value, candidate.value))
                        )
                    ):
                        continue
                    fact = fact.model_copy(update={
                        "source_reference": message_id, "source_utterance": candidate.source_quote,
                        "source_type": source_type,
                    })
                    profile, event_type, details = prepare_transcript_candidate(profile, fact)
                    profile = self._insert_profile_version(
                        connection, profile, profile_version + 1, event_type, details, timestamp,
                    )
                    profile_version += 1
            connection.execute(
                """INSERT INTO conversation_messages
                   (session_id, version, message_id, profile_version, text, interpretation_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (access.session_id, version, message_id, profile_version, text,
                 json.dumps(interpretation, ensure_ascii=False), timestamp),
            )
            connection.execute(
                "UPDATE conversation_sessions SET version = ? WHERE session_id = ?",
                (version, access.session_id),
            )
            self._conversation_audit(
                connection, access, "conversation_message_recorded",
                {"session_id": access.session_id, "message_id": message_id, "source_type": source_type}, timestamp,
            )
        return {
            "message_id": message_id, "version": version, "profile_version": profile_version,
            "created_at": timestamp, "existing_correction": bool(interpretation.get("existing_correction")),
        }

    def append_assistant_message(
        self, access: ConversationAccess, expected_version: int, text: str, *, message_id: str,
    ) -> dict[str, Any]:
        if self._profile_access is None:
            raise ProfileAccessError("Scoped profile access is required.")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("A non-empty message of at most 4000 characters is required.")
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A positive conversation version is required.")
        try:
            if not isinstance(message_id, str) or str(UUID(message_id)) != message_id:
                raise ValueError
        except ValueError as error:
            raise ValueError("A valid message identifier is required.") from error
        with self._authorized_transaction(access.profile_id, write=True, conversation=access) as connection:
            session = self._conversation_session(connection, access)
            existing = connection.execute(
                """SELECT session_id, version, profile_version, text, interpretation_json, created_at
                   FROM conversation_messages WHERE message_id=?""", (message_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["session_id"] != access.session_id or existing["text"] != text
                    or json.loads(existing["interpretation_json"]).get("role") != "assistant"
                ):
                    raise ValueError("The message identifier is already in use.")
                return {
                    "message_id": message_id, "version": existing["version"],
                    "profile_version": existing["profile_version"], "created_at": existing["created_at"],
                }
            if session["version"] != expected_version:
                raise ConversationVersionConflictError("Conversation changed; reload before adding a message.")
            previous = connection.execute(
                """SELECT interpretation_json FROM conversation_messages WHERE session_id=? AND version=?""",
                (access.session_id, expected_version),
            ).fetchone()
            if previous is None:
                raise ValueError("An existing user message is required.")
            prior_record = json.loads(previous["interpretation_json"])
            if prior_record.get("role") == "assistant" or prior_record.get("review"):
                raise ValueError("An existing user message is required.")
            profile_version = connection.execute(
                "SELECT MAX(profile_version) FROM business_profiles WHERE profile_id=?", (access.profile_id,),
            ).fetchone()[0]
            if profile_version is None:
                raise ProfileAccessError("Profile access is unavailable.")
            timestamp = datetime.now(timezone.utc).isoformat()
            version = expected_version + 1
            record = {
                "ok": False, "role": "assistant", "source_type": "assistant",
                "dialogue": prior_record.get("dialogue", {}),
            }
            connection.execute(
                """INSERT INTO conversation_messages
                   (session_id, version, message_id, profile_version, text, interpretation_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (access.session_id, version, message_id, profile_version, text, json.dumps(record), timestamp),
            )
            connection.execute(
                "UPDATE conversation_sessions SET version=? WHERE session_id=?", (version, access.session_id),
            )
            self._conversation_audit(
                connection, access, "conversation_assistant_message_recorded",
                {"session_id": access.session_id, "message_id": message_id}, timestamp,
            )
        return {"message_id": message_id, "version": version, "profile_version": profile_version,
                "created_at": timestamp}

    def review_conversation_candidate(
        self, access: ConversationAccess, message_id: str, field_id: str, *,
        accept: bool, reviewer: str, expected_version: int, expected_profile_version: int,
    ) -> BusinessProfile:
        if type(accept) is not bool or not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("An explicit review decision and reviewer are required.")
        if type(expected_version) is not int or expected_version < 0 \
                or type(expected_profile_version) is not int or expected_profile_version < 1:
            raise ValueError("Valid conversation and profile versions are required.")
        from orbix.fact_extraction import fact_values_equivalent, has_correction, parse_conversational_transcript
        from orbix.providers import InterpretationCandidate
        from orbix.workflows import (
            prepare_candidate_review, prepare_transcript_candidate, resolve_transcript_conflict,
        )

        timestamp = datetime.now(timezone.utc).isoformat()
        with self._authorized_transaction(access.profile_id, write=True, conversation=access) as connection:
            session = self._conversation_session(connection, access)
            if session["version"] != expected_version:
                raise ConversationVersionConflictError("Conversation changed; reload before review.")
            row = connection.execute(
                """SELECT version, text, interpretation_json FROM conversation_messages
                   WHERE session_id=? AND message_id=?""", (access.session_id, message_id),
            ).fetchone()
            if row is None:
                raise ValueError("The candidate is unavailable for this conversation.")
            reviews = connection.execute(
                "SELECT interpretation_json FROM conversation_messages WHERE session_id=?",
                (access.session_id,),
            ).fetchall()
            if any(
                (review := json.loads(item["interpretation_json"]).get("review"))
                and review.get("message_id") == message_id and review.get("field_id") == field_id
                for item in reviews
            ):
                raise ValueError("This candidate is already reviewed.")
            latest = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id=? ORDER BY profile_version DESC LIMIT 1""", (access.profile_id,),
            ).fetchone()
            actual = latest["profile_version"] if latest else None
            if actual != expected_profile_version:
                raise ProfileVersionConflictError(access.profile_id, expected_profile_version, actual)
            profile = BusinessProfile.model_validate_json(latest["profile_json"])
            record = json.loads(row["interpretation_json"])
            if not record.get("ok") or has_correction(row["text"]):
                raise ValueError("Use the correction-review workflow for this message.")
            candidates = [
                InterpretationCandidate.model_validate(item)
                for item in (record.get("interpretation") or {}).get("candidates", [])
                if item.get("field_id") == field_id
            ]
            if len(candidates) != 1:
                raise ValueError("A single supported candidate is required.")
            candidate = candidates[0]
            pending_field = (
                "annual_turnover" if self._pending_turnover_question(
                    connection, access.session_id, row["version"] - 1,
                ) else "business_constitution" if self._pending_constitution_question(
                    connection, access.session_id, row["version"] - 1,
                ) else None
            )
            facts = parse_conversational_transcript(
                row["text"], pending_field=pending_field, allow_partial_conflicts=True,
            ).facts
            quoted = parse_conversational_transcript(
                candidate.source_quote, pending_field=pending_field, allow_partial_conflicts=True,
            ).facts if candidate.source_quote in row["text"] else []
            def matches(fact: BusinessFact) -> bool:
                return (
                    fact.field_id == field_id and fact.value == candidate.value
                    and (fact.value_qualifier or "exact") == candidate.qualifier
                )
            fact = next((item for item in facts if matches(item)), None)
            if fact is None or not any(matches(item) for item in quoted):
                raise ValueError("The candidate cannot be validated against its source.")
            old = profile.facts.get(field_id)
            if accept:
                if old and old.pending_transcript and old.pending_transcript.source_reference == message_id:
                    profile, _, _ = resolve_transcript_conflict(
                        profile, field_id, choose_candidate=True, reviewer=reviewer,
                    )
                elif old and (old.pending_corrections or old.pending_evidence or old.pending_transcript
                              or old.contradicts or old.status is FactStatus.CONTRADICTORY):
                    raise ValueError("Resolve the existing fact conflict first.")
                elif old and old.value is not None and old.status is not FactStatus.REJECTED:
                    if not fact_values_equivalent(
                        field_id, old.value, candidate.value,
                        left_qualifier=old.value_qualifier, right_qualifier=candidate.qualifier,
                    ):
                        raise ValueError("The candidate conflicts with the current profile.")
                    if old.status is FactStatus.EXTRACTED and old.source_reference == message_id:
                        profile, _, _ = prepare_candidate_review(profile, field_id, reviewer=reviewer)
                    elif old.status is not FactStatus.CONFIRMED or old.requires_confirmation:
                        raise ValueError("Review the existing profile fact first.")
                else:
                    fact = fact.model_copy(update={
                        "source_reference": message_id, "source_utterance": candidate.source_quote,
                        "source_type": record.get("source_type", "typed_transcript"),
                    })
                    profile, _, _ = prepare_transcript_candidate(profile, fact)
                    profile, _, _ = prepare_candidate_review(profile, field_id, reviewer=reviewer)
            elif old and old.pending_transcript and old.pending_transcript.source_reference == message_id:
                rejected = old.pending_transcript.model_copy(update={"value": None, "value_qualifier": None})
                profile = profile.model_copy(update={
                    "facts": {**profile.facts, field_id: old.model_copy(update={"pending_transcript": rejected})},
                })
            elif old and old.status is FactStatus.EXTRACTED and old.source_reference == message_id:
                rejected = old.model_copy(update={
                    "status": FactStatus.REJECTED, "requires_confirmation": True,
                    "confirmed_at": None, "confirmed_by": None,
                })
                profile = profile.model_copy(update={"facts": {**profile.facts, field_id: rejected}})
            profile = BusinessProfile.model_validate(profile.model_dump())
            profile = self._insert_profile_version(
                connection, profile, expected_profile_version + 1, "conversation_candidate_reviewed",
                {"session_id": access.session_id, "message_id": message_id, "field_id": field_id,
                 "action": "confirmed" if accept else "rejected", "reviewer": reviewer.strip()},
                timestamp,
            )
            previous = connection.execute(
                "SELECT interpretation_json FROM conversation_messages WHERE session_id=? AND version=?",
                (access.session_id, expected_version),
            ).fetchone()
            dialogue = json.loads(previous["interpretation_json"]).get("dialogue", {}) if previous else {}
            review_record = {
                "ok": False, "dialogue": dialogue,
                "review": {"message_id": message_id, "field_id": field_id, "accepted": accept},
            }
            connection.execute(
                """INSERT INTO conversation_messages
                   (session_id, version, message_id, profile_version, text, interpretation_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (access.session_id, expected_version + 1, str(uuid4()), profile.profile_version,
                 "Candidate reviewed.", json.dumps(review_record), timestamp),
            )
            connection.execute(
                "UPDATE conversation_sessions SET version=? WHERE session_id=?",
                (expected_version + 1, access.session_id),
            )
        return profile

    def record_voice_turnover_correction(
        self, profile_id: str, expected_version: int, utterance: str, *,
        source_type: str, consent: bool, reviewer: str = "user",
    ) -> BusinessProfile:
        from orbix.domain import TRANSCRIPT_SOURCE_TYPES
        from orbix.fact_extraction import (
            analyze_turnover_correction, correction_target_fields, parse_typed_transcript,
        )

        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A valid profile version is required.")
        if not isinstance(utterance, str) or not utterance.strip() or len(utterance) > 4000:
            raise ValueError("A non-empty correction transcript of at most 4000 characters is required.")
        if source_type not in TRANSCRIPT_SOURCE_TYPES or not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("A supported transcript source and reviewer are required.")
        if consent is not True:
            raise ConversationConsentRequired("Explicit consent is required to store the transcript for review.")
        targets = correction_target_fields(utterance)
        if targets and targets != {"annual_turnover"}:
            raise ValueError("The correction target does not match annual turnover.")
        analyzed = analyze_turnover_correction(utterance)
        if analyzed is None:
            raise ValueError("No supported correction statement was found.")
        now = datetime.now(timezone.utc)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id = ? ORDER BY profile_version DESC LIMIT 1""", (profile_id,),
            ).fetchone()
            actual = latest["profile_version"] if latest else None
            if actual != expected_version:
                raise ProfileVersionConflictError(profile_id, expected_version, actual)
            profile = BusinessProfile.model_validate_json(latest["profile_json"])
            fact = profile.facts.get("annual_turnover")
            if fact and (fact.pending_evidence or fact.pending_transcript or fact.contradicts):
                raise UnresolvedFactConflictError("Resolve the existing turnover conflict first.")
            if fact and _find_pending_correction(
                fact, analyzed.value, analyzed.qualifier, source_type=source_type,
                original_utterance=analyzed.original_utterance or fact.source_utterance or "",
                correction_utterance=analyzed.correction_utterance,
            ):
                return profile
            if fact is None and not re.search(
                r"\b(?:turnover|annual_turnover|lakhs?|crores?|rupees?|inr)\b|₹",
                utterance, re.I,
            ):
                raise ValueError("Include the turnover statement so this correction can be linked safely.")
            if fact is None or fact.value is None:
                if analyzed.original_utterance:
                    try:
                        candidates = [
                            item for item in parse_typed_transcript(
                                analyzed.original_utterance, source_type=source_type,
                            ) if item.field_id == "annual_turnover"
                        ]
                    except ValueError:
                        candidates = []
                else:
                    candidates = []
                if len(candidates) == 1:
                    fact = candidates[0]
                else:
                    fact = BusinessFact(
                        field_id="annual_turnover", value=None, status=FactStatus.AMBIGUOUS,
                        source_type=source_type, source_utterance=analyzed.original_utterance or utterance,
                        requires_confirmation=True,
                    )
            correction = PendingCorrection(
                field_id="annual_turnover", channel="voice", message_id=str(uuid4()),
                original_utterance=analyzed.original_utterance or fact.source_utterance or "",
                correction_utterance=analyzed.correction_utterance,
                value=analyzed.value, qualifier=analyzed.qualifier,
                source_type=source_type,
            )
            updated_fact = fact.model_copy(update={
                "pending_corrections": [*fact.pending_corrections, correction],
                "recorded_at": now,
            })
            updated = BusinessProfile.model_validate(profile.model_copy(update={
                "facts": {**profile.facts, "annual_turnover": updated_fact},
            }).model_dump())
            return self._insert_profile_version(
                connection, updated, expected_version + 1, "voice_turnover_correction_pending",
                {"field_id": "annual_turnover", "correction_id": correction.message_id,
                 "source_type": source_type, "reviewer": reviewer.strip(),
                 "consent": True,
                 "has_candidate": correction.value is not None,
                 "ambiguous": analyzed.ambiguous, "recorded_at": now.isoformat()},
                now.isoformat(),
            )

    def record_voice_fact_correction(
        self, profile_id: str, expected_version: int, *, field_id: str, utterance: str,
        source_type: str, consent: bool, reviewer: str = "user",
    ) -> BusinessProfile:
        from orbix.domain import TRANSCRIPT_SOURCE_TYPES
        from orbix.fact_extraction import (
            correction_target_fields, has_correction, parse_constitution_correction,
        )

        if field_id == "annual_turnover":
            return self.record_voice_turnover_correction(
                profile_id, expected_version, utterance, source_type=source_type,
                consent=consent, reviewer=reviewer,
            )
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A valid profile version is required.")
        if not isinstance(utterance, str) or not utterance.strip() or len(utterance) > 4000:
            raise ValueError("A non-empty correction transcript of at most 4000 characters is required.")
        if source_type not in TRANSCRIPT_SOURCE_TYPES or not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("A supported transcript source and reviewer are required.")
        if consent is not True:
            raise ConversationConsentRequired("Explicit consent is required to store the transcript for review.")
        if not has_correction(utterance) or correction_target_fields(utterance) != {field_id}:
            raise ValueError("The correction target must be explicitly identified in the transcript.")
        value = parse_constitution_correction(utterance) if field_id == "business_constitution" else None
        now = datetime.now(timezone.utc)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id = ? ORDER BY profile_version DESC LIMIT 1""", (profile_id,),
            ).fetchone()
            actual = latest["profile_version"] if latest else None
            if actual != expected_version:
                raise ProfileVersionConflictError(profile_id, expected_version, actual)
            profile = BusinessProfile.model_validate_json(latest["profile_json"])
            fact = profile.facts.get(field_id) or BusinessFact(field_id=field_id, status=FactStatus.MISSING)
            if _find_pending_correction(
                fact, value, None, source_type=source_type, original_utterance=fact.source_utterance or "",
                correction_utterance=utterance,
            ):
                return profile
            notice = PendingCorrection(
                field_id=field_id, channel="voice", message_id=str(uuid4()),
                original_utterance=fact.source_utterance or "", correction_utterance=utterance,
                value=value, source_type=source_type,
            )
            updated = BusinessProfile.model_validate(profile.model_copy(update={
                "facts": {**profile.facts, field_id: fact.model_copy(update={
                    "pending_corrections": [*fact.pending_corrections, notice],
                })},
            }).model_dump())
            return self._insert_profile_version(
                connection, updated, expected_version + 1, "voice_fact_correction_pending",
                {"field_id": field_id, "correction_id": notice.message_id,
                 "source_type": source_type, "reviewer": reviewer.strip(),
                 "consent": True, "has_candidate": value is not None, "recorded_at": now.isoformat()},
                now.isoformat(),
            )

    def list_pending_turnover_corrections(self, profile_id: str) -> list[dict[str, Any]]:
        return self.list_pending_fact_corrections(profile_id, "annual_turnover")

    def list_pending_fact_corrections(self, profile_id: str, field_id: str) -> list[dict[str, Any]]:
        profile = self.load_latest(profile_id)
        if profile is None or field_id not in profile.facts:
            return []
        fact = profile.facts[field_id]
        details: list[dict[str, Any]] = []
        for correction in fact.pending_corrections:
            utterance = correction.correction_utterance or ""
            if correction.channel == "conversation":
                with closing(self._connect()) as connection:
                    row = connection.execute(
                        """SELECT m.text, s.profile_id FROM conversation_messages m
                           JOIN conversation_sessions s ON s.session_id = m.session_id
                           WHERE m.session_id = ? AND m.message_id = ?""",
                        (correction.session_id, correction.message_id),
                    ).fetchone()
                if row is not None and row["profile_id"] == profile_id:
                    utterance = row["text"]
            details.append({
                "field_id": correction.field_id,
                "message_id": correction.message_id,
                "channel": correction.channel,
                "original_utterance": correction.original_utterance,
                "correction_utterance": utterance,
                "value": correction.value,
                "qualifier": correction.qualifier,
                "selectable": correction.value is not None and bool(utterance),
            })
        return details

    def delete_conversation(self, access: ConversationAccess, expected_version: int) -> None:
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("A non-negative conversation version is required.")
        timestamp = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            session = self._conversation_session(connection, access)
            if expected_version != session["version"]:
                raise ConversationVersionConflictError("Conversation changed; reload before deletion.")
            message_ids = {
                row["message_id"] for row in connection.execute(
                    "SELECT message_id FROM conversation_messages WHERE session_id=?", (access.session_id,),
                )
            }
            profile_row = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id = ? ORDER BY profile_version DESC LIMIT 1""",
                (access.profile_id,),
            ).fetchone()
            if profile_row is not None:
                profile = BusinessProfile.model_validate_json(profile_row["profile_json"])
                facts = dict(profile.facts)
                scrubbed = False
                for field_id, fact in profile.facts.items():
                    changes: dict[str, Any] = {}
                    if any(item.session_id == access.session_id for item in fact.pending_corrections):
                        changes["pending_corrections"] = [
                            item.model_copy(update={
                                "original_utterance": None, "correction_utterance": None,
                                "value": None, "qualifier": None,
                            }) if item.session_id == access.session_id else item
                            for item in fact.pending_corrections
                        ]
                    if fact.source_reference in message_ids:
                        changes["source_utterance"] = None
                        if fact.status is not FactStatus.CONFIRMED and fact.confirmed_at is None:
                            changes.update({"value": None, "value_qualifier": None})
                            if fact.status is not FactStatus.CONTRADICTORY:
                                changes.update({"status": FactStatus.MISSING, "requires_confirmation": True})
                    if fact.pending_transcript and fact.pending_transcript.source_reference in message_ids:
                        changes["pending_transcript"] = fact.pending_transcript.model_copy(update={
                            "value": None, "value_qualifier": None, "source_utterance": None,
                        })
                    if changes:
                        facts[field_id] = fact.model_copy(update=changes)
                        scrubbed = True
                if scrubbed:
                    updated = BusinessProfile.model_validate(profile.model_copy(update={"facts": facts}).model_dump())
                    self._insert_profile_version(
                        connection, updated, profile.profile_version + 1,
                        "conversation_correction_content_deleted",
                        {"session_id": access.session_id}, timestamp,
                    )
            connection.execute("DELETE FROM conversation_messages WHERE session_id = ?", (access.session_id,))
            connection.execute("DELETE FROM conversation_sessions WHERE session_id = ?", (access.session_id,))
            self._conversation_audit(
                connection, access, "conversation_deleted", {"session_id": access.session_id}, timestamp,
            )

    def load_latest(self, profile_id: str) -> BusinessProfile | None:
        with self._authorized_transaction(profile_id) as connection:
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

    @staticmethod
    def _validate_conflict_transitions(
        previous: BusinessProfile | None, updated: BusinessProfile,
        event_type: str, details: dict[str, Any],
    ) -> None:
        if updated.pending_correction_intents != (
            previous.pending_correction_intents if previous else []
        ):
            raise UnresolvedFactConflictError("Correction intents must be resolved through conversation.")
        for fact in updated.facts.values():
            old = previous.facts.get(fact.field_id) if previous else None
            if fact.status is FactStatus.CONFIRMED and (
                fact.contradicts or fact.pending_transcript or fact.pending_evidence
                or fact.pending_corrections
            ) and fact != old:
                raise UnresolvedFactConflictError("A fact with unresolved contradictions cannot be confirmed.")
            if fact.pending_corrections and (old is None or not old.pending_corrections):
                raise UnresolvedFactConflictError("Pending corrections must be recorded with the conversation message.")
        if previous is None:
            return
        excluded = {
            "fact_id", "profile_version", "status", "requires_confirmation", "pending_transcript",
            "pending_evidence",
            "recorded_at", "confirmed_at", "confirmed_by",
        }
        for field_id, old in previous.facts.items():
            if old.pending_corrections and old != updated.facts.get(field_id):
                raise UnresolvedFactConflictError(
                    f"Resolve the pending correction for '{field_id}' through explicit review."
                )
            if not (old.contradicts or old.pending_transcript or old.pending_evidence or old.status is FactStatus.CONTRADICTORY):
                continue
            new = updated.facts.get(field_id)
            if old == new:
                continue
            action = details.get("action")
            is_evidence = event_type == "evidence_fact_conflict_resolved"
            candidate = old.pending_evidence if is_evidence else old.pending_transcript
            if (
                candidate is not None and not old.contradicts and new is not None
                and event_type in {"transcript_fact_conflict_resolved", "evidence_fact_conflict_resolved"}
                and details.get("field_id") == field_id
                and details.get("candidate_id") == candidate.fact_id
                and action in {"candidate_confirmed", "existing_confirmed"}
                and isinstance(details.get("reviewer"), str) and details["reviewer"].strip()
            ):
                chosen = candidate if action == "candidate_confirmed" else old
                if is_evidence and field_id == "annual_turnover":
                    from orbix.fact_extraction import parse_annual_turnover

                    chosen = chosen.model_copy(update={"value": parse_annual_turnover(chosen.value)})
                if (
                    new.fact_id == old.fact_id
                    and new.status is FactStatus.CONFIRMED
                    and not new.requires_confirmation and not new.pending_transcript
                    and not new.pending_evidence
                    and new.confirmed_at is not None
                    and new.confirmed_by == details["reviewer"]
                    and new.model_dump(exclude=excluded) == chosen.model_dump(exclude=excluded)
                ):
                    continue
            raise UnresolvedFactConflictError(
                f"Resolve the conflict for '{field_id}' through an explicit reviewed selection."
            )

    @staticmethod
    def _validate_approximation_transitions(
        previous: BusinessProfile | None, updated: BusinessProfile,
    ) -> None:
        if previous is None:
            return
        for field_id, old in previous.facts.items():
            if old.value_qualifier != "approximate":
                continue
            new = updated.facts.get(field_id)
            if (
                new is None or new.value_qualifier != "approximate" or new.value != old.value
                or new.source_type != old.source_type
                or new.source_reference != old.source_reference
                or new.extraction_method != old.extraction_method
                or not set(old.evidence_ids).issubset(new.evidence_ids)
            ):
                raise UnresolvedFactConflictError(
                    f"An approximate value for '{field_id}' requires an explicit exact-value review."
                )

    @staticmethod
    def _insert_profile_version(
        connection: sqlite3.Connection, profile: BusinessProfile, next_version: int,
        event_type: str, details: dict[str, Any], timestamp: str,
    ) -> BusinessProfile:
        versioned_facts = {
            field_id: fact.model_copy(update={"profile_version": next_version})
            for field_id, fact in profile.facts.items()
        }
        versioned = profile.model_copy(
            update={"profile_version": next_version, "facts": versioned_facts}, deep=True,
        )
        connection.execute(
            """INSERT INTO business_profiles
               (profile_id, profile_version, profile_json, created_at) VALUES (?, ?, ?, ?)""",
            (versioned.profile_id, versioned.profile_version, versioned.model_dump_json(), timestamp),
        )
        connection.execute(
            """INSERT INTO audit_events
               (event_type, profile_id, profile_version, details_json, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (event_type, versioned.profile_id, versioned.profile_version,
             json.dumps(details, ensure_ascii=True), timestamp),
        )
        return versioned

    def save(
        self,
        profile: BusinessProfile,
        event_type: str,
        details: dict[str, Any],
    ) -> BusinessProfile:
        validated_profile = BusinessProfile.model_validate(profile.model_dump())
        timestamp = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                """
                SELECT profile_version, profile_json FROM business_profiles
                WHERE profile_id = ?
                ORDER BY profile_version DESC LIMIT 1
                """,
                (validated_profile.profile_id,),
            ).fetchone()
            actual_version = latest["profile_version"] if latest else None
            expected_version = validated_profile.profile_version

            if actual_version is None:
                if expected_version != 1:
                    raise ProfileVersionConflictError(
                        validated_profile.profile_id,
                        expected_version,
                        actual_version,
                    )
                next_version = 1
            else:
                if expected_version != actual_version:
                    raise ProfileVersionConflictError(
                        validated_profile.profile_id,
                        expected_version,
                        actual_version,
                    )
                next_version = actual_version + 1
            previous = BusinessProfile.model_validate_json(latest["profile_json"]) if latest else None
            self._validate_approximation_transitions(previous, validated_profile)
            self._validate_conflict_transitions(previous, validated_profile, event_type, details)
            versioned = self._insert_profile_version(
                connection, validated_profile, next_version, event_type, details, timestamp,
            )
        return versioned

    def review_approximate_turnover(
        self, profile_id: str, expected_version: int, exact_value: object, *,
        reviewer: str, reason: str,
    ) -> BusinessProfile:
        from orbix.fact_extraction import parse_annual_turnover

        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A valid profile version is required.")
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("A reviewer is required.")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A reason is required.")
        value = parse_annual_turnover(exact_value)
        now = datetime.now(timezone.utc)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id = ? ORDER BY profile_version DESC LIMIT 1""", (profile_id,),
            ).fetchone()
            actual_version = latest["profile_version"] if latest else None
            if actual_version != expected_version:
                raise ProfileVersionConflictError(profile_id, expected_version, actual_version)
            profile = BusinessProfile.model_validate_json(latest["profile_json"])
            fact = profile.facts.get("annual_turnover")
            if (
                fact is None or fact.value_qualifier != "approximate" or fact.value is None
                or fact.contradicts or fact.pending_transcript or fact.pending_evidence
                or fact.pending_corrections
                or fact.status is FactStatus.CONTRADICTORY
            ):
                raise ValueError("A non-conflicting approximate annual turnover is required.")
            reviewed_fact = fact.model_copy(update={
                "value": value, "value_qualifier": "exact", "status": FactStatus.CONFIRMED,
                "requires_confirmation": False, "confirmed_at": now,
                "confirmed_by": reviewer.strip(), "recorded_at": now,
                "source_type": "user", "source_reference": None,
                "extraction_method": "explicit_exact_turnover_review", "evidence_ids": [],
            })
            updated = BusinessProfile.model_validate(profile.model_copy(update={
                "facts": {**profile.facts, "annual_turnover": reviewed_fact},
            }).model_dump())
            self._validate_conflict_transitions(profile, updated, "approximate_turnover_reviewed", {})
            return self._insert_profile_version(
                connection, updated, expected_version + 1, "approximate_turnover_reviewed",
                {"field_id": "annual_turnover", "fact_id": fact.fact_id,
                 "previous_value": fact.value, "new_value": value, "reviewer": reviewer.strip(),
                 "reason": reason.strip(), "reviewed_at": now.isoformat(),
                 "previous_qualifier": fact.value_qualifier,
                 "previous_source_type": fact.source_type,
                 "previous_source_reference": fact.source_reference,
                 "previous_extraction_method": fact.extraction_method,
                 "previous_evidence_ids": fact.evidence_ids,
                 "previous_source_utterance": fact.source_utterance},
                now.isoformat(),
            )

    def resolve_turnover_correction(
        self, profile_id: str, expected_version: int, *, selection: str, reviewer: str,
        access: ConversationAccess | None = None, expected_conversation_version: int | None = None,
    ) -> BusinessProfile:
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A valid profile version is required.")
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("A reviewer is required.")
        now = datetime.now(timezone.utc)
        with self._authorized_transaction(
            profile_id, write=True, require_conversation=True, conversation=access,
        ) as connection:
            if access is not None:
                self._authorize_conversation_review(
                    connection, access, expected_conversation_version, profile_id,
                )
            latest = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id = ? ORDER BY profile_version DESC LIMIT 1""", (profile_id,),
            ).fetchone()
            actual = latest["profile_version"] if latest else None
            if actual != expected_version:
                raise ProfileVersionConflictError(profile_id, expected_version, actual)
            profile = BusinessProfile.model_validate_json(latest["profile_json"])
            fact = profile.facts.get("annual_turnover")
            if not fact or not fact.pending_corrections:
                raise ValueError("No reviewable turnover correction exists.")
            if access is not None and any(
                item.channel != "conversation" or item.session_id != access.session_id
                for item in fact.pending_corrections
            ):
                raise ConversationAccessError("Review corrections in their originating conversation.")
            other_conflict = bool(fact.contradicts or fact.pending_transcript or fact.pending_evidence
                                  or fact.status is FactStatus.CONTRADICTORY)
            chosen = None
            chosen_value = None
            chosen_qualifier = None
            if selection != "original":
                if other_conflict:
                    raise ValueError("Resolve the other fact conflict before selecting a correction.")
                chosen = next((item for item in fact.pending_corrections
                               if item.message_id == selection), None)
                if chosen is None:
                    raise ValueError("Select the original value or a complete correction.")
                if chosen.channel == "voice":
                    from orbix.fact_extraction import analyze_turnover_correction

                    parsed_correction = analyze_turnover_correction(chosen.correction_utterance or "")
                    if (
                        parsed_correction is None or parsed_correction.ambiguous
                        or parsed_correction.value is None
                        or parsed_correction.value != chosen.value
                        or parsed_correction.qualifier != chosen.qualifier
                    ):
                        raise ValueError("The selected correction cannot be validated.")
                    chosen_value = parsed_correction.value
                    chosen_qualifier = parsed_correction.qualifier
                else:
                    row = connection.execute(
                        """SELECT m.text, m.version, m.interpretation_json, s.profile_id
                           FROM conversation_messages m JOIN conversation_sessions s
                           ON s.session_id = m.session_id
                           WHERE m.session_id = ? AND m.message_id = ?""",
                        (chosen.session_id, chosen.message_id),
                    ).fetchone()
                    if row is None or row["profile_id"] != profile_id:
                        raise ValueError("Select the original value or a complete correction.")
                    from orbix.fact_extraction import has_correction, parse_conversational_transcript
                    from orbix.providers import InterpretationCandidate, parse_turnover_correction

                    record = json.loads(row["interpretation_json"])
                    interpretation = record.get("interpretation")
                    candidates = [
                        item for item in interpretation.get("candidates", [])
                        if item.get("field_id") == "annual_turnover"
                    ] if isinstance(interpretation, dict) else []
                    if not record.get("ok") or len(candidates) != 1:
                        raise ValueError("Select the original value or a complete correction.")
                    candidate = InterpretationCandidate.model_validate(candidates[0])
                    parsed = (parse_turnover_correction(row["text"]) if has_correction(row["text"])
                              else parse_conversational_transcript(
                                  row["text"], pending_field="annual_turnover" if
                                  self._pending_turnover_question(
                                      connection, chosen.session_id, row["version"] - 1,
                                  ) else None,
                                  allow_partial_conflicts=True,
                              ).facts)
                    if candidate.field_id != "annual_turnover" or candidate.source_quote not in row["text"] \
                            or not any(
                                item.field_id == "annual_turnover" and item.value == candidate.value
                                and (item.value_qualifier or "exact") == candidate.qualifier
                                for item in parsed
                            ):
                        raise ValueError("The selected correction cannot be validated.")
                    chosen_value = candidate.value
                    chosen_qualifier = candidate.qualifier
                if fact.value_qualifier == "approximate" and chosen_qualifier != "approximate":
                    raise ValueError("Resolve the correction first, then review the exact turnover separately.")
            changes: dict[str, Any] = {"pending_corrections": [], "recorded_at": now}
            if not other_conflict:
                from orbix.fact_extraction import parse_annual_turnover

                if chosen is None:
                    changes["value"] = parse_annual_turnover(fact.value)
                changes.update({
                    "confirmed_at": now, "confirmed_by": reviewer.strip(),
                    "status": FactStatus.CONFIRMED, "requires_confirmation": False,
                })
            if chosen is not None:
                changes.update({
                    "value": chosen_value, "value_qualifier": chosen_qualifier,
                    "source_type": chosen.source_type, "source_reference": chosen.message_id,
                    "source_utterance": chosen.correction_utterance,
                    "extraction_method": f"reviewed_{chosen.channel}_correction", "evidence_ids": [],
                })
            updated = BusinessProfile.model_validate(profile.model_copy(update={
                "facts": {**profile.facts, "annual_turnover": fact.model_copy(update=changes)},
            }).model_dump())
            return self._insert_profile_version(
                connection, updated, expected_version + 1, "turnover_correction_resolved",
                {"field_id": "annual_turnover", "selection": selection,
                 "reviewer": reviewer.strip(), "reviewed_at": now.isoformat(),
                 "correction_message_ids": [item.message_id for item in fact.pending_corrections]},
                now.isoformat(),
            )

    def resolve_fact_correction(
        self, profile_id: str, expected_version: int, *, field_id: str,
        selection: str, reviewer: str, access: ConversationAccess | None = None,
        expected_conversation_version: int | None = None,
    ) -> BusinessProfile:
        if field_id == "annual_turnover":
            return self.resolve_turnover_correction(
                profile_id, expected_version, selection=selection, reviewer=reviewer,
                access=access, expected_conversation_version=expected_conversation_version,
            )
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A valid profile version is required.")
        if not isinstance(field_id, str) or not field_id.strip():
            raise ValueError("A correction target field is required.")
        if not isinstance(selection, str) or not selection.strip():
            raise ValueError("Select the original value or a complete correction.")
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("A reviewer is required.")
        now = datetime.now(timezone.utc)
        with self._authorized_transaction(
            profile_id, write=True, require_conversation=True, conversation=access,
        ) as connection:
            if access is not None:
                self._authorize_conversation_review(
                    connection, access, expected_conversation_version, profile_id,
                )
            latest = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id = ? ORDER BY profile_version DESC LIMIT 1""", (profile_id,),
            ).fetchone()
            actual = latest["profile_version"] if latest else None
            if actual != expected_version:
                raise ProfileVersionConflictError(profile_id, expected_version, actual)
            profile = BusinessProfile.model_validate_json(latest["profile_json"])
            fact = profile.facts.get(field_id)
            if fact is None or not fact.pending_corrections:
                raise ValueError("No reviewable correction exists for this field.")
            if access is not None and any(
                item.channel != "conversation" or item.session_id != access.session_id
                for item in fact.pending_corrections
            ):
                raise ConversationAccessError("Review corrections in their originating conversation.")
            other_conflict = bool(
                fact.contradicts or fact.pending_transcript or fact.pending_evidence
                or fact.status is FactStatus.CONTRADICTORY
            )
            changes: dict[str, Any] = {"pending_corrections": [], "recorded_at": now}
            if selection == "original":
                if fact.value is None:
                    raise ValueError("There is no original value to select.")
            else:
                if other_conflict:
                    raise ValueError("Resolve the other fact conflict before selecting a correction.")
                chosen = next(
                    (item for item in fact.pending_corrections if item.message_id == selection),
                    None,
                )
                if chosen is None or chosen.field_id != field_id:
                    raise ValueError("Select the original value or a complete correction for this field.")
                if chosen.channel == "voice":
                    correction_text = chosen.correction_utterance or ""
                else:
                    row = connection.execute(
                        """SELECT m.text, s.profile_id FROM conversation_messages m
                           JOIN conversation_sessions s ON s.session_id=m.session_id
                           WHERE m.session_id=? AND m.message_id=?""",
                        (chosen.session_id, chosen.message_id),
                    ).fetchone()
                    if row is None or row["profile_id"] != profile_id:
                        raise ValueError("The selected correction is no longer available.")
                    correction_text = row["text"]
                from orbix.fact_extraction import correction_target_fields, parse_constitution_correction

                value = parse_constitution_correction(correction_text) if field_id == "business_constitution" else None
                if (
                    correction_target_fields(correction_text) != {field_id}
                    or value is None or value != chosen.value
                ):
                    raise ValueError("The selected correction cannot be validated.")
                changes.update({
                    "value": value, "value_qualifier": None,
                    "source_type": chosen.source_type, "source_reference": chosen.message_id,
                    "source_utterance": correction_text,
                    "extraction_method": f"reviewed_{chosen.channel}_correction", "evidence_ids": [],
                })
            if not other_conflict:
                changes.update({
                    "status": FactStatus.CONFIRMED, "requires_confirmation": False,
                    "confirmed_at": now, "confirmed_by": reviewer.strip(),
                })
            updated = BusinessProfile.model_validate(profile.model_copy(update={
                "facts": {**profile.facts, field_id: fact.model_copy(update=changes)},
            }).model_dump())
            return self._insert_profile_version(
                connection, updated, expected_version + 1, "fact_correction_resolved",
                {"field_id": field_id, "selection": selection, "reviewer": reviewer.strip(),
                 "reviewed_at": now.isoformat(),
                 "correction_message_ids": [item.message_id for item in fact.pending_corrections]},
                now.isoformat(),
            )

    def resolve_conversation_conflict(
        self, access: ConversationAccess, field_id: str, *, choose_candidate: bool, reviewer: str,
        expected_version: int, expected_profile_version: int,
    ) -> BusinessProfile:
        from orbix.workflows import resolve_transcript_conflict

        with self._authorized_transaction(access.profile_id, write=True, conversation=access) as connection:
            self._authorize_conversation_review(connection, access, expected_version, access.profile_id)
            row = connection.execute(
                """SELECT profile_version, profile_json FROM business_profiles
                   WHERE profile_id=? ORDER BY profile_version DESC LIMIT 1""", (access.profile_id,),
            ).fetchone()
            actual = row["profile_version"] if row else None
            if actual != expected_profile_version:
                raise ProfileVersionConflictError(access.profile_id, expected_profile_version, actual)
            profile = BusinessProfile.model_validate_json(row["profile_json"])
            fact = profile.facts.get(field_id)
            candidate = fact.pending_transcript if fact else None
            source = connection.execute(
                "SELECT 1 FROM conversation_messages WHERE session_id=? AND message_id=?",
                (access.session_id, candidate.source_reference if candidate else None),
            ).fetchone()
            if source is None:
                raise ConversationAccessError("Review this conflict in its originating conversation.")
            updated, event_type, details = resolve_transcript_conflict(
                profile, field_id, choose_candidate=choose_candidate, reviewer=reviewer,
            )
            updated = BusinessProfile.model_validate(updated.model_dump())
            self._validate_conflict_transitions(profile, updated, event_type, details)
            return self._insert_profile_version(
                connection, updated, expected_profile_version + 1, event_type, details,
                datetime.now(timezone.utc).isoformat(),
            )

    def record_event(
        self,
        event_type: str,
        profile_id: str,
        profile_version: int,
        details: dict[str, Any],
    ) -> None:
        with closing(self._connect()) as connection, connection:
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
        with closing(self._connect()) as connection, connection:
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

    @staticmethod
    def _record_json(record: Any) -> str:
        if hasattr(record, "model_dump"):
            record = record.model_dump(mode="json")
        return json.dumps(record, ensure_ascii=False, separators=(",", ":"))

    def sync_source_catalog(self, sources: list[Any]) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.executemany(
                """
                INSERT INTO source_catalog_records (source_id, source_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_json = excluded.source_json,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        source.source_id,
                        self._record_json(source),
                        timestamp,
                    )
                    for source in sources
                ],
            )

    def list_source_overrides(self) -> dict[str, dict[str, Any]]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT source_id, review_json FROM source_reviews"
            ).fetchall()
        return {
            row["source_id"]: json.loads(row["review_json"])
            for row in rows
        }

    def record_source_review(
        self,
        source_id: str,
        review: dict[str, Any],
    ) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._record_source_review(connection, source_id, review)

    @staticmethod
    def _record_source_review(
        connection: sqlite3.Connection, source_id: str, review: dict[str, Any],
    ) -> None:
        try:
            status = SourceVerificationStatus(
                str(review.get("verification_status", "pending"))
            ).value
        except ValueError as error:
            raise ValueError("Unsupported source verification status.") from error
        if status == SourceVerificationStatus.VERIFIED.value and (
            not review.get("relevant_section")
            or not review.get("verification_date")
            or not review.get("reviewer")
            or not review.get("verification_notes")
        ):
            raise ValueError(
                "Verified source reviews require a section, verification date, reviewer, and notes."
            )
        timestamp = datetime.now(timezone.utc).isoformat()
        serialized = ProfileRepository._record_json(review)
        source_row = connection.execute(
            "SELECT source_json FROM source_catalog_records WHERE source_id = ?",
            (source_id,),
        ).fetchone()
        if source_row is None:
            raise ValueError(f"Source '{source_id}' is not in the catalogue.")
        if status == SourceVerificationStatus.VERIFIED.value:
            source_kind = json.loads(source_row["source_json"]).get(
                "source_kind",
                SourceKind.OFFICIAL_PRIMARY.value,
            )
            if source_kind in {
                SourceKind.SECONDARY.value,
                SourceKind.SYNTHETIC.value,
            }:
                raise ValueError(
                    "Secondary or synthetic sources cannot be marked verified regulatory authority."
                )
        connection.execute(
            """
                INSERT INTO source_reviews (source_id, review_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    review_json = excluded.review_json,
                    updated_at = excluded.updated_at
                """,
            (source_id, serialized, timestamp),
        )
        connection.execute(
            """
                INSERT INTO source_review_history
                    (source_id, status, review_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
            (source_id, status, serialized, timestamp),
        )
        connection.execute(
            """
                INSERT INTO audit_events
                    (event_type, profile_id, profile_version, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
            (
                "source_review_recorded",
                "source_catalog",
                0,
                json.dumps({"source_id": source_id, "status": status}),
                timestamp,
            ),
        )

    def list_source_review_history(self, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                """
                SELECT source_id, status, review_json, created_at
                FROM source_review_history
                ORDER BY review_id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "source_id": row["source_id"],
                "status": row["status"],
                "review": json.loads(row["review_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def add_evidence_record(
        self, record: dict[str, Any], *, persist_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> None:
        for key in ("linked_checklist_ids", "linked_requirement_ids"):
            identifiers = record.get(key, [])
            if not isinstance(identifiers, list):
                raise ValueError("Evidence links must be a list.")
            _validate_checklist_ids(identifiers)
        timestamp = record.get("created_at") or datetime.now(timezone.utc).isoformat()
        serialized = self._record_json(record)
        with self._authorized_transaction(
            record.get("profile_id"), write=True, commit_guard=persist_guard,
        ) as connection:
            if self._profile_access is not None:
                self._require_scoped_evidence(connection)
                if record.get("profile_id") != self._profile_access.profile_id:
                    raise ProfileAccessError("Evidence ownership does not match the authorized profile.")
                from orbix.evidence import EvidenceRecord

                validated = EvidenceRecord.model_validate(record)
                if validated.status.value not in {"awaiting_review", "unreadable"}:
                    raise ValueError("An uploaded document must await review or be unreadable.")
                if (
                    validated.linked_fact_ids or validated.linked_requirement_ids
                    or validated.linked_checklist_ids or validated.review_note is not None
                ):
                    raise ValueError("New evidence cannot contain review decisions or links.")
                latest = connection.execute(
                    "SELECT MAX(profile_version) FROM business_profiles WHERE profile_id=?",
                    (self._profile_access.profile_id,),
                ).fetchone()[0]
                if record.get("profile_version") != latest:
                    raise ProfileVersionConflictError(
                        self._profile_access.profile_id, record.get("profile_version"), latest,
                    )
                connection.execute(
                    """INSERT INTO evidence_documents
                       (evidence_id, profile_id, storage_key, sha256, status, record_json, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (record["evidence_id"], self._profile_access.profile_id, record["storage_key"],
                     record["sha256"], record["status"], serialized, timestamp, timestamp),
                )
            else:
                connection.execute(
                    """
                INSERT INTO evidence_documents
                    (evidence_id, storage_key, sha256, status, record_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["evidence_id"],
                    record["storage_key"],
                    record["sha256"],
                    record["status"],
                    serialized,
                    timestamp,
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
                    "evidence_uploaded",
                    record.get("profile_id", "demo"),
                    record.get("profile_version", 1),
                    json.dumps(
                        {
                            "evidence_id": record["evidence_id"],
                            "status": record["status"],
                            "size_bytes": record["size_bytes"],
                        }
                    ),
                    timestamp,
                ),
            )

    def _require_scoped_evidence(self, connection: sqlite3.Connection) -> None:
        if self._profile_access is not None and not connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version=6"
        ).fetchone():
            raise ProfileAccessError("Scoped evidence storage requires migration version 6.")

    def validate_evidence_target(self, profile_id: str) -> None:
        if self._profile_access is not None:
            with self._authorized_transaction(profile_id) as connection:
                self._require_scoped_evidence(connection)

    def find_evidence_by_hash(self, sha256: str) -> dict[str, Any] | None:
        with self._authorized_transaction() as connection:
            self._require_scoped_evidence(connection)
            if self._profile_access is None:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE sha256 = ?", (sha256,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE profile_id=? AND sha256=?",
                    (self._profile_access.profile_id, sha256),
                ).fetchone()
        return json.loads(row["record_json"]) if row else None

    def get_evidence_record(self, evidence_id: str) -> dict[str, Any] | None:
        with self._authorized_transaction() as connection:
            self._require_scoped_evidence(connection)
            if self._profile_access is None:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE evidence_id = ?", (evidence_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE evidence_id=? AND profile_id=?",
                    (evidence_id, self._profile_access.profile_id),
                ).fetchone()
        return json.loads(row["record_json"]) if row else None

    @contextmanager
    def authorized_evidence_delivery(self, evidence_id: str) -> Generator[dict[str, Any], None, None]:
        if self._profile_access is None:
            raise ProfileAccessError("Scoped profile access is required.")
        with self._authorized_transaction(write=True, no_wait=True) as connection:
            self._require_scoped_evidence(connection)
            row = connection.execute(
                "SELECT record_json FROM evidence_documents WHERE evidence_id=? AND profile_id=?",
                (evidence_id, self._profile_access.profile_id),
            ).fetchone()
            if row is None:
                raise ValueError("Evidence is unavailable.")
            try:
                yield json.loads(row["record_json"])
            finally:
                # This transaction only reads; release its reserved lock without a commit.
                connection.rollback()

    def list_evidence_records(self) -> list[dict[str, Any]]:
        with self._authorized_transaction() as connection:
            self._require_scoped_evidence(connection)
            if self._profile_access is None:
                rows = connection.execute(
                    """
                SELECT record_json FROM evidence_documents
                ORDER BY created_at DESC
                """
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE profile_id=? ORDER BY created_at DESC",
                    (self._profile_access.profile_id,),
                ).fetchall()
        return [json.loads(row["record_json"]) for row in rows]

    def update_evidence_record(
        self,
        evidence_id: str,
        record: dict[str, Any],
        event_type: str,
        *,
        expected_updated_at: datetime | None = None,
        reviewer: str | None = None,
        persist_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> dict[str, Any]:
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._authorized_transaction(write=True, commit_guard=persist_guard) as connection:
            self._require_scoped_evidence(connection)
            if self._profile_access is None:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE evidence_id = ?", (evidence_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE evidence_id=? AND profile_id=?",
                    (evidence_id, self._profile_access.profile_id),
                ).fetchone()
            if row is None:
                raise ValueError(f"Evidence '{evidence_id}' does not exist.")
            current = json.loads(row["record_json"])
            if self._profile_access is not None and any(
                record.get(key) != current.get(key)
                for key in (
                    "profile_id", "profile_version", "evidence_id", "storage_key", "sha256",
                    "size_bytes", "created_at", "display_name", "media_type", "file_extension",
                    "extraction_note",
                )
            ):
                raise ProfileAccessError("Evidence ownership or identity cannot be changed.")
            if self._profile_access is not None:
                from orbix.evidence import EvidenceRecord

                validated = EvidenceRecord.model_validate(record)
                if expected_updated_at is None:
                    raise ValueError("The previous document update timestamp is required.")
                if event_type != "evidence_review_updated":
                    raise ValueError("A document review event is required.")
                if validated.status.value == "confirmed" and not (
                    validated.review_note and validated.review_note.strip()
                ):
                    raise ValueError("A review note is required before confirming evidence.")
                if validated.status.value in {"confirmed", "rejected"} and (
                    not isinstance(reviewer, str) or not reviewer.strip() or len(reviewer.strip()) > 120
                ):
                    raise ValueError("A reviewer name of at most 120 characters is required.")
            if expected_updated_at is not None:
                updated_at = current.get("updated_at")
                if not isinstance(updated_at, str) or datetime.fromisoformat(
                    updated_at.replace("Z", "+00:00")
                ) != expected_updated_at:
                    raise ValueError("This document changed. Refresh and review it again.")
                if self._profile_access is not None:
                    prior_time = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                    timestamp = max(
                        datetime.now(timezone.utc), prior_time + timedelta(microseconds=1)
                    ).isoformat()
                    record = {**record, "updated_at": timestamp}
            record = {
                **record,
                "linked_fact_ids": current.get("linked_fact_ids", []),
                "linked_requirement_ids": current.get("linked_requirement_ids", []),
                "linked_checklist_ids": current.get("linked_checklist_ids", []),
            }
            cursor = connection.execute(
                """
                UPDATE evidence_documents
                SET status = ?, record_json = ?, updated_at = ?
                WHERE evidence_id = ?
                """,
                (
                    record["status"],
                    self._record_json(record),
                    timestamp,
                    evidence_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Evidence '{evidence_id}' does not exist.")
            connection.execute(
                """
                INSERT INTO audit_events
                    (event_type, profile_id, profile_version, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    record.get("profile_id", "demo"),
                    record.get("profile_version", 1),
                    json.dumps({
                        "evidence_id": evidence_id, "status": record["status"],
                        **({"reviewer": reviewer.strip()} if self._profile_access is not None
                           and isinstance(reviewer, str) and reviewer.strip() else {}),
                    }),
                    timestamp,
                ),
            )
        return record

    def list_evidence_review_history(self, evidence_id: str) -> list[dict[str, Any]]:
        if self._profile_access is None:
            raise ProfileAccessError("Scoped profile access is required.")
        with self._authorized_transaction() as connection:
            self._require_scoped_evidence(connection)
            if not connection.execute(
                "SELECT 1 FROM evidence_documents WHERE evidence_id=? AND profile_id=?",
                (evidence_id, self._profile_access.profile_id),
            ).fetchone():
                raise ValueError("Evidence is unavailable.")
            rows = connection.execute(
                """SELECT details_json, created_at FROM audit_events
                   WHERE profile_id=? AND event_type='evidence_review_updated'
                   AND json_extract(details_json, '$.evidence_id')=?
                   ORDER BY event_id DESC""",
                (self._profile_access.profile_id, evidence_id),
            ).fetchall()
        return [
            {"status": details.get("status"), "reviewer": details.get("reviewer"),
             "created_at": row["created_at"]}
            for row in rows
            for details in [json.loads(row["details_json"])]
        ]

    def add_evidence_fact_link(
        self,
        evidence_id: str,
        fact_id: str,
    ) -> dict[str, Any]:
        return self._add_evidence_link(evidence_id, fact_id, "fact")

    def add_evidence_requirement_link(
        self, evidence_id: str, requirement_id: str
    ) -> dict[str, Any]:
        _validate_checklist_ids([requirement_id])
        return self._add_evidence_link(evidence_id, requirement_id, "checklist")

    def _add_evidence_link(
        self, evidence_id: str, identifier: str, link_type: str
    ) -> dict[str, Any]:
        if not identifier.strip():
            raise ValueError(f"A {link_type} identifier is required.")
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._authorized_transaction(write=True) as connection:
            self._require_scoped_evidence(connection)
            if self._profile_access is None:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE evidence_id = ?", (evidence_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT record_json FROM evidence_documents WHERE evidence_id=? AND profile_id=?",
                    (evidence_id, self._profile_access.profile_id),
                ).fetchone()
            if row is None:
                raise ValueError(f"Evidence '{evidence_id}' does not exist.")

            record = json.loads(row["record_json"])
            if self._profile_access is not None and link_type == "fact":
                profile_row = connection.execute(
                    """SELECT profile_json FROM business_profiles WHERE profile_id=?
                       ORDER BY profile_version DESC LIMIT 1""", (self._profile_access.profile_id,),
                ).fetchone()
                if profile_row is None:
                    raise ProfileAccessError("Profile access is unavailable.")
                profile = BusinessProfile.model_validate_json(profile_row["profile_json"])
                if identifier not in profile.facts and not any(
                    fact.fact_id == identifier for fact in profile.facts.values()
                ):
                    raise ProfileAccessError("Fact is unavailable for this profile.")
            key = f"linked_{link_type}_ids"
            linked_ids = record.get(key, [])
            if identifier in linked_ids:
                return record

            if self._profile_access is not None:
                previous = datetime.fromisoformat(record["updated_at"].replace("Z", "+00:00"))
                timestamp = max(datetime.now(timezone.utc), previous + timedelta(microseconds=1)).isoformat()
            record[key] = [*linked_ids, identifier]
            record["updated_at"] = timestamp
            cursor = connection.execute(
                """
                UPDATE evidence_documents
                SET record_json = ?, updated_at = ?
                WHERE evidence_id = ?
                """,
                (self._record_json(record), timestamp, evidence_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Evidence '{evidence_id}' does not exist.")
            connection.execute(
                """
                INSERT INTO audit_events
                    (event_type, profile_id, profile_version, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    f"evidence_{link_type}_linked",
                    record.get("profile_id", "demo"),
                    record.get("profile_version", 1),
                    json.dumps(
                        {
                            "evidence_id": evidence_id,
                            f"{link_type}_id": identifier,
                            "action": "linked",
                        }
                    ),
                    timestamp,
                ),
            )
            return record

    def save_clarification_case(self, record: dict[str, Any]) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO clarification_cases
                    (case_id, status, record_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    status = excluded.status,
                    record_json = excluded.record_json,
                    updated_at = excluded.updated_at
                """,
                (
                    record["case_id"],
                    record["status"],
                    self._record_json(record),
                    record.get("created_at", timestamp),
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
                    "clarification_case_saved",
                    record.get("profile_id", "demo"),
                    record.get("profile_version", 1),
                    json.dumps({"case_id": record["case_id"], "status": record["status"]}),
                    timestamp,
                ),
            )

    def list_clarification_cases(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                """
                SELECT record_json FROM clarification_cases
                ORDER BY updated_at DESC
                """
            ).fetchall()
        return [json.loads(row["record_json"]) for row in rows]

    def save_draft_record(self, record: dict[str, Any]) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO draft_records (draft_id, draft_type, record_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    record["draft_id"],
                    record["draft_type"],
                    self._record_json(record),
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
                    "draft_generated",
                    record.get("profile_id", "demo"),
                    record.get("profile_version", 1),
                    json.dumps({"draft_id": record["draft_id"], "draft_type": record["draft_type"]}),
                    timestamp,
                ),
            )

    def list_draft_records(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT record_json FROM draft_records ORDER BY created_at DESC"
            ).fetchall()
        return [json.loads(row["record_json"]) for row in rows]

    def save_scenario_run(self, record: dict[str, Any]) -> None:
        profile_id = record.get("profile_id")
        expected_version = record.get("profile_version")
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ValueError("A profile ID is required to save a simulation.")
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A valid profile version is required to save a simulation.")
        timestamp = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                """SELECT profile_version FROM business_profiles
                   WHERE profile_id = ? ORDER BY profile_version DESC LIMIT 1""",
                (profile_id,),
            ).fetchone()
            actual_version = latest["profile_version"] if latest else None
            if actual_version != expected_version:
                raise ProfileVersionConflictError(profile_id, expected_version, actual_version)
            connection.execute(
                """
                INSERT INTO scenario_runs (simulation_id, record_json, created_at)
                VALUES (?, ?, ?)
                """,
                (record["simulation_id"], self._record_json(record), timestamp),
            )
            connection.execute(
                """
                INSERT INTO audit_events
                    (event_type, profile_id, profile_version, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "scenario_run_saved",
                    profile_id,
                    expected_version,
                    json.dumps({"simulation_id": record["simulation_id"]}),
                    timestamp,
                ),
            )

    def list_scenario_runs(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT record_json FROM scenario_runs ORDER BY created_at DESC"
            ).fetchall()
        return [json.loads(row["record_json"]) for row in rows]

    def record_metric(
        self,
        operation: str,
        duration_ms: float,
        success: bool,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self._authorized_transaction(write=True) as connection:
            connection.execute(
                """
                INSERT INTO provider_metrics
                    (operation, duration_ms, success, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    operation,
                    duration_ms,
                    int(success),
                    json.dumps(details or {}, ensure_ascii=False),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def list_metrics(self, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                """
                SELECT operation, duration_ms, success, details_json, created_at
                FROM provider_metrics ORDER BY metric_id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "operation": row["operation"],
                "duration_ms": row["duration_ms"],
                "success": bool(row["success"]),
                "details": json.loads(row["details_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]
