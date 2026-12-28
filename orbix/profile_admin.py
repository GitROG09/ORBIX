"""Trusted local, offline administration for profile access."""

from __future__ import annotations

import argparse
import json
import secrets
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orbix.profile_store import ProfileFoundation, _digest


def upgrade_profile_access(path: Path) -> bool:
    store = ProfileFoundation(path)
    with closing(store._connect()) as connection, connection:
        connection.execute("BEGIN EXCLUSIVE")
        if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=4").fetchone():
            raise ValueError("The version 4 profile foundation is required.")
        if connection.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
            return False
        rows = connection.execute(
            """SELECT p.profile_id, MAX(b.profile_version) AS version
               FROM profile_registry p LEFT JOIN business_profiles b ON b.profile_id=p.profile_id
               GROUP BY p.profile_id"""
        ).fetchall()
        if any(row["version"] is None for row in rows):
            raise ValueError("Profile ownership is incomplete.")
        connection.execute(
            """CREATE TABLE profile_tab_grants (
               profile_id TEXT NOT NULL, session_hash TEXT NOT NULL, token_hash TEXT NOT NULL,
               created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT,
               PRIMARY KEY(profile_id, session_hash))"""
        )
        now = datetime.now(timezone.utc).isoformat()
        for row in rows:
            count = connection.execute(
                "SELECT COUNT(*) FROM profile_grants WHERE profile_id=?", (row["profile_id"],)
            ).fetchone()[0]
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_grants_invalidated', ?, ?, ?, ?)""",
                (row["profile_id"], row["version"], json.dumps({"grant_count": count}), now),
            )
        connection.execute("DELETE FROM profile_grants")
        connection.execute("UPDATE profile_claims SET claimed_at=? WHERE claimed_at IS NULL", (now,))
        connection.execute("INSERT INTO schema_migrations VALUES (5, ?)", (now,))
    return True


def recover_profile_access(path: Path, profile_id: str) -> str:
    if not isinstance(profile_id, str) or not profile_id:
        raise ValueError("A profile identifier is required.")
    store = ProfileFoundation(path)
    with closing(store._connect()) as connection, connection:
        connection.execute("BEGIN EXCLUSIVE")
        if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
            raise ValueError("The version 5 profile access upgrade is required.")
        row = connection.execute(
            """SELECT MAX(b.profile_version) AS version FROM profile_registry p
               JOIN business_profiles b ON b.profile_id=p.profile_id
               WHERE p.profile_id=? AND p.status='active'""", (profile_id,),
        ).fetchone()
        if row["version"] is None:
            raise ValueError("The active profile does not exist.")
        now = datetime.now(timezone.utc).isoformat()
        code = secrets.token_urlsafe(32)
        connection.execute(
            """UPDATE profile_tab_grants SET revoked_at=?
               WHERE profile_id=? AND revoked_at IS NULL""", (now, profile_id),
        )
        connection.execute(
            """INSERT INTO profile_claims(profile_id, code_hash, claimed_at) VALUES (?, ?, NULL)
               ON CONFLICT(profile_id) DO UPDATE SET code_hash=excluded.code_hash, claimed_at=NULL""",
            (profile_id, _digest(code)),
        )
        connection.execute(
            """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
               VALUES ('profile_access_recovery_reset', ?, ?, '{}', ?)""",
            (profile_id, row["version"], now),
        )
    return code


def upgrade_evidence_storage(path: Path) -> bool:
    store = ProfileFoundation(path)
    with closing(store._connect()) as connection, connection:
        connection.execute("BEGIN EXCLUSIVE")
        if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
            raise ValueError("The version 5 profile access upgrade is required.")
        if connection.execute("SELECT 1 FROM schema_migrations WHERE version=6").fetchone():
            return False
        extras = connection.execute(
            """SELECT name FROM sqlite_master WHERE tbl_name='evidence_documents'
               AND type IN ('index', 'trigger') AND sql IS NOT NULL AND name != 'idx_evidence_status'"""
        ).fetchall()
        if extras:
            raise ValueError("Evidence schema has unsupported custom indexes or triggers.")
        records = connection.execute("SELECT * FROM evidence_documents").fetchall()
        owners = {row["profile_id"] for row in connection.execute("SELECT profile_id FROM profile_registry")}
        owners_by_evidence = {}
        for row in records:
            try:
                record = json.loads(row["record_json"])
            except (TypeError, json.JSONDecodeError) as error:
                raise ValueError("Evidence ownership is ambiguous.") from error
            if (
                not isinstance(record, dict) or not isinstance(record.get("profile_id"), str)
                or record["profile_id"] not in owners
                or record.get("evidence_id") != row["evidence_id"]
                or record.get("storage_key") != row["storage_key"]
                or record.get("sha256") != row["sha256"]
            ):
                raise ValueError("Evidence ownership is ambiguous.")
            owners_by_evidence[row["evidence_id"]] = record["profile_id"]
        connection.execute(
            """CREATE TABLE evidence_documents_v6 (
               evidence_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, storage_key TEXT NOT NULL,
               sha256 TEXT NOT NULL, status TEXT NOT NULL, record_json TEXT NOT NULL,
               created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
               UNIQUE(profile_id, sha256), UNIQUE(storage_key))"""
        )
        for row in records:
            connection.execute(
                """INSERT INTO evidence_documents_v6 VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (row["evidence_id"], owners_by_evidence[row["evidence_id"]], row["storage_key"],
                 row["sha256"], row["status"], row["record_json"], row["created_at"], row["updated_at"]),
            )
        connection.execute("DROP TABLE evidence_documents")
        connection.execute("ALTER TABLE evidence_documents_v6 RENAME TO evidence_documents")
        connection.execute("CREATE INDEX idx_evidence_status ON evidence_documents(status, created_at DESC)")
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (6, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
    return True


def upgrade_profile_creation(path: Path) -> bool:
    store = ProfileFoundation(path)
    with closing(store._connect()) as connection, connection:
        connection.execute("BEGIN EXCLUSIVE")
        if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=6").fetchone():
            raise ValueError("The version 6 evidence storage upgrade is required.")
        if connection.execute("SELECT 1 FROM schema_migrations WHERE version=7").fetchone():
            return False
        connection.execute(
            """CREATE TABLE profile_creation_requests (
               creator_profile_id TEXT NOT NULL, creator_session_hash TEXT NOT NULL,
               request_hash TEXT NOT NULL, name_hash TEXT NOT NULL,
               created_profile_id TEXT NOT NULL UNIQUE,
               PRIMARY KEY (creator_profile_id, creator_session_hash, request_hash))"""
        )
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (7, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
    return True


def upgrade_grant_lineage(path: Path) -> bool:
    store = ProfileFoundation(path)
    with closing(store._connect()) as connection, connection:
        connection.execute("BEGIN EXCLUSIVE")
        if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
            raise ValueError("The version 5 profile access upgrade is required.")
        if connection.execute("SELECT 1 FROM schema_migrations WHERE version=8").fetchone():
            return False
        affected = connection.execute(
            """SELECT g.profile_id, COUNT(DISTINCT g.session_hash) AS grant_count,
                      MAX(b.profile_version) AS version
               FROM profile_tab_grants g
               LEFT JOIN business_profiles b ON b.profile_id=g.profile_id
               WHERE g.revoked_at IS NULL
               GROUP BY g.profile_id"""
        ).fetchall()
        if any(row["version"] is None for row in affected):
            raise ValueError("Grant ownership is incomplete.")
        connection.execute("ALTER TABLE profile_tab_grants ADD COLUMN parent_profile_id TEXT")
        connection.execute("ALTER TABLE profile_tab_grants ADD COLUMN parent_session_hash TEXT")
        now = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "UPDATE profile_tab_grants SET revoked_at=? WHERE revoked_at IS NULL", (now,),
        )
        for row in affected:
            connection.execute(
                """INSERT INTO audit_events(event_type, profile_id, profile_version, details_json, created_at)
                   VALUES ('profile_lineage_grants_invalidated', ?, ?, ?, ?)""",
                (row["profile_id"], row["version"], json.dumps({"grant_count": row["grant_count"]}), now),
            )
        connection.execute("INSERT INTO schema_migrations VALUES (8, ?)", (now,))
    return True


def record_source_review_offline(
    path: Path, source_id: str, review: dict[str, Any], *, inspected: bool = False,
) -> None:
    from orbix.database import ProfileRepository

    if review.get("verification_status") == "verified" and inspected is not True:
        raise ValueError("Confirm that the source was retrieved and inspected.")
    store = ProfileFoundation(path)
    with closing(store._connect()) as connection, connection:
        connection.execute("BEGIN EXCLUSIVE")
        if not connection.execute("SELECT 1 FROM schema_migrations WHERE version=8").fetchone():
            raise ValueError("The version 8 grant lineage upgrade is required.")
        ProfileRepository._record_source_review(connection, source_id, review)


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline profile access administration")
    parser.add_argument("--database", type=Path, required=True)
    subcommands = parser.add_subparsers(dest="action", required=True)
    subcommands.add_parser("upgrade")
    subcommands.add_parser("upgrade-evidence")
    subcommands.add_parser("upgrade-creation")
    subcommands.add_parser("upgrade-lineage")
    subcommands.add_parser("review-source")
    recover = subcommands.add_parser("recover")
    recover.add_argument("--profile-id", required=True)
    arguments = parser.parse_args()
    if input("Stop all ORBIX instances first. Type OFFLINE to continue: ").strip() != "OFFLINE":
        raise SystemExit("Cancelled.")
    if arguments.action == "upgrade":
        print("Profile access upgraded." if upgrade_profile_access(arguments.database) else "Already upgraded.")
    elif arguments.action == "upgrade-evidence":
        print("Evidence storage upgraded." if upgrade_evidence_storage(arguments.database) else "Already upgraded.")
    elif arguments.action == "upgrade-creation":
        print("Profile creation upgraded." if upgrade_profile_creation(arguments.database) else "Already upgraded.")
    elif arguments.action == "upgrade-lineage":
        print("Grant lineage upgraded." if upgrade_grant_lineage(arguments.database) else "Already upgraded.")
    elif arguments.action == "review-source":
        source_id = input("Source identifier: ").strip()
        status = input("Verification status: ").strip()
        reviewer = input("Reviewer: ").strip()
        section = input("Inspected section: ").strip()
        notes = input("Review notes: ").strip()
        content_hash = input("Content SHA-256 (optional): ").strip()
        inspected = (
            input("Type INSPECTED to confirm you retrieved and inspected the source: ").strip() == "INSPECTED"
            if status == "verified" else False
        )
        record_source_review_offline(arguments.database, source_id, {
            "verification_status": status,
            "verification_date": datetime.now(timezone.utc).date().isoformat() if status == "verified" else None,
            "reviewer": reviewer or None, "relevant_section": section or None,
            "verification_notes": notes or None, "content_hash": content_hash or None,
        }, inspected=inspected)
        print("Source review recorded.")
    else:
        print("One-time recovery code (keep private):")
        print(recover_profile_access(arguments.database, arguments.profile_id))


if __name__ == "__main__":
    main()
