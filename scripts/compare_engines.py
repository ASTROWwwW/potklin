"""Paired comparison on one engine session: 1.0.0rc2, then the current engine in standard, auto and deep mode.

Every task and variant runs under all configurations back to back, in a rotating order, with the same step budget
and the same graders. A run that starts or ends on a saturated machine is marked invalid and, by default, stops the
campaign: its timings would mean nothing. Oracles stay outside the workspaces.

    git worktree add ../potklin-rc2 0b0a734
    python -m scripts.compare_engines --baseline ../potklin-rc2 --model <tag> --out results.jsonl
"""
import argparse
import json
import platform
import subprocess
import sys
import time
from pathlib import Path
from statistics import median
from potklin import resources
from potklin.execution import kill_tree
from potklin.ollama import Ollama
from potklin.watchdog import ResourceSuspend
from scripts.agent_eval import SUITES, TASKS
from scripts.bench_watch import STOPPED, watching

HERE = Path(__file__).resolve().parents[1]
MODES = ("standard", "auto", "deep")
# Each extra runs as its own configuration next to the plain mode, so its effect is a paired difference.
EXTRAS = {"skills": ["--skills"], "coverage": ["--coverage"], "memory": ["--memory-notes"]}


def revision(root):
    run = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True, text=True)
    return run.stdout.strip() + ("+local changes" if dirty.stdout.strip() else "")


def configurations(baseline, extras=(), extra_mode="standard", notes=None):
    configs = [("rc2", Path(baseline).resolve(), [])] if baseline else []
    configs += [(mode, HERE, ["--mode", mode]) for mode in MODES]
    for extra in extras:
        if extra == "memory" and not notes:
            raise ValueError("the memory comparison needs --memory-notes written independently of the tasks")
        flags = EXTRAS[extra] + ([str(Path(notes).resolve())] if extra == "memory" else [])
        configs.append((f"{extra_mode}+{extra}", HERE, ["--mode", extra_mode, *flags]))
    return configs


def rotated(items, turn):
    shift = turn % len(items)
    return items[shift:] + items[:shift]


def readiness(model):
    return resources.preflight(model.vram_held())


def cell_command(config, task, variant, args):
    label, _, extra = config
    argv = [sys.executable, "-m", "scripts.agent_eval", "--model", args.model, "--tasks", task, "--variants",
            str(variant), "--steps", str(args.steps), "--context", str(args.context), "--guarded", "--review",
            "--min-pass", "0", *extra]
    if label != "rc2" and args.allow_busy:
        argv.append("--allow-busy")
    return argv


def run_cell(config, task, variant, args, watch=None):
    """The memory watch is held here too: the 1.0.0rc2 checkout run as a child has none of its own."""
    label, root, _ = config
    started = time.monotonic()
    process = subprocess.Popen(cell_command(config, task, variant, args), cwd=root, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, encoding="utf-8",
                               start_new_session=sys.platform != "win32")
    try:
        while True:
            try:
                output, errors = process.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                reason = watch.dog.critical() if watch else None
                if reason:
                    raise ResourceSuspend(f"cell {label} {task} stopped: {reason}")
                if time.monotonic() - started > args.cell_timeout:
                    return {"task": task, "variant": variant, "status": "cell_timeout", "verified": False,
                            "oracle": False, "false_proof": False, "seconds": round(time.monotonic() - started, 1)}
    finally:
        if process.poll() is None:
            kill_tree(process)
            process.communicate()
    for line in output.splitlines():
        if line.startswith("{") and '"task"' in line:
            return json.loads(line)
    raise RuntimeError(f"{label} {task}: no result row (exit {process.returncode}): {errors[-800:]}")


def summarise(rows):
    """Per configuration, on valid rows only, plus the paired differences against the first configuration."""
    valid = [r for r in rows if r["valid"]]
    labels = list(dict.fromkeys(r["config"] for r in rows))
    table = {}
    for label in labels:
        own = [r for r in valid if r["config"] == label]
        solved = [r["seconds"] for r in own if r["oracle"]]
        proven = [r["seconds"] for r in own if r["oracle"] and r["verified"]]
        table[label] = {"median_seconds_to_correct_verified": median(proven) if proven else None,
                        "tokens": sum(r.get("prompt_tokens", 0) + r.get("output_tokens", 0) for r in own) or None,
                        "runs": len(own), "invalid": sum(r["config"] == label and not r["valid"] for r in rows),
                        "correct": sum(r["oracle"] for r in own),
                        "correct_and_verified": sum(r["oracle"] and r["verified"] for r in own),
                        "false_proofs": sum(r["false_proof"] for r in own),
                        "median_seconds": median(r["seconds"] for r in own) if own else None,
                        "median_seconds_when_correct": median(solved) if solved else None,
                        "model_calls": sum(r.get("model_calls") or 0 for r in own) or None}
    paired = {}
    if labels:
        base = {(r["task"], r["variant"]): r for r in valid if r["config"] == labels[0]}
        for label in labels[1:]:
            pairs = [(base[key], r) for r in valid if r["config"] == label and (key := (r["task"], r["variant"])) in base]
            paired[f"{label} against {labels[0]}"] = {
                "pairs": len(pairs), "gained": sum(b["oracle"] and not a["oracle"] for a, b in pairs),
                "lost": sum(a["oracle"] and not b["oracle"] for a, b in pairs),
                "median_time_ratio": round(median(b["seconds"] / max(a["seconds"], 0.1) for a, b in pairs), 2)
                if pairs else None}
    return {"configurations": table, "paired": paired}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--baseline", help="a checkout of 0b0a734; without it only the current engine runs")
    parser.add_argument("--suite", choices=list(SUITES), default="all")
    parser.add_argument("--tasks", nargs="+", choices=list(TASKS))
    parser.add_argument("--variants", nargs="+", type=int, default=[7, 31])
    parser.add_argument("--steps", type=int, default=25)
    parser.add_argument("--context", type=int, default=24576)
    parser.add_argument("--extras", nargs="*", choices=list(EXTRAS), default=[])
    parser.add_argument("--extra-mode", choices=MODES, default="standard")
    parser.add_argument("--memory-notes")
    parser.add_argument("--cell-timeout", type=int, default=1800)
    parser.add_argument("--out", required=True)
    parser.add_argument("--allow-busy", action="store_true",
                        help="run on a busy machine anyway; every row is then marked invalid")
    args = parser.parse_args()
    model = Ollama(args.model, timeout=30)
    tags = {m["name"]: m.get("digest") for m in model.request("/api/tags")["models"]}
    if args.model not in tags:
        parser.error("model is not installed: " + args.model)
    configs = configurations(args.baseline, args.extras, args.extra_mode, args.memory_notes)
    manifest = {"manifest": True, "model": args.model, "digest": tags[args.model], "steps": args.steps,
                "context": args.context, "revisions": {label: revision(root) for label, root, _ in configs},
                "platform": platform.platform(), "start": resources.sample(2), "time": time.time()}
    rows, turn = [], 0
    try:
        with open(args.out, "a", encoding="utf-8") as out, watching() as watch:
            watch.admit()
            print(json.dumps(manifest), file=out, flush=True)
            for variant in args.variants:
                for task in args.tasks or SUITES[args.suite]:
                    for config in rotated(configs, turn):
                        watch.between(model.unload)
                        before = readiness(model)
                        if not before["ready"] and not args.allow_busy:
                            print(json.dumps({"stopped": "machine not ready", "reasons": before["reasons"]}))
                            print(json.dumps(summarise(rows), indent=1))
                            return STOPPED
                        row = run_cell(config, task, variant, args, watch)
                        after = readiness(model)
                        row.update(config=config[0], valid=before["ready"] and after["ready"],
                                   environment={"before": before["sample"], "after": after["sample"],
                                                "reasons": before["reasons"] + after["reasons"]})
                        rows.append(row)
                        print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
                        print(json.dumps({k: row.get(k) for k in ("config", "task", "variant", "oracle", "verified",
                                                                  "seconds", "valid")}), flush=True)
                    turn += 1
    except ResourceSuspend as error:
        print(json.dumps({"stopped": str(error)}))
        print(json.dumps(summarise(rows), indent=1))
        if turn or rows:
            try:
                # A killed cell leaves its model in the engine.
                model.unload()
            except (OSError, RuntimeError):
                pass
        return STOPPED
    print(json.dumps(summarise(rows), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
