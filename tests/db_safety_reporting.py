import os
import stat
from pathlib import Path

_SQLITE_HEADER = b"SQLite format 3\x00"
_REPARSE_POINT = 0x400


def scan_database_files(root, registered):
    """Return SQLite files under root that were never registered; links and unreadable entries are errors."""
    registered = {os.path.normcase(path) for path in registered}
    unregistered, errors = [], []

    def walk_error(error):
        errors.append(f"{error.filename}: {error.strerror}")

    for directory, subdirectories, files in os.walk(root, onerror=walk_error):
        for name in [*subdirectories, *files]:
            path = Path(directory, name)
            try:
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
                    errors.append(f"{path}: link or reparse point")
                    if name in subdirectories:
                        subdirectories.remove(name)
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink != 1:
                        errors.append(f"{path}: hard-linked file")
                        continue
                    with path.open("rb") as file:
                        is_sqlite = file.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
                    if is_sqlite and os.path.normcase(str(path)) not in registered:
                        unregistered.append(str(path))
            except OSError as error:
                errors.append(f"{path}: {error.strerror or error}")
    return {"unregistered": sorted(unregistered), "errors": sorted(errors)}
