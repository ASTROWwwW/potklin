import os
import sys

# `python -m potklin` puts the current directory first on the module path, where a mission may write
# json.py or argparse.py. Drop it before anything else is imported.
if __name__ == "__main__" and sys.path and sys.path[0] in ("", os.getcwd()):
    del sys.path[0]

import argparse
import json
import sqlite3
import subprocess
from dataclasses import asdict
from pathlib import Path
from . import __version__, profile, resources
from . import checks as acceptance
from . import memory as notebook
from . import skills, teaching
from .app import assemble, governed, guidance, profiles_file, project_scope
from .watchdog import Thresholds, Watchdog
from .checkpoint import Checkpoints
from .core import Executor, Journal
from .execution import CommandSet
from .isolation import DockerSandbox
from .manifests import MANIFESTS
from .mods import build_registry
from .ollama import Ollama
from .orchestrator import MODES, Contract, Orchestrator, RunStore
from .router import route
from .proof import prove
from .staging import Stage, workspace_lock

DEFAULT_MODEL = "huihui_ai/Qwen3.6-abliterated:35b-a3b"
DEFAULT_MODS = ["filesystem", "coding"]
ALL_MODS = ["filesystem", "cyber", "windows", "coding", "documents"]


def parser():
    p = argparse.ArgumentParser(prog="potklin")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--workspace", default=".")
    p.add_argument("--journal", default="", help="default: ~/.potklin/journal.sqlite3")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--context", type=int, default=24576, help="model context window in tokens")
    sub = p.add_subparsers(dest="command", required=True)
    p.add_argument("--model-timeout", type=int, default=600, help="seconds to wait for one model reply")
    sub.add_parser("tools")
    sub.add_parser("mods")
    sub.add_parser("gui")
    sub.add_parser("doctor", help="check that the local model is ready")
    mission = sub.add_parser("mission", help="run a bounded agent task")
    mission.add_argument("request")
    mission.add_argument("--profile", help="JSON scope kept outside the workspace: only, protect, check, holdout, commands...")
    mission.add_argument("--mods", nargs="+", choices=ALL_MODS, help="default: filesystem coding")
    mission.add_argument("--mode", choices=list(MODES),
                         help="standard (default): one attempt. auto: plan and repair only after a failure. "
                              "deep: plan first. fast: short attempt")
    mission.add_argument("--steps", type=int, help="model replies for the whole run; the default depends on the mode")
    mission.add_argument("--think", action="store_true")
    mission.add_argument("--review", action=argparse.BooleanOptionalAction,
                        help="once checks pass, ask the model to recheck every stated requirement (default: on)")
    mission.add_argument("--allow-write", action="store_true", help="let the agent create, edit, move and remove files")
    mission.add_argument("--allow-delete", action="store_true", help="also let the agent delete files")
    mission.add_argument("--only", action="append", default=[], help="path or glob; when given, nothing else may be written")
    mission.add_argument("--commands", help="JSON file: {name: [program, argument, ...]}")
    mission.add_argument("--allow-exec", action="store_true", help="let declared commands run; they execute workspace code without a sandbox")
    mission.add_argument("--command-timeout", type=int, help="default: 120 seconds")
    mission.add_argument("--check", action="append", default=[], help="exists:p, absent:p, contains:p::text, sha256:p::hex or command:name")
    mission.add_argument("--holdout", action="append", default=[], help="check the model never sees, run once at the end")
    mission.add_argument("--protect", action="append", default=[], help="path or glob the mission must not change")
    mission.add_argument("--rollback-on-failure", action="store_true")
    mission.add_argument("--coverage", action="store_true",
                         help="write independent cases for the documented requirements before the mission and run them "
                              "after it; needs --allow-exec")
    mission.add_argument("--no-watch", action="store_true", help="do not watch memory during the mission")
    mission.add_argument("--min-commit-gb", type=float, default=1.5,
                         help="free commit memory below which the mission suspends")
    mission.add_argument("--min-ram-gb", type=float, default=2.0, help="free memory below which the mission suspends")
    mission.add_argument("--adaptive", action="store_true",
                         help="fit GPU layers and context to the memory free now, and reconfigure if speed collapses")
    mission.add_argument("--vram-reserve-mb", type=int, default=1024, help="video memory --adaptive leaves free")
    mission.add_argument("--profiles", help="measured placement profiles; default: next to the journal")
    mission.add_argument("--skills", action="store_true",
                         help="add the procedures whose triggers the request names; their effect is not yet measured")
    mission.add_argument("--skills-dir", action="append", default=[], help="your own skills folder, outside the workspace")
    mission.add_argument("--memory", action="store_true",
                         help="show notes remembered for this project, and record a verified run")
    mission.add_argument("--max-minutes", type=int, help="wall-clock ceiling of the whole mission; default: 60")
    mission.add_argument("--max-disk-mb", type=int, help="how much the workspace may grow; default: 2048")
    mission.add_argument("--isolate", action="store_true",
                         help="work on a copy; only a verified result is brought back, and it can be undone")
    mission.add_argument("--apply", choices=["verified", "never"], default="verified",
                         help="with --isolate, when to bring the changes back")
    mission.add_argument("--sandbox", metavar="IMAGE",
                         help="run declared commands in this local Docker image, without network; implies --isolate")
    mission.add_argument("--sandbox-memory", default="2g")
    mission.add_argument("--sandbox-cpus", type=float, default=2.0)
    mission.add_argument("--sandbox-readonly", action="store_true", help="mount the workspace read-only for commands")
    resume = sub.add_parser("resume", help="continue an interrupted run after checking the workspace")
    resume.add_argument("run")
    resume.add_argument("--allow-write", action="store_true")
    resume.add_argument("--allow-delete", action="store_true")
    resume.add_argument("--allow-exec", action="store_true")
    resume.add_argument("--commands", help="the same command file the run started with")
    resume.add_argument("--profile", help="the same profile, when it declared the commands")
    resume.add_argument("--command-timeout", type=int, default=120)
    resume.add_argument("--accept-changes", action="store_true",
                        help="continue although the workspace changed or a command was interrupted")
    sub.add_parser("runs", help="list recent runs")
    shown = sub.add_parser("show", help="what a run was asked, allowed, did, decided and proved")
    shown.add_argument("run")
    listing = sub.add_parser("skills", help="list the skills a mission can load")
    listing.add_argument("--skills-dir", action="append", default=[])
    export = sub.add_parser("teach-export", help="write a redacted account of a failed run, to show a teacher yourself")
    export.add_argument("run")
    export.add_argument("--out", required=True)
    export.add_argument("--include-diff", action="store_true", help="also include the changes; read the file before sharing")
    export.add_argument("--i-consent-to-share-this", dest="consent", action="store_true")
    adopt = sub.add_parser("teach-adopt", help="store a teacher's method as a candidate skill")
    adopt.add_argument("method")
    adopt.add_argument("--skills-dir", required=True)
    adopt.add_argument("--name", required=True)
    adopt.add_argument("--triggers", required=True)
    adopt.add_argument("--description", required=True)
    adopt.add_argument("--origin", required=True, help="the task that motivated it, excluded from its evaluation")
    promote = sub.add_parser("teach-promote", help="activate a candidate on paired evidence from other tasks")
    promote.add_argument("skill", help="path of its SKILL.md")
    promote.add_argument("--results", required=True, help="JSON lines with config without/with")
    remember = sub.add_parser("remember", help="store a note for missions run with --memory")
    remember.add_argument("text")
    remember.add_argument("--kind", choices=list(notebook.KINDS), default="project")
    remember.add_argument("--global", dest="everywhere", action="store_true", help="not tied to this workspace")
    remember.add_argument("--replaces", help="id of the outdated note this one corrects")
    memories = sub.add_parser("memories", help="show the notes of this project and the global ones")
    memories.add_argument("query", nargs="?")
    forget = sub.add_parser("forget", help="delete a note")
    forget.add_argument("note")
    for name, text in (("apply", "bring the changes of an isolated mission back"),
                       ("discard", "delete an isolated copy and its backups"),
                       ("undo", "restore what the workspace held before an apply"),
                       ("recover", "undo an apply that was interrupted")):
        action = sub.add_parser(name, help=text)
        action.add_argument("stage")
        if name == "undo":
            action.add_argument("--force", action="store_true", help="also overwrite files edited since the apply")
        if name == "discard":
            action.add_argument("--force", action="store_true", help="delete even the backups of an unfinished write")
    rollback = sub.add_parser("rollback", help="undo the file writes of a mission")
    rollback.add_argument("mission")
    rollback.add_argument("--force", action="store_true", help="also overwrite files edited since the mission")
    diff = sub.add_parser("diff", help="show what a mission changed and has not been rolled back")
    diff.add_argument("mission")
    log = sub.add_parser("log", help="show journal events")
    log.add_argument("mission", nargs="?")
    log.add_argument("--limit", type=int, default=50)
    direct = sub.add_parser("run")
    direct.add_argument("tool")
    direct.add_argument("args")
    direct.add_argument("--allow-write", action="store_true")
    instant = sub.add_parser("instant")
    instant.add_argument("request")
    instant.add_argument("--allow-write", action="store_true")
    plan = sub.add_parser("plan")
    plan.add_argument("request")
    plan.add_argument("--mods", nargs="+", choices=["filesystem", "cyber", "coding", "documents"], required=True)
    return p


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def journal_path(value):
    if value:
        return value
    folder = Path.home() / ".potklin"
    folder.mkdir(exist_ok=True)
    return folder / "journal.sqlite3"


def staging_home(a):
    return Path(journal_path(a.journal)).resolve().parent / "staging"


def stage_command(a):
    stage = Stage.open(staging_home(a), a.stage)
    with workspace_lock(staging_home(a), stage.source):
        return act_on_stage(a, stage)


def act_on_stage(a, stage):
    if a.command == "discard":
        stage.discard(a.force)
        show({"discarded": a.stage})
        return 0
    if a.command == "apply":
        result = stage.apply()
        show(result)
        return 1 if result["conflicts"] or result["refused"] else 0
    result = stage.recover() if a.command == "recover" else stage.undo(a.force)
    show(result)
    return 1 if result["incomplete"] else 0


def progress(kind, detail):
    label = {"started": "mission", "step": "tool", "rejected": "rejected reply", "checks_failed": "checks failed",
             "review": "review", "task": "task", "resources": "resources"}[kind]
    print(f"[{label}] {detail}", file=sys.stderr, flush=True)


def mission_scope(a):
    """Merge the profile into the arguments: lists add up, a single value on the command line wins."""
    scope = profile.load(a.profile, a.workspace) if a.profile else {}
    if a.commands and "commands" in scope:
        raise ValueError("commands are declared both in --commands and in the profile; keep one")
    for key in ("only", "protect", "check", "holdout"):
        setattr(a, key, scope.get(key, []) + getattr(a, key))
    a.mods = a.mods or scope.get("mods") or DEFAULT_MODS
    unknown = sorted(set(a.mods) - set(ALL_MODS))
    if unknown:
        raise ValueError("unknown mods: " + ", ".join(unknown))
    a.mode = a.mode or scope.get("mode", "standard")
    if a.mode not in MODES:
        raise ValueError("unknown mode: " + a.mode)
    a.steps = a.steps if a.steps is not None else scope.get("steps")
    a.max_minutes = a.max_minutes if a.max_minutes is not None else scope.get("max_minutes", 60)
    a.max_disk_mb = a.max_disk_mb if a.max_disk_mb is not None else scope.get("max_disk_mb", 2048)
    a.command_timeout = a.command_timeout if a.command_timeout is not None else scope.get("command_timeout", 120)
    a.rollback_on_failure = a.rollback_on_failure or scope.get("rollback_on_failure", False)
    a.review = a.review if a.review is not None else scope.get("review", True)
    a.isolate = a.isolate or scope.get("isolate", False)
    a.skills = a.skills or scope.get("skills", False)
    a.memory = a.memory or scope.get("memory", False)
    a.coverage = a.coverage or scope.get("coverage", False)
    a.sandbox = a.sandbox or scope.get("sandbox")
    # A sandbox only ever mounts a clean copy: no mask can hide a secret under every spelling.
    a.isolate = a.isolate or bool(a.sandbox)
    return scope.get("commands")


def load_commands(a, declared, root):
    if declared is None and not a.commands:
        if a.sandbox:
            raise ValueError("--sandbox isolates declared commands; declare some or drop it")
        return None
    if not a.allow_exec:
        raise PermissionError("declared commands require --allow-exec: they run workspace code, without a sandbox "
                              "unless --sandbox is given")
    if declared is None:
        declared = json.loads(Path(a.commands).read_text(encoding="utf-8-sig"))
    if a.isolate:
        source = os.path.normcase(str(Path(a.workspace).resolve()))
        for argv in declared.values() if isinstance(declared, dict) else ():
            if any(isinstance(x, str) and source in os.path.normcase(x) for x in argv[1:]):
                raise ValueError("with --isolate, commands must use relative paths: an absolute one would leave the staged copy")
    sandbox = DockerSandbox(a.sandbox, a.sandbox_memory, a.sandbox_cpus, readonly_workspace=a.sandbox_readonly,
                            root=a.workspace, pin=getattr(a, "sandbox_pin", None)) if a.sandbox else None
    if sandbox:
        # The copy, the rehearsal and a later resume run this image, whatever the tag points to by then.
        a.sandbox_pin = sandbox.image_id
        sandbox.protected = tuple(p for p in a.protect if not set("*?") & set(p))
    return CommandSet(root, declared, a.command_timeout, sandbox)


def withdraw(result, status, reason):
    result.update(status=status, outcome="blocked" if status == "apply_conflict" else "partial", verified=False)
    result["verdict"]["integrity"].append(reason[:500])


def finish_stage(stage, result, policy, contract, commands_for):
    """Bring a proven result back; keep anything else aside for the user to judge."""
    stage.save(mission=result["mission"])
    report = {"id": stage.id, "applied": [], "conflicts": [], "refused": [], "pending": False}
    delta = stage.delta()
    with workspace_lock(stage.folder.parent, stage.source):
        doubts, binding = [], None
        if result["verified"]:
            # Also with nothing to bring back: the proof may rest entirely on what would stay in the copy.
            try:
                specs = [acceptance.parse(c) for c in contract.checks + contract.holdout]
                doubts, binding = prove(stage, specs, commands_for)
            except (OSError, RuntimeError, ValueError) as error:
                doubts = [f"the checks could not be replayed on a fresh copy: {type(error).__name__}: {error}"]
            for doubt in doubts:
                withdraw(result, "partially_verified", doubt)
        if result.get("resumable"):
            report.update(pending=True, folder=str(stage.tree))
        elif not any(delta.values()) and not doubts:
            stage.discard()
            report["id"] = None
        elif result["verified"] and policy == "verified":
            report.update(stage.apply(binding))
            if report["conflicts"] or report["refused"]:
                report["pending"] = True
                withdraw(result, "apply_conflict", "the files are no longer the ones the proof was made on: "
                         + ", ".join(report["conflicts"] + report["refused"]))
            elif report["changed_during_apply"]:
                withdraw(result, "partially_verified", "the workspace changed while the result was brought back: "
                         + ", ".join(report["changed_during_apply"]))
        else:
            report.update(pending=True, delta=delta, folder=str(stage.tree))
    result["stage"] = report


def check_context(a):
    if not 8192 <= a.context <= 262144:
        raise ValueError("--context must be within 8192..262144")


def memory_command(a, journal):
    store, scope = notebook.Memory(journal.db), project_scope(a.workspace)
    if a.command == "remember":
        show({"id": store.add("user", a.text, a.kind, "" if a.everywhere else scope, a.replaces)})
    elif a.command == "memories":
        show(store.search(a.query, 20, scope) if a.query else store.live(scope)[:50])
    else:
        store.delete(a.note)
        show({"forgotten": a.note})
    return 0


def watched(orchestrator, run, finish=None):
    """Watch memory for the whole of the mission, `finish` included. The model's memory is given back as soon as
    it is no longer needed. `finish(result, commands_for_watch)` receives a way to put new commands under the watch."""
    watchdog = orchestrator.runner.watchdog

    def under_watch(commands):
        if watchdog is not None and commands is not None:
            commands.abort = watchdog.critical
        return commands

    if watchdog is not None:
        watchdog.start()
    try:
        try:
            result = run()
        finally:
            release_model(orchestrator.runner.model)
        if finish is not None:
            finish(result, under_watch)
    finally:
        if watchdog is not None:
            watchdog.stop()
    result["memory_watch"] = watchdog.summary() if watchdog is not None else None
    return result


def release_model(model):
    if hasattr(model, "release"):
        try:
            model.release()
        except (RuntimeError, ValueError, OSError) as error:
            print(f"[resources] the model could not be released: {error}", file=sys.stderr)


def build_watchdog(a):
    if getattr(a, "no_watch", False):
        return None
    commit, memory = getattr(a, "min_commit_gb", 1.5), getattr(a, "min_ram_gb", 2.0)
    limits = Thresholds((max(6.0, commit), commit), (max(6.0, memory), memory))
    return Watchdog(limits, on_event=progress)


def build_orchestrator(a, journal, root, commands):
    if not 30 <= a.model_timeout <= 3600:
        raise ValueError("--model-timeout must be within 30..3600 seconds")
    model = Ollama(a.model, context=a.context, timeout=a.model_timeout)
    if getattr(a, "adaptive", False):
        model = governed(model, a.profiles or profiles_file(journal_path(a.journal)), a.vram_reserve_mb, progress)
    return assemble(model, journal, root, commands, a.context, progress, build_watchdog(a))


def conclude(result):
    show(result)
    if result["verified"]:
        return 0
    if result["status"] in {"failed", "checkpoint_failed"}:
        return 2
    # Without checks there is nothing to fail: finishing is the best available outcome.
    return 0 if result["status"] == "model_finished_unverified" else 1


def run_mission(a, journal):
    declared = mission_scope(a)
    check_context(a)
    # Fail on a bad command set or an unavailable sandbox before anything is copied.
    commands = load_commands(a, declared, a.workspace)
    stage = Stage.create(a.workspace, staging_home(a), clean=bool(a.sandbox)) if a.isolate else None
    root = stage.tree if stage else a.workspace
    try:
        if stage and commands:
            commands = load_commands(a, declared, root)
        sandbox = None
        if a.sandbox:
            sandbox = {"image": a.sandbox, "image_id": a.sandbox_pin, "memory": a.sandbox_memory,
                       "cpus": a.sandbox_cpus, "readonly": a.sandbox_readonly}
        folders = a.skills_dir if a.skills or a.skills_dir else None
        advice, used = guidance(journal, a.workspace, a.request, a.mods, folders, a.memory)
        contract = Contract(a.request, sorted(set(a.mods) | ({"commands"} if commands else set())), a.mode, a.steps,
                            a.think, a.allow_write, a.allow_delete, a.only, a.protect, a.check, a.holdout, a.review,
                            a.rollback_on_failure, stage=stage.id if stage else None, sandbox=sandbox, apply=a.apply,
                            max_seconds=a.max_minutes * 60, max_disk_mb=a.max_disk_mb, guidance=advice,
                            coverage=a.coverage)
        orchestrator = build_orchestrator(a, journal, root, commands)

        def finish(result, under_watch):
            result["isolation"] = commands.isolation() if commands else None
            if stage:
                finish_stage(stage, result, a.apply, contract,
                             lambda place: under_watch(load_commands(a, declared, place)))

        result = watched(orchestrator, lambda: orchestrator.start(contract), finish)
        result["placement"] = getattr(orchestrator.runner.model, "history", None)
        result["guidance"] = used
        if a.memory and result["verified"]:
            # Only what the runtime observed about a proven run; nothing the model said.
            try:
                notebook.Memory(journal.db).add("runtime:run " + result["run"], notebook.experience(result, a.request),
                                                "experience", project_scope(a.workspace))
            except ValueError as error:
                # The mission is over and proven: not remembering it must not lose its result.
                result["memory_error"] = str(error)
    except BaseException:
        if stage and stage.folder.exists():
            print(f"[stage] kept: {stage.id}", file=sys.stderr)
        raise
    return conclude(result)


def resume_run(a, journal):
    """Continue with the stored contract. Permissions are given again; isolation can never be dropped."""
    check_context(a)
    state = Orchestrator.upgrade(RunStore(journal.db).load(a.run))
    contract = state["contract"]
    stage = Stage.open(staging_home(a), contract["stage"]) if contract["stage"] else None
    declared = profile.load(a.profile, a.workspace).get("commands") if a.profile else None
    a.isolate, a.protect = stage is not None, contract["protect"]
    box = contract["sandbox"] or {"image": None, "memory": "2g", "cpus": 2.0, "readonly": False}
    a.sandbox, a.sandbox_memory, a.sandbox_pin = box["image"], box["memory"], box.get("image_id")
    if box["image"] and not a.sandbox_pin:
        raise PermissionError("this run did not record which image it used; start a new one")
    a.sandbox_cpus, a.sandbox_readonly = box["cpus"], box["readonly"]
    root = stage.tree if stage else a.workspace
    if state["root"] != str(Path(root).resolve()):
        raise ValueError("this run belongs to another workspace: " + state["root"])
    commands = load_commands(a, declared, root)
    if stage and stage.state.get("clean") and commands and commands.sandbox:
        # Created clean by this run: whatever a command added since never came from the workspace.
        commands.sandbox.checked.add(stage.tree)
    orchestrator = build_orchestrator(a, journal, root, commands)

    def finish(result, under_watch):
        result["isolation"] = commands.isolation() if commands else None
        if stage:
            finish_stage(stage, result, contract["apply"], Contract(**contract),
                         lambda place: under_watch(load_commands(a, declared, place)))

    result = watched(orchestrator, lambda: orchestrator.resume(a.run, vars(a), a.accept_changes), finish)
    return conclude(result)


def dispatch(a):
    if a.command == "gui":
        from .ui import launch
        launch(a.workspace, a.model, journal_path(a.journal))
        return 0
    if a.command == "mods":
        show([asdict(m) for m in MANIFESTS])
        return 0
    if a.command == "doctor":
        models = Ollama(a.model, timeout=10).models()
        show({"ollama": "reachable", "model": a.model, "model_installed": a.model in models, "installed": models,
              "benchmark": resources.preflight(Ollama(a.model, timeout=10).vram_held())})
        return 0 if a.model in models else 1
    if a.command == "tools":
        show(list(build_registry(a.workspace).select(set(ALL_MODS))))
        return 0
    if a.command == "plan":
        show(Ollama(a.model).propose(a.request, build_registry(a.workspace).select(a.mods)))
        return 0
    if a.command == "teach-adopt":
        method = Path(a.method).read_text(encoding="utf-8-sig")
        target = teaching.adopt(method, a.skills_dir, a.name, a.triggers, a.description, a.origin, a.workspace)
        show({"candidate": str(target)})
        return 0
    if a.command == "teach-promote":
        lines = Path(a.results).read_text(encoding="utf-8").splitlines()
        result = teaching.promote(a.skill, [json.loads(line) for line in lines if line.strip()])
        show(result)
        return 0 if result["promote"] else 1
    if a.command == "skills":
        show([{"name": s.name, "version": s.version, "status": s.status, "description": s.description,
               "triggers": s.triggers} for s in skills.discover(a.skills_dir, a.workspace)])
        return 0
    if a.command in {"apply", "discard", "undo", "recover"}:
        return stage_command(a)
    journal = Journal(journal_path(a.journal))
    try:
        if a.command == "mission":
            return run_mission(a, journal)
        if a.command == "resume":
            return resume_run(a, journal)
        if a.command == "teach-export":
            if not a.consent:
                raise PermissionError("the file is meant to leave this machine: pass --i-consent-to-share-this, "
                                      "then read it before sharing")
            record = RunStore(journal.db).describe(a.run)
            changes = Checkpoints(journal.db).diff(a.run, 6000) if a.include_diff else ""
            with open(a.out, "x", encoding="utf-8") as file:
                file.write(teaching.bundle(record, changes))
            show({"written": a.out, "sent_anywhere": False})
            return 0
        if a.command == "show":
            show(RunStore(journal.db).describe(a.run))
            return 0
        if a.command == "runs":
            show(RunStore(journal.db).list())
            return 0
        if a.command in {"remember", "memories", "forget"}:
            return memory_command(a, journal)
        if a.command == "rollback":
            result = Checkpoints(journal.db).rollback(a.mission, a.force)
            journal.append(a.mission, "rollback", result)
            show(result)
            return 1 if result["unrestored"] else 0
        if a.command == "diff":
            if not journal.events(a.mission, 1):
                raise ValueError("unknown mission")
            print(Checkpoints(journal.db).diff(a.mission))
            return 0
        if a.command == "log":
            events = journal.events(a.mission, a.limit)
            if a.mission and not events:
                raise ValueError("unknown mission")
            show(events)
            return 0
        registry = build_registry(a.workspace)
        if a.command == "instant":
            action = route(a.request)
            if action is None:
                raise ValueError("no deterministic route; use plan or explicit run")
            show(Executor(registry, journal).run(action["name"], action["args"], {action["mod"]}, a.allow_write))
        else:
            show(Executor(registry, journal).run(a.tool, json.loads(a.args), set(ALL_MODS), a.allow_write))
        return 0
    finally:
        journal.close()


def main(argv=None):
    # A redirected Windows console defaults to a legacy code page that cannot print most results.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    # Processes started from here must not search the current directory for programs either.
    os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")
    a = parser().parse_args(argv)
    try:
        return dispatch(a)
    except (ValueError, PermissionError, OSError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as error:
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted. Continue with: potklin resume <run>   (see: potklin runs). Undo the writes with: "
              "potklin rollback <run>   (add --force only if it reports conflicts and you accept losing later edits)", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
