"""One orchestrator over the mission engine.

A direct attempt comes first. Decomposition and repair happen only after evidence that they are needed.
Everything the next step depends on is persisted, so an interrupted run resumes instead of replaying blindly.
Deciding what to do next is plain code; the model is asked only to plan and to work.
"""
import hashlib
import json
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from itertools import islice
from . import checks as acceptance
from . import coverage, tree, verdict
from .checkpoint import Checkpoints
from .execution import CommandSet
from .index import ProjectIndex
from .limits import Limits
from .mission import TEST_ARTIFACTS, Carry
from .working import as_data
from .planner import PlanError, make_plan
from .watchdog import ResourceSuspend

# steps: default model replies for the whole run; repairs: extra attempts after a failed verification.
MODES = {"fast": {"steps": 8, "think": False, "plan": "never", "repairs": 0},
         "standard": {"steps": 20, "think": False, "plan": "never", "repairs": 0},
         "auto": {"steps": 50, "think": False, "plan": "on_failure", "repairs": 2},
         "deep": {"steps": 50, "think": True, "plan": "first", "repairs": 2}}
# Only these are worth another attempt. A failed holdout is final: retrying would leak the hidden check.
RETRYABLE = {"verification_failed", "budget_exhausted", "invalid_action", "repeated_action"}
DIRECT_STEPS = 20
TASK_STEPS = 10
VERIFY_RESERVE = 6
MAX_DEPTH = 1
INTERRUPTING = {"failed", "suspended"}
COVERAGE_OUTPUT = 200_000
LISTING_LIMIT = 150
MAP_LIMIT = 4000
REPORT_LIMIT = 600


@dataclass
class Contract:
    """What the user asked for and allowed. Persisted, and never widened by anything the model says."""
    request: str
    mods: list
    mode: str = "standard"
    steps: int | None = None
    think: bool = False
    allow_write: bool = False
    allow_delete: bool = False
    only: list = field(default_factory=list)
    protect: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    holdout: list = field(default_factory=list)
    review: bool = False
    rollback_on_failure: bool = False
    commands: str = ""
    stage: str | None = None
    sandbox: dict | None = None
    apply: str = "verified"
    max_seconds: int = 3600
    max_disk_mb: int = 2048
    # Skills and memory notes chosen before the run. Advice only: it is shown to the model and grants nothing.
    guidance: str = ""
    # Write independent acceptance cases for the documented requirements before the mission, run them after it.
    coverage: bool = False


class RunStore:
    def __init__(self, db):
        self.db = db
        db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, state TEXT NOT NULL, updated REAL NOT NULL)")
        db.commit()

    def save(self, state):
        self.db.execute("INSERT OR REPLACE INTO runs VALUES(?,?,?)",
                        (state["id"], json.dumps(state, ensure_ascii=False), time.time()))
        self.db.commit()

    def load(self, identifier):
        row = self.db.execute("SELECT state FROM runs WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise ValueError("unknown run")
        return json.loads(row[0])

    def describe(self, identifier):
        """Everything kept about one run, for a person: request, constraints, plan, evidence and budgets."""
        state = Orchestrator.upgrade(self.load(identifier))
        contract = state["contract"]
        permissions = {k: contract[k] for k in ("allow_write", "allow_delete", "only", "protect", "mods")}
        constraints = {k: contract[k] for k in ("mode", "checks", "review", "rollback_on_failure", "max_seconds",
                                                "max_disk_mb", "sandbox", "apply")}
        return {"run": state["id"], "status": state["status"], "phase": state["phase"], "outcome": state["outcome"],
                "request": contract["request"], "permissions": {**permissions, "exec": bool(contract["commands"])},
                "constraints": constraints, "tasks": state["tasks"], "attempts": state["attempts"],
                "decisions": state.get("decisions", []), "integrity": state["integrity"],
                "budget": {"replies": state["budget"], "replies_used": state["steps_used"],
                           "seconds_used": round(state.get("seconds", 0), 1)},
                "interrupted_step": state["inflight"]}

    def list(self, limit=20):
        rows = self.db.execute("SELECT state,updated FROM runs ORDER BY updated DESC LIMIT ?", (limit,))
        return [{"run": s["id"], "status": s["status"], "phase": s["phase"], "request": s["contract"]["request"][:120],
                 "steps_used": s["steps_used"], "updated": u} for s, u in ((json.loads(r), u) for r, u in rows)]


def commands_digest(commands):
    if commands is None:
        return ""
    return hashlib.sha256(json.dumps(commands.declared, sort_keys=True).encode()).hexdigest()


def signature(result):
    """The same failure twice means the last attempt changed nothing that matters."""
    failed = [r["check"] + "\n" + r["detail"] for r in result["checks"] if not r["passed"]]
    if not failed:
        errors = [o["error"] + str(o.get("tool")) for o in result["observations"] if "error" in o]
        rejected = str(result.get("answer")) if result.get("verdict", {}).get("external") == "failed" else ""
        failed = [result["status"], *errors[-2:], result["diff"], rejected]
    text = re.sub(r"0x[0-9a-fA-F]+|\d+\.\d+ ?s\b", "#", "\n".join(failed))
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def failure_report(result):
    lines = [f"previous attempt ended: {result['status']}"]
    if result.get("verdict", {}).get("external") == "failed":
        lines.append("an independent verifier rejected the result")
    lines += [f"{r['check']} failed: {r['detail'][-1200:]}" for r in result["checks"] if not r["passed"]]
    if result["changes"]:
        lines.append("files already changed: " + ", ".join(result["changes"][:20]))
    return "\n".join(lines)


class Timed:
    """Counts what planning, or writing criteria, costs."""

    def __init__(self, model, metrics, kind="plan"):
        self.model, self.metrics, self.kind = model, metrics, kind

    def chat(self, messages, **options):
        started, reply, problem = time.monotonic(), None, None
        try:
            reply = self.model.chat(messages, **options)
            return reply
        except BaseException as error:
            problem = error
            raise
        finally:
            self.metrics.model_call(self.kind, messages, None, time.monotonic() - started, reply, problem)


class Orchestrator:
    def __init__(self, runner, store, planner=None, on_event=None, verifier=None):
        """`verifier` is an objective test written by the developer. It receives the verifying result, whose
        `history` holds the answer and observations of every attempt of this process, and returns true or false."""
        self.verifier, self.history = verifier, []
        self.runner, self.store = runner, store
        self.planner = planner or runner.model
        self.on_event = on_event or runner.on_event
        self.checkpoints = Checkpoints(runner.journal.db)
        self.last = None
        self.measured = runner.metrics.mark()
        self.limits = None

    def start(self, contract):
        if contract.mode not in MODES:
            raise ValueError("unknown mode: " + contract.mode)
        mode = MODES[contract.mode]
        budget = contract.steps if contract.steps is not None else mode["steps"]
        if not 1 <= budget <= 200:
            raise ValueError("steps must be 1..200")
        if mode["plan"] == "never" and budget > 50:
            raise ValueError("this mode is a single attempt: steps must be 1..50")
        if contract.coverage and self.runner.commands is None:
            raise PermissionError("requirement coverage runs the workspace code: it needs declared commands and "
                                  "permission to execute")
        contract.commands = commands_digest(self.runner.commands)
        root_for_limits = self.runner.workspace.root if self.runner.workspace else None
        self.limits = Limits(root_for_limits, contract.max_seconds, contract.max_disk_mb * 2**20)
        root = self.runner.workspace.root if self.runner.workspace else None
        checks = [acceptance.parse(c) for c in contract.checks]
        if checks:
            acceptance.validate(checks + [acceptance.parse(c) for c in contract.holdout], self.runner.workspace,
                                self.runner.commands)
        state = {"id": uuid.uuid4().hex, "contract": asdict(contract), "root": str(root or ""), "status": "running",
                 "phase": "baseline", "budget": budget, "steps_used": 0,
                 "guarded": acceptance.fingerprint(root, contract.protect) if contract.protect else {},
                 "baseline": None, "integrity": [], "writes": 0, "tasks": [], "attempts": [], "signatures": [],
                 "repairs": 0, "failure": "", "inflight": None, "fingerprint": None, "outcome": None,
                 "external": self.verifier is not None, "decisions": []}
        state.update(seconds=0.0, disk_baseline=self.limits.baseline)
        # On record before anything runs, with the state a resume will compare against.
        state["fingerprint"] = self.snapshot()
        self.store.save(state)
        return self.drive(state)

    def phase_baseline(self, state, mode):
        """What the checks say before the model touches anything. Running them can itself change files."""
        contract = state["contract"]
        checks = [acceptance.parse(c) for c in contract["checks"]]
        event = self.runner.journal.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
        state["inflight"] = {"task": "baseline", "mark": self.checkpoints.mark(state["id"]), "event": event}
        self.clock(state)
        started = state["fingerprint"] = self.snapshot()
        self.store.save(state)
        if any(c.kind == "command" for c in checks):
            self.runner.journal.append(state["id"], "command_started", {})
            if started is None:
                state["integrity"].append("command effects are not tracked: the workspace is too large or unreadable")
        began = time.monotonic()
        state["baseline"] = acceptance.evaluate(checks, self.runner.workspace, self.runner.commands) if checks else []
        self.runner.metrics.verification(time.monotonic() - began)
        state["fingerprint"] = self.snapshot()
        if started is not None and state["fingerprint"] is not None:
            effects = tree.changes(started, state["fingerprint"])
            touched = sorted(set(effects["created"] + effects["modified"] + effects["deleted"]) - TEST_ARTIFACTS)
            if touched:
                state["integrity"].append("the first run of the checks created or changed files: " + ", ".join(touched)[:300])
        if contract.get("coverage"):
            self.write_criteria(state)
        state["inflight"] = None
        state["phase"] = "plan" if mode["plan"] == "first" else "direct"

    def resume(self, identifier, grants, accept_changes=False):
        """`grants` holds the permissions given again on this command line; they must cover the original ones."""
        state = self.upgrade(self.store.load(identifier))
        if state["status"] == "done":
            raise ValueError("this run is finished")
        contract = state["contract"]
        needed = {"allow_write": contract["allow_write"], "allow_delete": contract["allow_delete"],
                  "allow_exec": bool(contract["commands"])}
        missing = [name for name, required in needed.items() if required and not grants.get(name)]
        if missing:
            raise PermissionError("grant again to resume: " + ", ".join("--" + m.replace("_", "-") for m in missing))
        if state.get("external") and self.verifier is None:
            raise PermissionError("this run was judged by an external verifier; resume it with the same one")
        if commands_digest(self.runner.commands) != contract["commands"]:
            raise PermissionError("the declared commands differ from the ones this run started with")
        known = len(state["integrity"])
        self.settle(state, accept_changes)
        self.limits = Limits(self.runner.workspace.root if self.runner.workspace else None, contract["max_seconds"],
                             contract["max_disk_mb"] * 2**20, state["seconds"], state["disk_baseline"])
        if state["phase"] == "done" and len(state["integrity"]) > known:
            self.revoke(state, state["integrity"][known:])
        state["status"] = "running"
        self.store.save(state)
        return self.drive(state)

    @staticmethod
    def upgrade(state):
        """Give a run saved by an earlier version the fields added since, with their defaults."""
        state["contract"] = {**asdict(Contract("", [])), **state["contract"]}
        for key, value in (("seconds", 0.0), ("disk_baseline", None), ("decisions", []), ("external", False)):
            state.setdefault(key, value)
        for task in state["tasks"]:
            if task["status"] == "done":
                task["status"] = "reported"
            task.setdefault("evidence", {"files_changed": [], "tool_results": 0, "commands": []})
            task.setdefault("problem", "")
        return state

    def revoke(self, state, reasons):
        """The verdict was saved before the report: what changed since then takes back what it proved."""
        last, contract = state["last"], state["contract"]
        status = "partially_verified" if last["status"] == "verified" else last["status"]
        if contract["protect"] and acceptance.fingerprint(self.runner.workspace.root,
                                                          contract["protect"]) != state["guarded"]:
            status = "protected_modified"
        last["verdict"]["integrity"] = list(dict.fromkeys(last["verdict"]["integrity"] + reasons))
        last.update(status=status, outcome=verdict.OUTCOMES.get(status, "failed"), verified=False)

    def settle(self, state, accept_changes):
        """Bring the workspace back to a known state before doing anything else."""
        flight = state["inflight"]
        if flight:
            events = self.runner.journal.db.execute("SELECT kind,payload FROM events WHERE mission=? AND seq>?",
                                                    (state["id"], flight["event"])).fetchall()
            ran = any(kind == "command_started" for kind, _ in events)
            if ran and not accept_changes:
                raise PermissionError("a command ran during the interrupted step and its effects are unknown"
                                      + self.describe_changes(state) + "; inspect the workspace, then resume with "
                                      "--accept-changes")
            if self.checkpoints.mark(state["id"]) > flight["mark"]:
                undone = self.checkpoints.rollback(state["id"], since=flight["mark"])
                if undone["conflicts"] or undone["unrestored"]:
                    if not accept_changes:
                        raise PermissionError("the interrupted step cannot be undone, files changed since: "
                                              + ", ".join(undone["conflicts"] + undone["unrestored"])
                                              + ". Resume with --accept-changes to keep them as they are")
            state["steps_used"] += sum(kind == "step" for kind, _ in events)
            state["inflight"] = None
            self.store.save(state)
        now = self.snapshot()
        if state["fingerprint"] is None or now is None:
            if not accept_changes:
                raise PermissionError("the workspace cannot be compared with the saved state; resume with --accept-changes")
            self.distrust(state, "resumed without being able to compare the workspace with the saved state")
        elif now != state["fingerprint"]:
            delta = tree.changes(state["fingerprint"], now)
            changed = sorted(delta["created"] + delta["modified"] + delta["deleted"])
            if not accept_changes:
                raise PermissionError("the workspace changed since this run stopped: " + ", ".join(changed[:20])
                                      + ". Review the changes, then resume with --accept-changes")
            lost = sorted(set(self.checkpoints.written(state["id"])) & set(changed))
            self.checkpoints.supersede(state["id"], changed)
            self.distrust(state, "resumed over changes this run did not verify: " + ", ".join(changed)[:300])
            if lost:
                self.distrust(state, "the diff no longer shows what the run first wrote in: " + ", ".join(lost)[:300])
            for task in state["tasks"]:
                if task["status"] == "reported" and set(task["files"]) & set(changed):
                    task.update(status="pending", report="", evidence={})
        state["fingerprint"] = now

    @staticmethod
    def distrust(state, reason):
        """From here the run can be partial at best, and never rolls back over someone else's version."""
        Orchestrator.decide(state, "resume", "trust lowered", reason)
        state["integrity"].append(reason)
        state["contract"]["rollback_on_failure"] = False

    def describe_changes(self, state):
        now = self.snapshot()
        if now is None or state["fingerprint"] is None:
            return ""
        delta = tree.changes(state["fingerprint"], now)
        changed = sorted(delta["created"] + delta["modified"] + delta["deleted"])
        return " (differs from the last saved state: " + ", ".join(changed[:20]) + ")" if changed else ""

    def snapshot(self):
        if self.runner.workspace is None:
            return None
        try:
            return tree.snapshot(self.runner.workspace.root)
        except (tree.TreeTooLarge, OSError):
            return None

    def left(self, state):
        return state["budget"] - state["steps_used"]

    def attempt(self, state, label, request, steps, writes=True, final=False, think=False, notes=""):
        """One bounded run of the mission engine inside this run's shared mission."""
        contract = state["contract"]
        steps = max(1, min(steps, self.left(state), 50))
        event = self.runner.journal.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
        state["inflight"] = {"task": label, "mark": self.checkpoints.mark(state["id"]), "event": event}
        self.clock(state)
        self.store.save(state)
        self.on_event("task", label)
        self.runner.metrics.label = label
        may_write = contract["allow_write"] and writes
        reserved = {acceptance.parse(c) for c in contract["holdout"]}
        shown = {acceptance.parse(c).target for c in contract["checks"]}
        hidden = frozenset(c.target for c in reserved if c.kind == "command" and c.target not in shown)
        notes = "\n\n".join(filter(None, [contract.get("guidance", ""), notes]))
        carry = Carry(state["id"], state["baseline"] if final else [], state["guarded"], state["writes"],
                      tuple(state["integrity"]), notes, self.limits, hidden)
        result = self.runner.run(request, set(contract["mods"]), steps, think or contract["think"], may_write,
                                 contract["checks"] if final else (), contract["protect"], False,
                                 contract["allow_delete"] and may_write, contract["only"] if may_write else (),
                                 contract["holdout"] if final else (), contract["review"] and final, carry=carry)
        self.history.append({"task": label, "answer": result["answer"], "observations": result["observations"]})
        state["steps_used"] += result["replies"]
        state["writes"] = result["writes"]
        state["integrity"] = result["verdict"]["integrity"]
        state["attempts"].append({
            "task": label, "status": result["status"], "replies": result["replies"],
            "seconds": round(result["seconds"], 2),
            # What the attempt proved or broke, kept for a resume and for anyone auditing the run.
            "checks": [{"check": r["check"], "passed": r["passed"]} for r in result["checks"]],
            "errors": [f"{o['error']}: {str(o.get('detail', ''))[:200]}" for o in result["observations"]
                       if "error" in o and o["error"] != "review"][-10:],
            "changes": result["changes"]})
        state["fingerprint"] = self.snapshot()
        state["inflight"] = None
        self.store.save(state)
        return result

    def clock(self, state):
        state["seconds"] = self.limits.spent()

    def bound(self, active):
        """The mission's ceilings also bound each command and each model reply."""
        if self.runner.commands is not None:
            self.runner.commands.limits = self.limits if active else None
        if hasattr(self.runner.model, "not_after"):
            self.runner.model.not_after = time.monotonic() + self.limits.remaining() if active else None

    def drive(self, state):
        self.bound(True)
        try:
            self.advance(state)
        except ResourceSuspend as error:
            # Raised between attempts, while criteria or a plan were being written: the same phase runs again later.
            self.suspend(state, error)
            self.clock(state)
        except BaseException:
            # Time spent before an interruption counts against the ceiling after a resume.
            self.clock(state)
            self.store.save(state)
            raise
        finally:
            self.bound(False)
        return self.report(state)

    def suspend(self, state, error):
        contract = state["contract"]
        result = verdict.decide("suspended", bool(contract["checks"]), [], [], [], [], "not_requested",
                                state["integrity"], False, bool(contract["holdout"]))
        self.last = {"mission": state["id"], **result, "answer": None, "error": str(error)[:500], "checks": [],
                     "holdout": [], "protected_changes": [], "changes": self.checkpoints.paths(state["id"]), "diff": "",
                     "untracked_changes": None, "tracking_note": None, "rollback": None, "replies": 0,
                     "writes": state["writes"], "limit": None, "observations": [], "seconds": 0.0}
        state.update(status="interrupted", outcome="suspended")
        self.decide(state, state["phase"], "suspend", error)

    def advance(self, state):
        mode = MODES[state["contract"]["mode"]]
        while state["phase"] != "done":
            getattr(self, "phase_" + state["phase"])(state, mode)
            self.clock(state)
            if state["phase"] == "done":
                # Saved with the phase: a crash before the report must not lose the verdict.
                state["last"] = {**self.last, "observations": []}
            self.store.save(state)
            if state["status"] == "interrupted":
                break

    def phase_direct(self, state, mode):
        steps = state["budget"] if mode["plan"] == "never" else min(DIRECT_STEPS, state["budget"])
        result = self.attempt(state, "direct", state["contract"]["request"], steps, final=True, think=mode["think"])
        self.judge(state, mode, result, after="plan" if mode["plan"] == "on_failure" else "repair")

    def judge(self, state, mode, result, after):
        """After a verifying attempt: stop, ask for a plan, or repair."""
        if self.verifier is not None and result["status"] in verdict.KEEPS_CHANGES:
            self.consult(result)
        if state["contract"].get("coverage") and result["status"] in {"verified", "partially_verified"}:
            # Final, like a holdout: a retry after seeing which hidden case failed would leak it.
            try:
                self.cover(state, result)
            except ResourceSuspend as error:
                result.update(status="suspended", outcome="blocked", verified=False, error=str(error)[:500])
        self.last = result
        if result["status"] in INTERRUPTING:
            # The model or a tool went down, or memory ran short: nothing was decided, the phase can run again.
            state.update(status="interrupted", outcome=result["status"])
            return
        state["outcome"] = result["status"]
        state["failure"] = failure_report(result)
        origin = state["phase"]
        seen = signature(result)
        repeated = seen in state["signatures"]
        state["signatures"].append(seen)
        exhausted = self.left(state) < 1 or (after == "repair" and state["repairs"] >= mode["repairs"])
        if result["status"] not in RETRYABLE or exhausted or repeated:
            state["phase"] = "done"
            if repeated and result["status"] in RETRYABLE:
                state["stop_reason"] = "the same failure twice"
            reason = state.get("stop_reason") if repeated else \
                "budget or repairs spent" if exhausted and result["status"] in RETRYABLE else "final status"
            self.decide(state, origin, "stop", f"{result['status']}: {reason}")
            return
        state["phase"] = after
        self.decide(state, origin, "continue with " + after, result["status"])

    def documented(self, contract):
        """The Python files the mission is about: those --only names, else those the request names."""
        named = [p for p in contract["only"] if p.endswith(".py") and not set("*?") & set(p)]
        if not named:
            named = [m for m in re.findall(r"[\w./-]+\.py\b", contract["request"]) if "test" not in m.casefold()]
        return coverage.targets(self.runner.workspace, list(dict.fromkeys(named)))

    def run_python(self, argv):
        """The interpreter, in the workspace, under the same isolation and ceilings as the mission's commands."""
        commands = self.runner.commands
        interpreter = "python" if commands.sandbox is not None else sys.executable
        runner = CommandSet(commands.root, {"coverage": [interpreter, *argv]}, min(commands.timeout, 120),
                            commands.sandbox)
        runner.limits, runner.abort, runner.tail = self.limits, commands.abort, COVERAGE_OUTPUT
        return runner.run("coverage")["output"]

    def run_criteria(self, state, cases):
        """(results, the files the run created or changed, as text)."""
        if cases:
            self.runner.journal.append(state["id"], "command_started", {})
        before = self.snapshot()
        results = coverage.execute(cases, self.run_python)
        after = self.snapshot() if before is not None else None
        if after is None:
            return results, "they could not be tracked" if cases else ""
        effects = tree.changes(before, after)
        touched = sorted(set(effects["created"] + effects["modified"] + effects["deleted"]) - TEST_ARTIFACTS)
        return results, ", ".join(touched)[:300]

    def write_criteria(self, state):
        """Before the agent does anything. Kept with the run, outside the workspace: the agent cannot reach it."""
        found = self.documented(state["contract"])
        wanted = coverage.requirements(found, state["contract"]["request"])
        if not found:
            state["criteria"] = {"requirements": wanted, "cases": [], "contested": [], "weak": [], "rejected": 0,
                                 "model_calls": 0, "baseline": []}
            self.decide(state, "baseline", "coverage not assessed", "no documented Python function in scope")
            return
        criteria = coverage.generate(Timed(self.planner, self.runner.metrics, "specify"), found, wanted)
        state["steps_used"] += criteria["model_calls"]
        results, touched = self.run_criteria(state, criteria["cases"])
        if touched:
            state["integrity"].append("the first run of the criteria created or changed files: " + touched)
        state["fingerprint"] = self.snapshot()
        criteria, baseline = coverage.drop_shape_conflicts(criteria, results)
        criteria["baseline"] = baseline
        state["criteria"] = criteria
        self.decide(state, "baseline", f"{len(criteria['cases'])} independent cases for {len(wanted)} requirements",
                    f"{criteria['rejected']} ill-formed, {criteria['unconfirmed']} unconfirmed, "
                    f"{criteria['shape_dropped']} of another shape, {len(criteria['contested'])} contested requirements")

    def cover(self, state, result):
        """Run the criteria on what the mission produced. They can only lower the verdict."""
        criteria = state["criteria"]
        status, touched = result["status"], ""
        if criteria["cases"]:
            results, touched = self.run_criteria(state, criteria["cases"])
            found = coverage.report(criteria, results, criteria["baseline"])
        else:
            found = coverage.report(criteria, [])
        result["verdict"]["coverage"] = found
        if touched:
            issue = "running the criteria created or changed files, after the work was verified: " + touched
            state["integrity"].append(issue)
            result["verdict"]["integrity"] = result["verdict"]["integrity"] + [issue]
            if status == "verified":
                status = "partially_verified"
        if found["status"] == "failed":
            status = "requirements_failed"
        elif found["status"] != "passed" and status == "verified":
            status = "partially_verified"
        result.update(status=status, outcome=verdict.OUTCOMES.get(status, "failed"), verified=status == "verified")

    def consult(self, result):
        """An external verifier can refuse any success, and can prove one that no check covered."""
        passed = bool(self.verifier({**result, "history": self.history}))
        result["verdict"]["external"] = "passed" if passed else "failed"
        status = result["status"]
        if not passed:
            status = "verification_failed"
        elif status == "model_finished_unverified":
            status = "partially_verified" if result["verdict"]["integrity"] else "verified"
        result.update(status=status, outcome=verdict.OUTCOMES.get(status, "failed"), verified=status == "verified")

    @staticmethod
    def decide(state, where, decision, reason):
        """Every choice the runtime makes about the run, with its reason."""
        state.setdefault("decisions", []).append({"at": where, "decision": decision, "reason": str(reason)[:600]})

    def listing(self):
        if self.runner.workspace is None:
            return ""
        names = (relative for relative, _ in tree.walk(self.runner.workspace.root))
        visible = []
        for relative in names:
            try:
                self.runner.workspace.path(relative)
            except PermissionError:
                continue
            visible.append(relative)
            if len(visible) >= LISTING_LIMIT:
                break
        mapped = ProjectIndex(self.runner.workspace, self.runner.journal.db).overview(limit=MAP_LIMIT)
        listed = {line.split(":")[0] for line in mapped["text"].splitlines()}
        return "\n".join(filter(None, [mapped["text"], *(name for name in visible if name not in listed)]))

    def new_tasks(self, steps, depth=0, prefix=""):
        return [{"id": prefix + s["id"], "goal": s["goal"], "depends": [prefix + d for d in s["depends"]],
                 "writes": s["writes"], "depth": depth, "status": "pending", "report": "", "files": [],
                 "evidence": {}, "problem": ""} for s in steps]

    def ask_plan(self, state, request, failure):
        state["steps_used"] += 1
        try:
            steps, used = make_plan(Timed(self.planner, self.runner.metrics), request, self.listing(), failure)
        except PlanError as error:
            self.on_event("rejected", str(error))
            state["steps_used"] += 1
            return []
        state["steps_used"] += used - 1
        return steps

    def phase_plan(self, state, mode):
        steps = self.ask_plan(state, state["contract"]["request"], state["failure"]) if self.left(state) > 2 else []
        # One step is the task itself: splitting it would only add calls.
        state["tasks"] = self.new_tasks(steps) if len(steps) > 1 else []
        state["phase"] = "execute" if state["tasks"] else "verify"
        self.decide(state, "plan", f"{len(state['tasks'])} steps" if state["tasks"] else "no decomposition",
                    "; ".join(s["goal"] for s in steps)[:600])

    def notes(self, state, needed=None):
        reports = [f"- {t['id']} ({t['goal'][:100]}): observed: {self.summarise(t['evidence'])}; "
                   f"claimed: {t['report']}" for t in state["tasks"]
                   if t["status"] == "reported" and (needed is None or t["id"] in needed)]
        if not reports:
            return ""
        return ("Reports of earlier steps. They are the model's own claims, not verified facts: check what you rely on.\n"
                + "\n".join(reports)[-3000:])

    @staticmethod
    def summarise(evidence):
        changed = "changed " + ", ".join(evidence["files_changed"]) if evidence["files_changed"] else "no file changed"
        return f"{changed}, {evidence['tool_results']} successful tool calls"

    def phase_execute(self, state, mode):
        task = next((t for t in state["tasks"] if t["status"] == "pending"), None)
        if task is None or self.left(state) <= VERIFY_RESERVE:
            state["phase"] = "verify"
            return
        status = {t["id"]: t["status"] for t in state["tasks"]}
        if any(status.get(d) in {"failed", "blocked"} for d in task["depends"]):
            task["status"] = "blocked"
            return
        request = (f"Overall task, for context only: {state['contract']['request'][:3000]}\n\n"
                   f"Do only this step, then report what you found or changed: {task['goal']}")
        before = self.checkpoints.mark(state["id"])
        result = self.attempt(state, task["id"], request, min(TASK_STEPS, self.left(state) - VERIFY_RESERVE),
                              writes=task["writes"], think=mode["think"], notes=self.notes(state, set(task["depends"])))
        if result["status"] in INTERRUPTING:
            state.update(status="interrupted", outcome=result["status"])
            self.last = result
            return
        if result["status"] in {"protected_modified", "checkpoint_failed"}:
            self.last = result
            state.update(phase="done", outcome=result["status"])
            return
        if result["status"] == "limit_exceeded":
            self.last = result
            state.update(phase="done", outcome=result["status"])
            return
        evidence = self.evidence(state, result, before)
        problem = None
        if result["status"] != "model_finished_unverified":
            problem = result["status"]
        elif task["writes"] and state["contract"]["allow_write"] and not evidence["files_changed"]:
            problem = "the step was meant to edit and changed no file"
        elif not evidence["tool_results"]:
            problem = "nothing was observed: the step called no tool successfully, so its report rests on nothing"
        if problem is None:
            # Not "done": the runtime saw activity, it did not check that the goal is met. Only the final checks do.
            task.update(status="reported", report=(result["answer"] or "")[:REPORT_LIMIT], evidence=evidence,
                        files=sorted({o["args"]["path"] for o in result["observations"]
                                      if "path" in o.get("args", {}) and "error" not in o}))
            return
        task["problem"] = problem
        self.subdivide(state, task, result)

    def evidence(self, state, result, before):
        """What the runtime itself saw during one step."""
        rows = self.checkpoints.db.execute("SELECT DISTINCT path FROM checkpoints WHERE mission=? AND seq>?",
                                           (state["id"], before))
        seen = [o for o in result["observations"] if "tool" in o and "error" not in o]
        return {"tool_results": len(seen), "files_changed": sorted(path for (path,) in rows),
                "commands": sorted({o["args"].get("name", "") for o in seen if o["tool"] == "commands.run"})}

    def subdivide(self, state, task, result):
        """A step the model could not finish is split once more; past that it is recorded as failed."""
        steps = []
        if task["depth"] < MAX_DEPTH and self.left(state) > VERIFY_RESERVE + 2:
            steps = self.ask_plan(state, task["goal"], failure_report(result))
        if len(steps) < 2:
            task.update(status="failed", report="")
            self.decide(state, task["id"], "give up on the step", task["problem"])
            return
        children = self.new_tasks(steps, task["depth"] + 1, task["id"] + "x")
        for child in children:
            child["depends"] = child["depends"] or list(task["depends"])
            child["writes"] = child["writes"] and task["writes"]
        for other in state["tasks"]:
            if task["id"] in other["depends"]:
                other["depends"] = [d for d in other["depends"] if d != task["id"]] + [c["id"] for c in children]
        at = state["tasks"].index(task)
        state["tasks"][at:at + 1] = children
        self.decide(state, task["id"], f"split into {len(children)} steps", task["problem"])

    def phase_verify(self, state, mode):
        result = self.attempt(state, "verify", state["contract"]["request"], max(1, min(DIRECT_STEPS, self.left(state))),
                              final=True, think=mode["think"], notes=self.notes(state))
        self.judge(state, mode, result, after="repair")

    def phase_repair(self, state, mode):
        state["repairs"] += 1
        notes = "A previous attempt did not succeed. Keep what is already right and fix the cause.\n" \
                "Its report:\n" + as_data(state["failure"][-3000:])
        notes = "\n".join(filter(None, [self.notes(state), notes]))
        result = self.attempt(state, f"repair{state['repairs']}", state["contract"]["request"],
                              min(DIRECT_STEPS, self.left(state)), final=True, think=True, notes=notes)
        self.judge(state, mode, result, after="repair")

    def report(self, state):
        result = dict(self.last or state["last"])
        interrupted = state["status"] == "interrupted"
        if not interrupted:
            state["status"] = "done"
        contract = state["contract"]
        if (not interrupted and contract["rollback_on_failure"] and result["changes"]
                and result["status"] not in verdict.KEEPS_CHANGES):
            result["rollback"] = self.checkpoints.rollback(state["id"])
        self.store.save(state)
        result["verdict"].setdefault("coverage", {"status": "not_assessed"})
        result["metrics"] = self.runner.metrics.summary(self.measured)
        result.update(run=state["id"], mode=contract["mode"], resumable=interrupted, steps_used=state["steps_used"],
                      stop_reason=state.get("stop_reason"), attempts=list(islice(state["attempts"], 100)),
                      tasks=[{k: t[k] for k in ("id", "goal", "status", "depends", "evidence", "problem")}
                             for t in state["tasks"]])
        return result
