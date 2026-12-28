import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


def test_original_and_relative_alias_rejected_before_connection(isolated_environment, monkeypatch):
    from orbix.database import ProfileRepository
    from orbix.database_safety import DatabaseIsolationError, ORIGINAL_DATABASE

    calls = []
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: calls.append(args))
    for path in (ORIGINAL_DATABASE, ORIGINAL_DATABASE.parent / ".." / "data" / "orbix.sqlite3",
                 Path("data") / "orbix.sqlite3"):
        with pytest.raises(DatabaseIsolationError):
            ProfileRepository(path)
    assert calls == []


def test_symlink_alias_rejected(isolated_environment):
    from orbix.database_safety import DatabaseIsolationError, validate_database_path

    outside = isolated_environment.parent / "outside.sqlite3"
    outside.write_bytes(b"synthetic")
    symlink = isolated_environment / "symlink.sqlite3"
    try:
        symlink.symlink_to(outside)
    except OSError as error:
        pytest.skip(f"Cannot create a file symlink: {error}")
    with pytest.raises(DatabaseIsolationError):
        validate_database_path(symlink)


def test_hardlink_alias_rejected(isolated_environment):
    from orbix.database_safety import DatabaseIsolationError, validate_database_path

    outside = isolated_environment.parent / "outside.sqlite3"
    outside.write_bytes(b"synthetic")
    hardlink = isolated_environment / "hardlink.sqlite3"
    try:
        os.link(outside, hardlink)
    except OSError as error:
        pytest.skip(f"Cannot create a file hard link: {error}")
    with pytest.raises(DatabaseIsolationError):
        validate_database_path(hardlink)


def test_missing_or_unapproved_directories_fail_closed(isolated_environment, monkeypatch, tmp_path):
    from orbix.database_safety import DatabaseIsolationError, validate_database_path
    from orbix.catalog import get_data_dir

    monkeypatch.delenv("ORBIX_TEST_ROOT")
    with pytest.raises(DatabaseIsolationError):
        validate_database_path(isolated_environment / "file.sqlite3")
    monkeypatch.setenv("ORBIX_TEST_ROOT", str(tmp_path))
    with pytest.raises(DatabaseIsolationError):
        validate_database_path(tmp_path / "file.sqlite3")
    monkeypatch.setenv("ORBIX_TEST_ROOT", str(isolated_environment))
    monkeypatch.setenv("ORBIX_DATA_DIR", str(isolated_environment / "missing"))
    with pytest.raises(DatabaseIsolationError):
        get_data_dir()
    monkeypatch.setenv("ORBIX_DATA_DIR", str(tmp_path))
    with pytest.raises(DatabaseIsolationError):
        get_data_dir()
    monkeypatch.setenv("ORBIX_DATA_DIR", "relative")
    with pytest.raises(DatabaseIsolationError):
        get_data_dir()
    monkeypatch.delenv("ORBIX_DATA_DIR")
    with pytest.raises(DatabaseIsolationError):
        get_data_dir()
    monkeypatch.setenv("ORBIX_TEST_MODE", "0")
    with pytest.raises(DatabaseIsolationError):
        validate_database_path(isolated_environment / "file.sqlite3")


def test_foundation_rejects_outside_path_before_connection(isolated_environment, tmp_path, monkeypatch):
    from orbix.database_safety import DatabaseIsolationError
    from orbix.profile_store import ProfileFoundation

    calls = []
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(DatabaseIsolationError):
        ProfileFoundation(tmp_path / "outside.sqlite3")
    assert calls == []


def test_configuration_is_resolved_after_import(isolated_environment, monkeypatch):
    from orbix import catalog

    other = isolated_environment / "other"
    other.mkdir()
    monkeypatch.setenv("ORBIX_DATA_DIR", str(other))
    assert catalog.get_data_dir() == other


def test_import_before_isolation_fails_before_sqlite(tmp_path):
    env = os.environ.copy()
    env["ORBIX_TEST_MODE"] = "1"
    env.pop("ORBIX_TEST_ROOT", None)
    env.pop("ORBIX_DATA_DIR", None)
    code = (
        "import sqlite3\n"
        "def blocked(*a, **k):\n print('SQLITE_OPEN_ATTEMPT'); raise RuntimeError('blocked')\n"
        "sqlite3.connect=blocked\n"
        "try:\n import main\n"
        "except Exception as error:\n print(type(error).__name__)\n"
    )
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0
    assert "DatabaseIsolationError" in result.stdout
    assert "SQLITE_OPEN_ATTEMPT" not in result.stdout


def test_subprocess_workers_inherit_isolation(isolated_environment, register_test_database):
    script = (
        "from orbix.catalog import get_data_dir\n"
        "from orbix.database import ProfileRepository\n"
        "p=get_data_dir()/'worker.sqlite3'\n"
        "ProfileRepository(p)\n"
        "print(p)\n"
    )
    processes = []
    for index in range(2):
        data = isolated_environment / f"worker-{index}"
        data.mkdir()
        register_test_database(
            data / "worker.sqlite3",
            purpose="Initialize an isolated worker database in a subprocess",
            expectation="writes",
        )
        env = os.environ.copy()
        env["ORBIX_DATA_DIR"] = str(data)
        env["ORBIX_TEST_WORKER"] = str(index)
        processes.append((data, subprocess.Popen(
            [sys.executable, "-c", script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )))
    for data, process in processes:
        output, error = process.communicate(timeout=30)
        assert process.returncode == 0, error
        assert Path(output.strip()) == data / "worker.sqlite3"
        assert (data / "worker.sqlite3").is_file()


def test_subprocess_direct_sqlite_rejects_unapproved_path(isolated_environment, tmp_path):
    outside = tmp_path / "outside.sqlite3"
    script = (
        "import sqlite3, sys\n"
        "try:\n sqlite3.connect(sys.argv[1])\n"
        "except Exception as error:\n print(type(error).__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(outside)],
        env=os.environ.copy(), capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0
    assert "DatabaseIsolationError" in result.stdout
    assert not outside.exists()


@pytest.mark.parametrize(("module_name", "entry_point"), [
    ("sqlite3.dbapi2", "connect"),
    ("_sqlite3", "connect"),
    ("sqlite3", "Connection"),
    ("_sqlite3", "Connection"),
])
def test_alternate_sqlite_entry_points_reject_unapproved_path(
    isolated_environment, tmp_path, module_name, entry_point,
):
    import importlib
    from orbix.database_safety import DatabaseIsolationError

    outside = tmp_path / f"{module_name}.sqlite3"
    with pytest.raises(DatabaseIsolationError):
        getattr(importlib.import_module(module_name), entry_point)(outside)
    assert not outside.exists()
    script = (
        "import importlib,sys\n"
        "try:\n getattr(importlib.import_module(sys.argv[1]), sys.argv[2])(sys.argv[3])\n"
        "except Exception as error:\n print(type(error).__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, module_name, entry_point, str(outside)],
        env=os.environ.copy(), capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "DatabaseIsolationError" in result.stdout
    assert not outside.exists()


def test_normal_local_execution_accepts_an_explicit_database(isolated_environment):
    data = isolated_environment / "local"
    data.mkdir()
    env = os.environ.copy()
    for name in ("ORBIX_TEST_MODE", "ORBIX_TEST_ROOT", "PYTEST_CURRENT_TEST"):
        env.pop(name, None)
    env["ORBIX_DATA_DIR"] = str(data)
    result = subprocess.run(
        [sys.executable, "-c",
         "from orbix.database import ProfileRepository; ProfileRepository()"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (data / "orbix.sqlite3").is_file()


def test_hash_guard_requires_explicit_write_expectation(isolated_environment):
    from orbix.database_safety import DatabaseHashWatch, DatabaseIsolationError

    path = isolated_environment / "watched.sqlite3"
    path.write_bytes(b"before")
    watch = DatabaseHashWatch(path, expect_write=False)
    assert watch.finish()["initial_sha256"] == watch.finish()["final_sha256"]
    watch = DatabaseHashWatch(path, expect_write=False)
    path.write_bytes(b"after")
    with pytest.raises(DatabaseIsolationError, match="unexpected"):
        watch.finish()
    watch = DatabaseHashWatch(path, expect_write=True)
    path.write_bytes(b"expected")
    assert watch.finish()["changed"] is True


def test_hash_guard_detects_uncheckpointed_wal_write(isolated_environment, register_test_database):
    from orbix.database_safety import DatabaseHashWatch, DatabaseIsolationError

    path = register_test_database(
        isolated_environment / "wal.sqlite3",
        purpose="Create a WAL database and verify read-only mutation detection",
        expectation="writes",
    )
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.execute("CREATE TABLE example (value INTEGER)")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        watch = DatabaseHashWatch(path, expect_write=False)
        connection.execute("INSERT INTO example VALUES (1)")
        connection.commit()
        with pytest.raises(DatabaseIsolationError, match="unexpected"):
            watch.finish()
    finally:
        connection.close()


def test_hash_guard_detects_rollback_journal_change(isolated_environment):
    from orbix.database_safety import DatabaseHashWatch, DatabaseIsolationError

    path = isolated_environment / "watched.sqlite3"
    path.write_bytes(b"database")
    watch = DatabaseHashWatch(path, expect_write=False)
    Path(f"{path}-journal").write_bytes(b"journal")
    with pytest.raises(DatabaseIsolationError, match="unexpected"):
        watch.finish()


@pytest.mark.database_read_only(purpose="Exercise reporting of a read-only database")
def test_runner_watches_a_read_only_database(tmp_path):
    path = tmp_path / "read-only.sqlite3"
    path.touch()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT 1").fetchone() == (1,)


@pytest.mark.database_writes(purpose="Exercise reporting of an expected database write")
def test_runner_watches_an_expected_database_write(tmp_path):
    path = tmp_path / "written.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE example (value INTEGER)")
