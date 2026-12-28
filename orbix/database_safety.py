from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

ORIGINAL_DATABASE = Path(__file__).absolute().parent.parent / "data" / "orbix.sqlite3"
TEST_ROOT_MARKER = ".orbix-disposable-test-root"
_DATABASE_SIDECARS = ("-wal", "-journal")


class DatabaseIsolationError(RuntimeError):
    pass


def test_mode_enabled() -> bool:
    value = os.environ.get("ORBIX_TEST_MODE")
    if value not in (None, "1"):
        raise DatabaseIsolationError("ORBIX_TEST_MODE must be unset or '1'.")
    return value == "1" or "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def approved_test_root() -> Path:
    value = os.environ.get("ORBIX_TEST_ROOT")
    if not value:
        raise DatabaseIsolationError("An approved disposable test root is required.")
    root = Path(value).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise DatabaseIsolationError("The disposable test root must be an existing absolute directory.")
    root = root.resolve()
    project = ORIGINAL_DATABASE.parent.parent
    if root == project or root.is_relative_to(project) or project.is_relative_to(root):
        raise DatabaseIsolationError("The disposable test root must be separate from the repository.")
    if not (root / TEST_ROOT_MARKER).is_file():
        raise DatabaseIsolationError("The disposable test root is not explicitly approved.")
    return root


def validate_database_path(path: Path | str) -> Path:
    candidate = Path(path).expanduser()
    if not test_mode_enabled():
        return candidate.resolve()
    if not candidate.is_absolute():
        raise DatabaseIsolationError("Test database paths must be absolute.")
    normalized = os.path.normcase(os.path.abspath(candidate))
    if normalized == os.path.normcase(os.path.abspath(ORIGINAL_DATABASE)):
        raise DatabaseIsolationError("The original database is forbidden in test mode.")
    root = approved_test_root()
    resolved = candidate.resolve()
    if resolved == ORIGINAL_DATABASE or not resolved.is_relative_to(root) or resolved == root:
        raise DatabaseIsolationError("The database is outside the approved disposable test root.")
    if not resolved.parent.is_dir():
        raise DatabaseIsolationError("The disposable database directory does not exist.")
    if resolved.exists() and (not resolved.is_file() or resolved.stat().st_nlink != 1):
        raise DatabaseIsolationError("A test database must be a regular file without hard-link aliases.")
    return resolved


class DatabaseHashWatch:
    def __init__(self, path: Path, *, expect_write: bool) -> None:
        if type(expect_write) is not bool:
            raise ValueError("An explicit database write expectation is required.")
        if not test_mode_enabled():
            raise DatabaseIsolationError("Database hash watches require test mode.")
        self.path = validate_database_path(path)
        self.expect_write = expect_write
        self.initial_sha256 = self._hash(self.path)
        self.initial_sidecar_sha256 = self._hash_sidecars()

    def _hash(self, path: Path) -> str | None:
        path = validate_database_path(path)
        if not path.exists():
            return None
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()

    def _hash_sidecars(self) -> dict[str, str | None]:
        return {
            suffix: self._hash(Path(f"{self.path}{suffix}"))
            for suffix in _DATABASE_SIDECARS
        }

    def finish(self) -> dict[str, object]:
        final = self._hash(self.path)
        final_sidecars = self._hash_sidecars()
        changed = final != self.initial_sha256 or final_sidecars != self.initial_sidecar_sha256
        if changed and not self.expect_write:
            raise DatabaseIsolationError(f"unexpected change to disposable database: {self.path}")
        # A sidecar left after all writers close indicates an open connection or an unrecovered transaction.
        open_sidecars = [
            suffix for suffix in (*_DATABASE_SIDECARS, "-shm") if Path(f"{self.path}{suffix}").exists()
        ]
        return {
            "path": str(self.path), "initial_sha256": self.initial_sha256,
            "final_sha256": final, "changed": changed, "expect_write": self.expect_write,
            "initial_sidecar_sha256": self.initial_sidecar_sha256,
            "final_sidecar_sha256": final_sidecars, "open_sidecars": open_sidecars,
        }
