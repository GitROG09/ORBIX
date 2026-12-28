import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SQLITE_HEADER = b"SQLite format 3\x00"
NESTED_RUNNER = (
    "import importlib.util, pytest, sys\n"
    "spec = importlib.util.spec_from_file_location('orbix_test_plugin', sys.argv[1])\n"
    "plugin = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(plugin)\n"
    "raise SystemExit(pytest.main(['-q', '-p', 'no:cacheprovider', sys.argv[2]], plugins=[plugin]))\n"
)
CHILD_WRITE = (
    "import sqlite3, sys\n"
    "c = sqlite3.connect(sys.argv[1]); c.execute('CREATE TABLE t (x INTEGER)'); c.commit(); c.close()\n"
)
NESTED_CASES = {
    "clean": ("""
@pytest.mark.database_writes(purpose="Create a database")
def test_case(tmp_path):
    with sqlite3.connect(tmp_path / "db.sqlite3") as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
""", 0, "Database safety report: COMPLETE"),
    "missing_expectation": ("""
def test_case(tmp_path):
    with sqlite3.connect(tmp_path / "db.sqlite3") as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
""", 1, "Missing database write expectation"),
    "read_only_change": ("""
@pytest.mark.database_read_only(purpose="Must not change")
def test_case(tmp_path):
    with sqlite3.connect(tmp_path / "db.sqlite3") as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
""", 1, "Read-only test changed disposable database"),
    "abnormal_child_exit": ("""
def test_case(tmp_path, register_test_database):
    path = register_test_database(tmp_path / "db.sqlite3", purpose="Child writes then exits abruptly", expectation="writes")
    code = CHILD_WRITE + "import os; os._exit(9)\\n"
    assert subprocess.run([sys.executable, "-c", code, str(path)]).returncode == 9
""", 0, "Database safety report: COMPLETE"),
    "running_child": ("""
def test_case():
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
""", 1, "Subprocesses still running when their test finished: 1"),
    "unregistered_file": ("""
def test_case(tmp_path):
    (tmp_path / "raw.db").write_bytes(b"SQLite format 3\\x00" + bytes(84))
""", 1, "Unregistered SQLite files: 1"),
    "open_sidecar": ("""
def test_case(tmp_path, register_test_database):
    path = register_test_database(tmp_path / "db.sqlite3", purpose="Leaves a journal behind", expectation="writes")
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
    Path(f"{path}-journal").write_bytes(b"unrecovered")
""", 1, "Databases with open or unrecovered sidecars: 1"),
    "unfinished_watch": ("""
def test_case(tmp_path, register_test_database):
    register_test_database(tmp_path / "a.sqlite3", purpose="Cannot be hashed", expectation="writes")
    register_test_database(tmp_path / "b.sqlite3", purpose="Cannot be hashed", expectation="writes")
    os.environ["ORBIX_TEST_ROOT"] = str(tmp_path)
""", 1, "Database watches that could not be finished: 2"),
}


@pytest.mark.parametrize("case", NESTED_CASES)
def test_nested_session_report_gate(isolated_environment, case):
    body, expected_code, expected_text = NESTED_CASES[case]
    module = isolated_environment / f"case_{case}.py"
    module.write_text(
        "import os, sqlite3, subprocess, sys\nfrom pathlib import Path\nimport pytest\n"
        f"CHILD_WRITE = {CHILD_WRITE!r}\n" + body, encoding="utf-8",
    )
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    result = subprocess.run(
        [sys.executable, "-c", NESTED_RUNNER, str(Path(__file__).parent / "conftest.py"), str(module)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == expected_code, result.stdout + result.stderr
    assert expected_text in result.stdout
    (report_path,) = isolated_environment.glob("database-hashes-*.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["summary"]["complete"] is (expected_code == 0)
    if case == "abnormal_child_exit":
        (child,) = report["subprocesses"]
        assert (child["returncode"], child["outcome"]) == (9, "exited_nonzero")
        (record,) = report["records"]
        assert record["changed"] and record["final_sha256"] and record["open_sidecars"] == []


def test_nested_session_in_the_parent_root_is_refused(tmp_path):
    module = tmp_path / "case_nested.py"
    module.write_text("def test_case():\n    pass\n", encoding="utf-8")
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    result = subprocess.run(
        [sys.executable, "-c", NESTED_RUNNER, str(Path(__file__).parent / "conftest.py"), str(module)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert "nested test session must use its own disposable root" in result.stderr


def test_scan_reports_unregistered_sqlite_files_and_links(isolated_environment):
    from db_safety_reporting import scan_database_files

    registered = isolated_environment / "registered.db"
    registered.write_bytes(SQLITE_HEADER + bytes(84))
    truncated = isolated_environment / "truncated.db"
    truncated.write_bytes(SQLITE_HEADER)
    (isolated_environment / "unrelated").write_bytes(b"not a database")
    outside = isolated_environment.parent / "outside"
    outside.write_bytes(SQLITE_HEADER)
    link = isolated_environment / "alias"
    try:
        os.link(outside, link)
    except OSError as error:
        pytest.skip(f"Cannot create a file hard link: {error}")

    result = scan_database_files(isolated_environment, [str(registered)])

    assert result["unregistered"] == [str(truncated)]
    assert result["errors"] == [f"{link}: hard-linked file"]


def test_registration_requires_explicit_purpose_and_expectation(tmp_path, register_test_database):
    database = tmp_path / "declared.sqlite3"
    with pytest.raises(ValueError):
        register_test_database(database, purpose="", expectation="writes")
    with pytest.raises(ValueError):
        register_test_database(database, purpose="Test fixture", expectation="unknown")
    with pytest.raises(ValueError):
        register_test_database(database, purpose="Test fixture", expectation="exempt")
    assert register_test_database(database, purpose="Test fixture", expectation="writes") == database


def test_subprocess_may_open_only_declared_databases(tmp_path, register_test_database):
    declared = register_test_database(
        tmp_path / "declared.sqlite3", purpose="Written by a subprocess", expectation="writes",
    )
    written = subprocess.run([sys.executable, "-c", CHILD_WRITE, str(declared)], capture_output=True, text=True)
    assert written.returncode == 0, written.stderr
    undeclared = tmp_path / "undeclared.sqlite3"
    for opener in ("sqlite3.connect", "sqlite3.Connection"):
        code = f"import sqlite3, sys\ntry:\n {opener}(sys.argv[1])\nexcept Exception as e:\n print(type(e).__name__)\n"
        result = subprocess.run([sys.executable, "-c", code, str(undeclared)], capture_output=True, text=True)
        assert "DatabaseIsolationError" in result.stdout, result.stderr
    assert not undeclared.exists()
    with sqlite3.connect(declared) as connection:
        assert connection.execute("SELECT COUNT(*) FROM t").fetchone() == (0,)
