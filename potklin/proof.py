"""Replay the checks on what would really reach the workspace, and tie the answer to that exact state."""
from . import checks as acceptance
from . import tree
from .checks import HEAVY_DIRS, NEVER_WALKED
from .mods import Workspace
from .staging import dependency_stamps, manifest, stamp

# Rewritten by test runners on every run, and never brought back.
CACHES = frozenset(NEVER_WALKED | {".potklin"})
HARMLESS = {".coverage"}


def observed(root):
    """Everything a check could create or alter: content where the file would be compared, a stamp elsewhere."""
    seen = manifest(root)
    for relative, path in tree.walk(root, CACHES):
        if relative not in seen and not tree.is_link(path):
            seen[relative] = stamp(path)
    return seen


def prove(stage, specs, commands_for):
    """Return (doubts, binding). No doubt means the checks hold on exactly the files in the binding."""
    # Taken before the copy, so a dependency that changes while it is made counts as changed.
    dependencies = dependency_stamps(stage.source)
    trial = stage.rehearse()
    try:
        # Taken from the copy the checks run on: apply then refuses any byte that differs from it.
        binding = {"source": trial.state["baseline"], "dependencies": dependencies, "delta": trial.proposal()}
        workspace = Workspace(trial.tree)
        files = [c for c in specs if c.kind != "command"]
        runs = [c for c in specs if c.kind == "command"]
        before = observed(trial.tree)
        # Before any command runs: a file check must hold on the files themselves, not on something generated.
        results = acceptance.evaluate(files, workspace)
        results += acceptance.evaluate(runs, workspace, commands_for(trial.tree)) if runs else []
        # And afterwards: a command must not have broken them.
        results += acceptance.evaluate(files, workspace)
        failing = list(dict.fromkeys(r["check"] for r in results if not r["passed"]))
        doubts = []
        if failing:
            doubts.append("on a fresh copy holding only the changes to bring back, these checks fail: " + ", ".join(failing))
        effects = tree.changes(before, observed(trial.tree))
        touched = sorted(set(effects["created"] + effects["modified"] + effects["deleted"]) - HARMLESS)
        if touched:
            doubts.append("replaying the checks created or changed files, so they may rest on what is not brought back: "
                          + ", ".join(touched))
        return doubts, binding
    finally:
        trial.discard()
