"""Run a mission on a copy of the workspace, then bring its changes back as one recoverable step.

The copy isolates changes, not processes: only a sandbox stops a command from writing elsewhere.
"""
import hashlib
import json
import os
import shutil
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from . import tree
from .checkpoint import keyer
from .checks import HEAVY_DIRS, NEVER_WALKED
from .edits import write_atomic
from .mods import Workspace, is_protected_name

MAX_COPY_FILES = 100000
MAX_COPY_BYTES = 2_147_483_648
NOT_COPIED = frozenset(NEVER_WALKED - {".git"} | {".potklin"})
# Compared and brought back. The rest is copied for the commands to use, and never written back.
UNTRACKED = frozenset(NEVER_WALKED | HEAVY_DIRS | {".potklin"})
# A phase that never finished, and where recovering it leads.
UNFINISHED = {"applying": "open", "undoing": "undone"}


def is_secret(relative):
    return any(is_protected_name(part) and part.casefold() != ".git" for part in relative.split("/"))


def manifest(root):
    entries = tree.snapshot(root, UNTRACKED, MAX_COPY_FILES, MAX_COPY_BYTES)
    return {path: digest for path, digest in entries.items() if not is_secret(path)}


def stamp(path):
    info = path.lstat()
    return f"stamp:{info.st_size}:{info.st_mtime_ns}"


def dependency_stamps(root):
    """The dependency folders are too large to compare by content, yet a proof may rest on them."""
    return {relative: stamp(path) for relative, path in tree.walk(root, frozenset(NEVER_WALKED | {".potklin"}))
            if HEAVY_DIRS & set(relative.split("/")[:-1])}


def differing(before, after):
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


@contextmanager
def workspace_lock(home, source):
    """One Potklin at a time may prove and write a given workspace. It cannot stop other programs: apply
    compares the files again for that."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(str(Path(source).resolve()))
    file = home / ("lock-" + hashlib.sha256(key.encode()).hexdigest()[:32])
    try:
        handle = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as error:
        raise RuntimeError(f"another potklin is writing this workspace; if it crashed, delete {file}") from error
    try:
        os.write(handle, str(os.getpid()).encode())
        yield
    finally:
        os.close(handle)
        file.unlink(missing_ok=True)


def save_json(file, value):
    write_atomic(file, json.dumps(value, ensure_ascii=False, indent=1).encode("utf-8"))


class Stage:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.tree = self.folder / "tree"
        self.backup = self.folder / "backup"
        self.state = json.loads((self.folder / "state.json").read_text(encoding="utf-8"))
        self.source = Path(self.state["source"])

    @property
    def temporary(self):
        return f".potklin-{self.id}-"

    @property
    def id(self):
        return self.folder.name

    def save(self, **updates):
        self.state.update(updates)
        save_json(self.folder / "state.json", self.state)

    @classmethod
    def create(cls, source, home, clean=False):
        """With clean, repository data is left out too: required before a sandbox may mount the copy."""
        source = Path(source).resolve(strict=True)
        home = Path(home).resolve()
        if home.is_relative_to(source):
            raise ValueError("the staging folder cannot live inside the workspace")
        folder = home / uuid.uuid4().hex
        (folder / "tree").mkdir(parents=True)
        try:
            skipped = copy_tree(source, folder / "tree", clean)
            baseline = manifest(folder / "tree")
            if manifest(source) != {**baseline, **{p: v for p, v in manifest(source).items() if p in skipped}}:
                raise ValueError("the workspace changed while it was being copied; try again")
        except BaseException:
            shutil.rmtree(folder, onexc=force_remove)
            raise
        save_json(folder / "state.json", {"source": str(source), "phase": "open", "baseline": baseline,
                                          "clean": clean, "skipped": sorted(skipped), "mission": None,
                                          "journal": [], "new_dirs": []})
        return cls(folder)

    @classmethod
    def open(cls, home, identifier):
        if len(identifier) != 32 or any(c not in "0123456789abcdef" for c in identifier):
            raise ValueError("invalid stage id")
        folder = Path(home) / identifier
        if not (folder / "state.json").is_file():
            raise ValueError("unknown stage")
        return cls(folder)

    def delta(self):
        return tree.changes(self.state["baseline"], manifest(self.tree))

    def rehearse(self):
        """A fresh copy of the source plus only what apply would bring back.

        The checks must pass there: whatever else the mission's copy holds never reaches the workspace.
        """
        trial = Stage.create(self.source, self.folder.parent, self.state.get("clean", False))
        delta = self.delta()
        for path in delta["deleted"] + delta["modified"]:
            (trial.tree / path).unlink(missing_ok=True)
            prune((trial.tree / path).parent, trial.tree)
        for path in delta["created"] + delta["modified"]:
            if not tree.is_link(self.tree / path):
                target = trial.tree / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.tree / path, target)
        return trial

    def clashes(self, paths, current, leaving):
        """Source files the disk would treat as one of the paths although they are spelled differently."""
        key = keyer(self.source)
        spelled = {}
        for name in current:
            spelled.setdefault(key(name), []).append(name)
        return {other for path in paths for other in spelled.get(key(path), []) if other != path and other not in leaving}

    def proposal(self):
        """The content apply would give each file it touches, None for a removal."""
        staged = manifest(self.tree)
        delta = tree.changes(self.state["baseline"], staged)
        return {p: staged.get(p) for p in delta["created"] + delta["modified"] + delta["deleted"]}

    def apply(self, proven=None):
        """Bring the stage back. All or nothing: any file edited meanwhile in the source blocks everything.

        With `proven`, the binding of a proof, nothing at all may differ from the state it was made on.
        """
        self.require("open")
        if proven is not None:
            moved = differing(proven["source"], manifest(self.source))
            stale = differing(proven["dependencies"], dependency_stamps(self.source))
            if moved or stale:
                return {"applied": [], "conflicts": sorted(moved + stale), "refused": []}
            swapped = differing(proven["delta"], self.proposal())
            if swapped:
                return {"applied": [], "conflicts": [], "refused": swapped}
        baseline, staged = self.state["baseline"], manifest(self.tree)
        current = manifest(self.source)
        delta = tree.changes(baseline, staged)
        paths = sorted(delta["created"] + delta["modified"] + delta["deleted"])
        unusable = [p for p in paths if staged.get(p, "").startswith("link:") or staged.get(p) in {"special", "unreadable"}
                    or baseline.get(p, "").startswith("link:")]
        conflicts = {p for p in paths if current.get(p) != baseline.get(p) and current.get(p) != staged.get(p)}
        conflicts = sorted(conflicts | self.clashes(paths, current, set(delta["deleted"])))
        for path in paths:
            try:
                Workspace(self.source).path(path)
            except PermissionError:
                unusable.append(path)
        if conflicts or unusable:
            return {"applied": [], "conflicts": conflicts, "refused": sorted(set(unusable))}
        self.record(paths, current, staged)
        self.save(phase="applying")
        steps = [(e["path"], e["after"], e["before"]) for e in self.state["journal"]]
        try:
            self.write(steps, {path: (self.tree / path, None) for path in paths})
        except OSError as error:
            restored = self.recover()
            raise OSError(f"apply failed and was undone ({restored}): {error}") from error
        self.save(phase="applied")
        outcome = {"applied": paths, "conflicts": [], "refused": []}
        if proven is not None:
            expected = {**proven["source"], **proven["delta"]}
            expected = {path: content for path, content in expected.items() if content is not None}
            outcome["changed_during_apply"] = sorted(
                differing(expected, manifest(self.source))
                + differing(proven["dependencies"], dependency_stamps(self.source)))
        return outcome

    def record(self, paths, before, after):
        """Back up every original before the first write, so an interrupted apply can be undone."""
        if self.backup.exists():
            shutil.rmtree(self.backup, onexc=force_remove)
        self.backup.mkdir()
        journal, new_dirs = [], set()
        for number, path in enumerate(paths):
            entry = {"path": path, "before": before.get(path), "after": after.get(path), "copy": None, "mode": None}
            if entry["before"] is not None:
                original = self.source / path
                shutil.copyfile(original, self.backup / str(number))
                entry["copy"], entry["mode"] = str(number), stat.S_IMODE(original.stat().st_mode)
                if tree.fingerprint_file(self.backup / str(number)) != entry["before"]:
                    raise ValueError("file changed while it was backed up: " + path)
            if entry["after"] is not None:
                new_dirs.update(p.as_posix() for p in Path(path).parents
                                if p.parts and not (self.source / p).is_dir())
            journal.append(entry)
        self.save(journal=journal, new_dirs=sorted(new_dirs))

    def write(self, steps, origin, force=False):
        """Each step is (path, wanted content or None, content expected there now).

        Everything is checked before the first removal. Removals come first: a case-only rename or a
        file replacing a folder needs that order.
        """
        ours = {path for path, _, _ in steps}
        removals = []
        for path, wanted, expected in steps:
            # Refuses a path that became a link, so neither chmod nor unlink can reach outside.
            Workspace(self.source).path(path)
            target = self.source / path
            if not target.is_file():
                continue
            if target.name not in os.listdir(target.parent):
                # The disk matched another spelling. Ours when the journal holds it, as in a case-only rename.
                actual = next(n for n in os.listdir(target.parent) if n.casefold() == target.name.casefold()
                              or os.path.samefile(target.parent / n, target))
                if (Path(path).parent / actual).as_posix() in ours:
                    continue
                raise OSError("another file is in the way of " + path)
            if not force and tree.fingerprint_file(target) not in (expected, wanted):
                raise OSError("changed meanwhile: " + path)
            removals.append(target)
        for target in removals:
            os.chmod(target, stat.S_IWRITE | stat.S_IMODE(target.stat().st_mode))
            target.unlink()
            prune(target.parent, self.source)
        for path, wanted, _ in steps:
            if wanted is None:
                continue
            target = Workspace(self.source).path(path)
            if (self.source / path).exists():
                raise OSError("appeared meanwhile: " + path)
            target.parent.mkdir(parents=True, exist_ok=True)
            file, mode = origin[path]
            data = file.read_bytes()
            mode = stat.S_IMODE(file.stat().st_mode) if mode is None else mode
            write_atomic(target, data, prefix=self.temporary)
            os.chmod(target, mode)
            if tree.fingerprint_file(target) != wanted:
                raise OSError("written file does not match: " + path)

    def clean(self):
        """Remove what an interrupted write leaves around its files: temporary files and empty new folders."""
        folders = {parent for e in self.state["journal"] for parent in Path(e["path"]).parents}
        for relative in folders:
            folder = self.source / relative
            if folder.is_dir():
                for leftover in folder.glob(self.temporary + "*"):
                    if leftover.is_file() and not tree.is_link(leftover):
                        leftover.unlink()
        for name in sorted(self.state["new_dirs"], key=len, reverse=True):
            folder = Workspace(self.source).path(name)
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()

    def restore(self, entries, force=False):
        self.clean()
        origin = {e["path"]: (self.backup / e["copy"], e["mode"]) for e in entries if e["copy"] is not None}
        self.write([(e["path"], e["before"], e["after"]) for e in entries], origin, force)
        self.clean()

    def recover(self):
        """Finish going back after an interrupted apply or undo. Files someone changed since are left alone."""
        started = self.state["phase"]
        if started not in UNFINISHED:
            raise ValueError(f"stage is {started}; there is nothing to recover")
        current = manifest(self.source)
        ours = [e for e in self.state["journal"] if current.get(e["path"]) in (e["after"], None, e["before"])]
        foreign = sorted(e["path"] for e in self.state["journal"] if e not in ours)
        self.restore([e for e in ours if current.get(e["path"]) != e["before"]])
        now = manifest(self.source)
        incomplete = sorted(e["path"] for e in self.state["journal"] if now.get(e["path"]) != e["before"])
        self.save(phase=started if incomplete else UNFINISHED[started])
        return {"incomplete": incomplete, "foreign": foreign}

    def undo(self, force=False):
        """Put back what the source held before the apply."""
        self.require("applied")
        current = manifest(self.source)
        entries = self.state["journal"]
        conflicts = {e["path"] for e in entries if current.get(e["path"]) not in (e["after"], e["before"])}
        paths = [e["path"] for e in entries]
        conflicts = sorted(conflicts | self.clashes(paths, current, set(paths)))
        if conflicts and not force:
            return {"restored": [], "conflicts": conflicts, "incomplete": sorted(paths)}
        self.save(phase="undoing")
        self.restore([e for e in entries if current.get(e["path"]) != e["before"]], force)
        now = manifest(self.source)
        incomplete = sorted(e["path"] for e in entries if now.get(e["path"]) != e["before"])
        self.save(phase="undone" if not incomplete else "undoing")
        return {"restored": sorted(p for p in paths if p not in incomplete), "conflicts": conflicts,
                "incomplete": incomplete}

    def discard(self, force=False):
        if self.state["phase"] in UNFINISHED and not force:
            raise ValueError("a write to the workspace was interrupted; recover it first, the backups are the only copy")
        shutil.rmtree(self.folder, onexc=force_remove)

    def require(self, phase):
        if self.state["phase"] != phase:
            raise ValueError(f"stage is {self.state['phase']}, expected {phase}")


def force_remove(function, path, error):
    """Git marks its objects read-only, which stops Windows from deleting them."""
    if not isinstance(error, PermissionError):
        raise error
    os.chmod(path, stat.S_IWRITE)
    function(path)


def prune(folder, root):
    while folder != root and folder.is_relative_to(root) and folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()
        folder = folder.parent


def copy_tree(source, destination, clean=False):
    """Copy without secrets and without following links. Returns the relative paths left out."""
    skipped, count, total = set(), 0, 0
    for relative, path in tree.walk(source, NOT_COPIED):
        private = clean and any(is_protected_name(part) for part in relative.split("/"))
        if private or is_secret(relative) or tree.is_link(path) or not path.is_file():
            skipped.add(relative)
            continue
        count, total = count + 1, total + path.stat().st_size
        if count > MAX_COPY_FILES or total > MAX_COPY_BYTES:
            raise ValueError(f"workspace too large to stage: over {MAX_COPY_FILES} files or {MAX_COPY_BYTES} bytes")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target, follow_symlinks=False)
    return skipped
