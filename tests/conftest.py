import json
import os
import shutil
import sqlite3
import sqlite3.dbapi2
import subprocess
import sys
import tempfile
import _sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

_MARKER = ".orbix-disposable-test-root"
_EXPECTATIONS = ("read_only", "writes", "exempt")


def _bootstrap_test_environment():
    os.environ["ORBIX_TEST_MODE"] = "1"
    if "ORBIX_TEST_ROOT" not in os.environ:
        root = Path(tempfile.mkdtemp(prefix="orbix-test-")).resolve()
        (root / _MARKER).write_text("ORBIX disposable test root\n", encoding="utf-8")
        os.environ["ORBIX_TEST_ROOT"] = str(root)
    from orbix.database_safety import approved_test_root, validate_database_path

    root = approved_test_root()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    if "ORBIX_DATA_DIR" not in os.environ or worker != "main":
        data = root / f"data-{worker}"
        data.mkdir(exist_ok=True)
        os.environ["ORBIX_DATA_DIR"] = str(data)
    validate_database_path(Path(os.environ["ORBIX_DATA_DIR"]) / "orbix.sqlite3")
    outer_root = os.environ.get("ORBIX_TEST_SESSION_ROOT")
    if outer_root and Path(outer_root).resolve() == root and os.environ.get("ORBIX_TEST_SESSION_PID") != str(os.getpid()):
        from orbix.database_safety import DatabaseIsolationError

        raise DatabaseIsolationError("A nested test session must use its own disposable root.")
    os.environ["ORBIX_TEST_SESSION_ROOT"] = str(root)
    os.environ["ORBIX_TEST_SESSION_PID"] = str(os.getpid())
    startup = Path(__file__).parent / "python_startup"
    pythonpath = [str(startup), str(Path(__file__).parent), str(Path(__file__).parent.parent)]
    if os.environ.get("PYTHONPATH"):
        pythonpath.append(os.environ["PYTHONPATH"])
    os.environ["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return root


_TEST_ROOT = _bootstrap_test_environment()
_CONNECT = sqlite3.connect
_POPEN = subprocess.Popen
_current_item = None
_current_watches = None
_current_declarations = None
_records = []
_pending_children = []
_child_records = []
_unfinished = []
_unattributed_opens = set()
_isolated_tests = set()


def _registration(purpose, expectation, reason=None, scope=None):
    return {
        "owner": _current_item.nodeid, "process_id": os.getpid(), "purpose": purpose,
        "expectation": expectation, "registered_at": datetime.now(timezone.utc).isoformat(),
        "exemption_reason": reason, "exemption_scope": scope,
    }


@pytest.fixture
def register_test_database():
    from orbix.database_safety import DatabaseHashWatch, validate_database_path

    def register(path, *, purpose, expectation, reason=None, scope=None):
        if not isinstance(purpose, str) or not purpose.strip():
            raise ValueError("A database purpose is required.")
        if expectation not in _EXPECTATIONS:
            raise ValueError("An explicit database expectation is required.")
        if expectation == "exempt" and (
            not isinstance(reason, str) or not reason.strip()
            or not isinstance(scope, str) or not scope.strip()
        ):
            raise ValueError("An exemption requires a reason and scope.")
        resolved = validate_database_path(path)
        if resolved in _current_watches:
            raise ValueError("A database must be registered once, before it is opened.")
        _current_watches[resolved] = (
            DatabaseHashWatch(resolved, expect_write=True), _registration(purpose, expectation, reason, scope),
        )
        _current_declarations[str(resolved)] = expectation
        os.environ["ORBIX_TEST_DECLARATIONS"] = json.dumps(_current_declarations)
        return resolved

    return register


@pytest.fixture
def isolated_environment(monkeypatch):
    """A separate approved root for framework self-tests; it is excluded from the session scan and removed."""
    base = Path(tempfile.mkdtemp(prefix="orbix-selftest-")).resolve()
    root = base / "approved"
    (root / "data").mkdir(parents=True)
    (root / _MARKER).write_text("ORBIX disposable test root\n", encoding="utf-8")
    monkeypatch.setenv("ORBIX_TEST_ROOT", str(root))
    monkeypatch.setenv("ORBIX_DATA_DIR", str(root / "data"))
    _isolated_tests.add(_current_item.nodeid)
    yield root
    # Finish while the isolated root is still approved and present.
    _finish_test()
    shutil.rmtree(base)


def _observe_sqlite_open(database):
    from orbix.database_safety import DatabaseHashWatch, validate_database_path

    if database == ":memory:":
        return database
    path = validate_database_path(database)
    if _current_watches is None:
        _unattributed_opens.add(str(path))
    elif path not in _current_watches:
        marker = _current_item.get_closest_marker("database_read_only") or _current_item.get_closest_marker("database_writes")
        expectation = (
            "read_only" if marker and marker.name == "database_read_only"
            else "writes" if marker else "unspecified"
        )
        _current_watches[path] = (
            DatabaseHashWatch(path, expect_write=True),
            _registration(marker.kwargs.get("purpose") if marker else None, expectation),
        )
    return str(path)


def _guarded_connect(database, *args, **kwargs):
    return _CONNECT(_observe_sqlite_open(database), *args, **kwargs)


def _audit_sqlite_open(event, args):
    if event == "sqlite3.connect":
        _observe_sqlite_open(args[0])


class _TrackedPopen(_POPEN):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.orbix_owner = _current_item.nodeid if _current_item else "session"
        self.orbix_stop = None
        _pending_children.append(self)

    def terminate(self):
        self.orbix_stop = self.orbix_stop or "terminated_by_test"
        super().terminate()

    def kill(self):
        self.orbix_stop = "killed_by_test"
        super().kill()


def _settle_children(owner=None):
    for process in [p for p in _pending_children if owner is None or p.orbix_owner == owner]:
        _pending_children.remove(process)
        if process.returncode is None and process.orbix_stop:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        code = process.poll()
        program = process.args[0] if isinstance(process.args, (list, tuple)) else str(process.args).split()[0]
        _child_records.append({
            "owner": process.orbix_owner, "pid": process.pid, "program": Path(str(program)).name,
            "returncode": code,
            "outcome": "running" if code is None else process.orbix_stop or ("exited" if code == 0 else "exited_nonzero"),
        })


def _finish_test():
    """Stop-check this test's subprocesses, then hash its databases and their sidecars."""
    global _current_watches
    if _current_watches is None:
        return
    watches, _current_watches = _current_watches, None
    _settle_children(_current_item.nodeid)
    unexpected, failed = [], []
    for watch, registration in watches.values():
        try:
            record = watch.finish()
        except (OSError, RuntimeError) as error:
            _unfinished.append({**registration, "path": str(watch.path), "error": f"{type(error).__name__}: {error}"})
            failed.append(str(watch.path))
            continue
        record.pop("expect_write")
        record.update(registration)
        _records.append(record)
        if record["expectation"] == "read_only" and record["changed"]:
            unexpected.append(record["path"])
    if failed:
        raise RuntimeError(f"Could not finish database watch(es): {failed}")
    if unexpected:
        raise RuntimeError(f"Read-only test changed disposable database(s): {unexpected}")


def pytest_configure(config):
    requested = config.option.basetemp
    basetemp = Path(requested).resolve() if requested else _TEST_ROOT / f"pytest-{uuid4().hex}"
    if not basetemp.is_relative_to(_TEST_ROOT) or basetemp == _TEST_ROOT:
        raise pytest.UsageError("pytest basetemp must be inside the approved disposable test root")
    if basetemp.exists():
        raise pytest.UsageError("pytest basetemp must not already exist")
    config.option.basetemp = str(basetemp)
    config.addinivalue_line("markers", "database_read_only: fail if an opened test database changes")
    config.addinivalue_line("markers", "database_writes: the test intentionally changes its databases")
    sys.addaudithook(_audit_sqlite_open)
    sqlite3.connect = sqlite3.dbapi2.connect = _sqlite3.connect = _guarded_connect
    subprocess.Popen = _TrackedPopen


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    global _current_watches, _current_item, _current_declarations
    _current_watches, _current_item, _current_declarations = {}, item, {}
    os.environ["ORBIX_TEST_DECLARATIONS"] = "{}"
    yield
    if _current_watches:
        # The test ended without teardown, for example after an interruption.
        _unfinished.extend(
            {**registration, "path": str(path), "error": "Test ended before its databases were hashed."}
            for path, (_, registration) in _current_watches.items()
        )
    _current_watches, _current_item, _current_declarations = None, None, None
    os.environ.pop("ORBIX_TEST_DECLARATIONS", None)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    yield
    _finish_test()
    if item.get_closest_marker("database_read_only") and item.get_closest_marker("database_writes"):
        raise RuntimeError("A database test cannot be both read-only and writable.")


def pytest_sessionfinish(session, exitstatus):
    from db_safety_reporting import scan_database_files

    _settle_children()
    main = [record for record in _records if Path(record["path"]).is_relative_to(_TEST_ROOT)]
    isolated = [record for record in _records if not Path(record["path"]).is_relative_to(_TEST_ROOT)]
    scan = scan_database_files(_TEST_ROOT, [record["path"] for record in main])
    outcomes = Counter(child["outcome"] for child in _child_records)
    counts = {
        "Missing database write expectation": sum(r["expectation"] not in _EXPECTATIONS for r in _records),
        "Missing database purpose": sum(not r["purpose"] for r in _records),
        "Missing database owner": sum(not r["owner"] for r in _records),
        "Unexpected read-only database writes": sum(r["expectation"] == "read_only" and r["changed"] for r in _records),
        "Databases with open or unrecovered sidecars": sum(bool(r["open_sidecars"]) for r in _records),
        "SQLite opens outside any test": len(_unattributed_opens),
        "Subprocesses still running when their test finished": outcomes["running"],
        "Unregistered SQLite files": len(scan["unregistered"]),
        "Unscannable paths": len(scan["errors"]),
        "Database watches that could not be finished": len(_unfinished),
        "Test session interrupted": int(session.exitstatus in (pytest.ExitCode.INTERRUPTED, pytest.ExitCode.INTERNAL_ERROR)),
    }
    reasons = [f"{name}: {count}" for name, count in counts.items() if count]
    summary = {
        "complete": not reasons,
        "incomplete_reasons": reasons,
        "registered_database_count": len({r["path"] for r in main}),
        "record_count": len(main),
        "read_only": sum(r["expectation"] == "read_only" for r in main),
        "writes": sum(r["expectation"] == "writes" for r in main),
        "exempt": sum(r["expectation"] == "exempt" for r in main),
        "subprocess_count": len(_child_records),
        "subprocess_outcomes": dict(sorted(outcomes.items())),
        "isolated_self_tests": len(_isolated_tests),
        "isolated_self_test_records": len(isolated),
        "unattributed_opens": sorted(_unattributed_opens),
        "unregistered_database_paths": scan["unregistered"],
        "scan_errors": scan["errors"],
    }
    report = _TEST_ROOT / f"database-hashes-{os.getpid()}.json"
    report.write_text(json.dumps({
        "summary": summary, "records": main, "isolated_records": isolated, "unfinished": _unfinished,
        "isolated_tests": sorted(_isolated_tests), "subprocesses": _child_records,
    }, indent=2), encoding="utf-8")
    session.config._orbix_hash_report = report
    session.config._orbix_hash_summary = summary
    if reasons and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter):
    summary = getattr(terminalreporter.config, "_orbix_hash_summary", None)
    if summary is None:
        return
    write = terminalreporter.write_line
    write(f"Disposable database hash report: {terminalreporter.config._orbix_hash_report}")
    write(f"Database safety report: {'COMPLETE' if summary['complete'] else 'INCOMPLETE'}")
    for reason in summary["incomplete_reasons"]:
        write(f"  {reason}")
    write(
        f"  databases={summary['registered_database_count']} read_only={summary['read_only']} "
        f"writes={summary['writes']} exempt={summary['exempt']} subprocesses={summary['subprocess_count']} "
        f"{summary['subprocess_outcomes']} isolated_self_tests={summary['isolated_self_tests']}"
    )
