"""Content snapshots of a workspace tree, to see what changed outside the file tools."""
import hashlib
import os
from pathlib import Path
from .checks import HEAVY_DIRS, NEVER_WALKED

MAX_FILES = 50000
MAX_BYTES = 536_870_912
SKIPPED = frozenset(NEVER_WALKED | HEAVY_DIRS | {".potklin"})


class TreeTooLarge(ValueError):
    pass


def is_link(path):
    return os.path.islink(path) or os.path.isjunction(path)


def fingerprint_file(path):
    if is_link(path):
        return "link:" + os.readlink(path)
    if not os.path.isfile(path):
        return "special"
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def walk(root, skipped=SKIPPED):
    """Yield (relative posix path, Path) for every file and link, never following a link."""
    root = Path(root)

    def fail(error):
        raise error

    for base, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        links = [d for d in dirs if is_link(Path(base, d))]
        dirs[:] = sorted(d for d in dirs if d not in skipped and d not in links)
        for name in sorted(names + links):
            path = Path(base, name)
            yield path.relative_to(root).as_posix(), path


def snapshot(root, skipped=SKIPPED, max_files=MAX_FILES, max_bytes=MAX_BYTES):
    entries, total = {}, 0
    for relative, path in walk(root, skipped):
        total += path.lstat().st_size
        if len(entries) >= max_files or total > max_bytes:
            raise TreeTooLarge(f"workspace exceeds {max_files} files or {max_bytes} bytes")
        try:
            entries[relative] = fingerprint_file(path)
        except PermissionError:
            entries[relative] = "unreadable"
    return entries


def changes(before, after):
    return {"created": sorted(after.keys() - before.keys()),
            "modified": sorted(k for k in before.keys() & after.keys() if before[k] != after[k]),
            "deleted": sorted(before.keys() - after.keys())}
