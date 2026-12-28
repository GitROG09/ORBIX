import json
import os
import sqlite3
import sqlite3.dbapi2
import sys
import _sqlite3

if os.environ.get("ORBIX_TEST_MODE") == "1":
    from orbix.database_safety import DatabaseIsolationError, validate_database_path

    _connect = sqlite3.connect

    def _check(database):
        if database == ":memory:":
            return database
        path = validate_database_path(database)
        # A pytest session in this process registers its own databases; other test
        # subprocesses may open only databases the parent declared before starting them.
        if os.environ.get("ORBIX_TEST_SESSION_PID") != str(os.getpid()):
            declared = {os.path.normcase(item) for item in json.loads(os.environ.get("ORBIX_TEST_DECLARATIONS", "{}"))}
            if os.path.normcase(str(path)) not in declared:
                raise DatabaseIsolationError("A subprocess database must be declared by the parent test first.")
        return str(path)

    def _guarded_connect(database, *args, **kwargs):
        return _connect(_check(database), *args, **kwargs)

    def _audit_sqlite_open(event, args):
        if event == "sqlite3.connect":
            _check(args[0])

    sys.addaudithook(_audit_sqlite_open)
    sqlite3.connect = sqlite3.dbapi2.connect = _sqlite3.connect = _guarded_connect
