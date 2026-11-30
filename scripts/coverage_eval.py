"""Are the criteria a model writes any good? Measured apart from any agent run.

For each task the model writes criteria from the broken starting files, as in a mission. They then judge two known
versions: the reference solution, where a failure is a false rejection (or a real gap in the reference), and the
broken start, where passing is a miss. Held-out and fresh tasks only. The author of the mechanism knows these
tasks, so this is not a blind evaluation.
"""
import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from potklin import coverage
from potklin.app import governed
from potklin.mods import Workspace
from potklin.ollama import Ollama
from potklin.watchdog import ResourceSuspend
from scripts.agent_eval import TASKS, prepare, solve
from scripts.agent_eval_fresh import FRESH
from scripts.agent_eval_heldout import HELDOUT
from scripts.bench_watch import STOPPED, watching
from scripts.coverage_unseen import UNSEEN


def runner(root):
    def run_python(argv):
        return subprocess.run([sys.executable, "-B", *argv], cwd=root, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60).stdout

    return run_python


def judge(criteria, root):
    return coverage.report(criteria, coverage.execute(criteria["cases"], runner(root)))


def evaluate(name, task, model, workdir):
    root = Path(workdir, "workspace")
    root.mkdir()
    prepare(task, root)
    files = [p for p in task["scope"] if p.endswith(".py")]
    found = coverage.targets(Workspace(root), files)
    if not found:
        return {"task": name, "skipped": "no documented function in scope"}
    wanted = coverage.requirements(found, task["request"])
    started = time.monotonic()
    criteria = coverage.generate(model, found, wanted)
    criteria, _ = coverage.drop_shape_conflicts(criteria, coverage.execute(criteria["cases"], runner(root)))
    row = {"task": name, "requirements": len(wanted), "cases": len(criteria["cases"]),
           "rejected_cases": criteria["rejected"], "contested": len(criteria["contested"]), "weak": criteria["weak"],
           "unconfirmed": criteria["unconfirmed"], "shape_dropped": criteria["shape_dropped"],
           "derived_cases": sum(c["origin"].startswith("property") for c in criteria["cases"]),
           "generation_s": round(time.monotonic() - started, 1)}
    if not criteria["cases"]:
        return {**row, "reference": "not_assessed", "broken": "not_assessed"}
    broken = judge(criteria, root)
    solve(task, root)
    reference = judge(criteria, root)
    row.update(reference=reference["status"], reference_failed=reference["failed_total"],
               uncovered=len(reference["uncovered"]), broken=broken["status"], broken_failed=broken["failed_total"],
               # Kept in full so each disagreement with the reference can be read and attributed.
               disagreements=[{k: f[k] for k in ("requirement", "call", "args", "expect", "got", "origin")}
                              for f in reference["failed"]], texts=reference["texts"])
    return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--profiles", help="placement profiles; with this the resource manager is used")
    parser.add_argument("--set", choices=["agent", "unseen"], default="agent")
    parser.add_argument("--tasks", nargs="+")
    parser.add_argument("--variant", type=int, default=7)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    client = Ollama(args.model, context=16384, timeout=900)
    model = governed(client, args.profiles, 1024) if args.profiles else client
    builders = {f.__name__: f for f in UNSEEN} if args.set == "unseen" else TASKS
    names = args.tasks or list(builders if args.set == "unseen" else [f.__name__ for f in (*HELDOUT, *FRESH)])
    rows, stopped = [], None
    release = getattr(model, "release", None)
    try:
        with watching() as watch:
            watch.admit()
            watch.guard(client)
            for name in names:
                watch.between(release)
                with tempfile.TemporaryDirectory() as workdir:
                    try:
                        row = evaluate(name, builders[name](args.variant), model, workdir)
                    except ResourceSuspend:
                        raise
                    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
                        row = {"task": name, "error": f"{type(error).__name__}: {error}"[:300]}
                rows.append(row)
                with open(args.out, "a", encoding="utf-8") as out:
                    print(json.dumps(row), file=out)
                print(json.dumps({k: row.get(k) for k in ("task", "requirements", "cases", "reference",
                                                          "reference_failed", "broken", "broken_failed", "skipped",
                                                          "error")}), flush=True)
    except ResourceSuspend as error:
        stopped = str(error)
    finally:
        # A bench refused at the start loaded nothing: release only what a run may hold.
        if release is not None and rows:
            release()
    judged = [r for r in rows if r.get("reference") not in (None, "not_assessed")]
    print(json.dumps({"summary": "coverage_eval", "stopped": stopped, "tasks": len(rows), "judged": len(judged),
                      "reference_rejected": sum(r["reference"] == "failed" for r in judged),
                      "broken_detected": sum(r["broken"] == "failed" for r in judged),
                      "reference_fully_covered": sum(r["reference"] == "passed" for r in judged)}))
    return STOPPED if stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
