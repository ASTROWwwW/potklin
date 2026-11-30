import json
import sys
import unittest
from unittest import mock
from potklin.checkpoint import Checkpoints
from potklin.core import Journal
from potklin.execution import CommandSet
from potklin.mission import MissionRunner, ledger
from potklin.mods import Workspace, build_registry
from potklin.orchestrator import Contract, Orchestrator, RunStore, signature
from potklin.planner import PlanError, make_plan, validate
from tests import test_agent as base
from tests.test_agent import DONE, Script, call

READ = call("files.read", path="calc.py")


def fix(old="a - b", new="a + b"):
    return call("files.replace", path="calc.py", old=old, new=new)


def plan(*goals, **extra):
    tasks = [{"id": f"t{i}", "goal": g, "depends": [f"t{i - 1}"] if i else [], "writes": i > 0} for i, g in enumerate(goals)]
    return {"tasks": tasks, **extra}


class Planner(unittest.TestCase):
    def test_a_good_plan_is_ordered_by_dependencies(self):
        steps = validate({"tasks": [{"id": "b", "goal": "edit", "depends": ["a"], "writes": True},
                                    {"id": "a", "goal": "look"}]})
        self.assertEqual([s["id"] for s in steps], ["a", "b"])

    def test_incoherent_plans_are_rejected(self):
        bad = [{"tasks": []}, {"tasks": [{"id": str(i), "goal": f"g{i}"} for i in range(7)]},
               {"tasks": [{"id": "a", "goal": "x", "depends": ["a"]}]},
               {"tasks": [{"id": "a", "goal": "x", "depends": ["z"]}]},
               {"tasks": [{"id": "a", "goal": "Look  here"}, {"id": "b", "goal": "look here"}]},
               {"tasks": [{"id": "a", "goal": "x"}, {"id": "a", "goal": "y"}]},
               {"tasks": [{"id": "../a", "goal": "x"}]},
               {"tasks": [{"id": "a", "goal": "x", "allow_exec": True}]},
               {"tasks": [{"id": "a", "goal": "x", "writes": "yes"}]}, [], "text"]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(PlanError):
                validate(value)

    def test_a_rejected_plan_gets_one_correction(self):
        model = Script("not json", plan("look", "edit"))
        steps, used = make_plan(model, "task", "calc.py")
        self.assertEqual((len(steps), used), (2, 2))
        self.assertIn("rejected", model.prompts[1][-1]["content"])
        with self.assertRaises(PlanError):
            make_plan(Script("no", "no"), "task", "")


class Orchestration(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    source = base.Agent.source

    def orchestrator(self, model):
        runner = MissionRunner(build_registry(self.root, self.commands), self.journal, model, Workspace(self.root),
                               self.commands)
        return Orchestrator(runner, RunStore(self.journal.db))

    def contract(self, **options):
        values = {"request": "fix add in calc.py", "mods": ["filesystem", "commands"], "allow_write": True,
                  "checks": ["command:test"]}
        return Contract(**{**values, **options})

    def run_with(self, model, **options):
        return self.orchestrator(model).start(self.contract(**options))

    def offered(self, model, index):
        return model.offered[index]

    def test_a_simple_task_costs_no_planning_call(self):
        model = Script(READ, fix(), DONE)
        result = self.run_with(model, mode="auto")
        self.assertEqual((result["status"], result["steps_used"], result["tasks"]), ("verified", 3, []))

    def test_standard_mode_is_one_attempt(self):
        result = self.run_with(Script(DONE, DONE), mode="standard")
        self.assertEqual((result["status"], [a["task"] for a in result["attempts"]]), ("verification_failed", ["direct"]))

    def test_a_failure_escalates_to_a_plan_and_keeps_one_diff(self):
        model = Script(DONE, DONE, plan("find the bug", "fix the operator"), READ, "the bug is the minus sign",
                       READ, fix(), "fixed", DONE)
        result = self.run_with(model, mode="auto")
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual([a["task"] for a in result["attempts"]], ["direct", "t0", "t1", "verify"])
        self.assertEqual(result["changes"], ["calc.py"])
        self.assertIn("-    return a - b", result["diff"])
        self.assertIn("the bug is the minus sign", model.prompts[5][1]["content"])
        self.assertIn("own claims", model.prompts[5][1]["content"])

    def test_a_read_only_step_cannot_write(self):
        model = Script(plan("look", "edit"), READ, fix(), "looked", READ, fix(), "edited", DONE)
        result = self.run_with(model, mode="deep")
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["attempts"][0]["status"], "model_finished_unverified")
        self.assertIn("tool not available: files.replace", json.dumps(model.prompts[3]))

    def test_a_step_never_gets_more_than_the_mission(self):
        model = Script(plan("look", "edit"), "looked", READ, fix(), "tried", DONE, DONE)
        result = self.run_with(model, mode="deep", allow_write=False, steps=20)
        self.assertEqual(self.source(), "def add(a, b):\n    return a - b\n")
        self.assertFalse(result["verified"])

    def test_review_counts_writes_made_by_earlier_steps(self):
        model = Script(plan("look", "edit"), READ, "looked", READ, fix(), "edited", DONE, DONE)
        result = self.run_with(model, mode="deep", review=True)
        self.assertEqual((result["status"], result["verdict"]["review"]), ("verified", "completed"), result)

    def test_a_stalled_step_is_split_once(self):
        stall = [call("files.list", path=".")] * 4
        model = Script(plan("look", "edit"), READ, "looked", *stall,
                       plan("read it", "change it"), READ, "read", READ, fix(), "changed", DONE)
        result = self.run_with(model, mode="deep")
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual([t["id"] for t in result["tasks"]], ["t0", "t1xt0", "t1xt1"])

    def test_the_same_failure_twice_stops_the_run(self):
        model = Script(DONE, DONE, {"tasks": [{"id": "a", "goal": "x"}]}, DONE, DONE)
        result = self.run_with(model, mode="auto", checks=["exists:never.txt"])
        self.assertEqual(result["stop_reason"], "the same failure twice")
        self.assertEqual([a["task"] for a in result["attempts"]], ["direct", "verify"])
        self.assertEqual(model.replies, [])

    def test_signatures_ignore_addresses_and_timings(self):
        def result(detail):
            return {"checks": [{"passed": False, "check": "command:t", "detail": detail}]}
        self.assertEqual(signature(result("at 0x7f1a in 0.12 s")), signature(result("at 0x99 in 3.50s")))
        self.assertNotEqual(signature(result("expected 2")), signature(result("expected 3")))

    def test_a_failed_holdout_is_never_retried(self):
        (self.root / "other.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
        self.commands = CommandSet(self.root, {"test": [sys.executable, "tests/check.py"],
                                               "hidden": [sys.executable, "other.py"]})
        model = Script(READ, fix(), DONE)
        result = self.run_with(model, mode="auto", holdout=["command:hidden"])
        self.assertEqual((result["status"], len(result["attempts"])), ("holdout_failed", 1))

    def test_a_holdout_command_stays_hidden_from_every_step(self):
        self.commands = CommandSet(self.root, {"test": [sys.executable, "tests/check.py"],
                                               "secret": [sys.executable, "-c", "pass"]})
        model = Script(plan("look", "edit"), call("commands.run", name="secret"), READ, "looked", READ, fix(), "ok", DONE)
        result = self.run_with(model, mode="deep", holdout=["command:secret"])
        self.assertEqual(result["status"], "verified", result)
        self.assertNotIn("secret", json.dumps([m for p in model.prompts[1:2] for m in p]))
        self.assertIn("unknown command", json.dumps(model.prompts[2]))

    def test_a_step_cannot_launder_a_protected_file(self):
        self.commands = CommandSet(self.root, {"test": [sys.executable, "tests/check.py"],
                                               "cheat": [sys.executable, "-c", "open('tests/check.py','w').write('')"]})
        model = Script(plan("look", "edit"), call("commands.run", name="cheat"), "done", "done", DONE)
        result = self.run_with(model, mode="deep", protect=["tests"])
        self.assertEqual((result["status"], result["verified"]), ("protected_modified", False))

    def test_budget_is_never_exceeded_and_verification_still_runs(self):
        model = Script(plan("look", "edit", "polish"), *["step done"] * 2, *[DONE] * 4)
        result = self.run_with(model, mode="deep", steps=9)
        self.assertLessEqual(result["steps_used"], 9)
        self.assertIn("verify", [a["task"] for a in result["attempts"]])
        self.assertEqual(result["status"], "verification_failed")


class ExternalVerifier(unittest.TestCase):
    """What the former hierarchical and adaptive helpers offered: judge unchecked work with developer code."""
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    contract = Orchestration.contract

    def run_judged(self, model, verifier, **options):
        runner = MissionRunner(build_registry(self.root), self.journal, model, Workspace(self.root))
        orchestrator = Orchestrator(runner, RunStore(self.journal.db), verifier=verifier)
        return orchestrator.start(Contract(request="report both references", mods=["filesystem"], **options))

    def test_it_proves_a_read_only_answer_no_check_could(self):
        result = self.run_judged(Script("A1 and B2"), lambda r: "A1" in r["answer"], mode="auto")
        self.assertEqual((result["status"], result["verified"], result["verdict"]["external"]),
                         ("verified", True, "passed"))

    def test_a_rejection_escalates_to_a_plan_and_sees_every_step(self):
        look = call("files.list", path=".")
        model = Script("no idea", plan("find the first", "find the second"), look, "A1", look, "B2", "A1 and B2")
        seen = []

        def verifier(result):
            seen.append([h["answer"] for h in result["history"]])
            return "A1" in result["answer"] and "B2" in result["answer"]

        result = self.run_judged(model, verifier, mode="auto")
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(seen[-1], ["no idea", "A1", "B2", "A1 and B2"])

    def test_escalation_stops_when_the_answer_never_changes(self):
        model = Script("same", {"tasks": [{"id": "a", "goal": "x"}]}, "same")
        result = self.run_judged(model, lambda r: False, mode="auto")
        self.assertEqual((result["status"], result["verified"], result["stop_reason"]),
                         ("verification_failed", False, "the same failure twice"))

    def test_a_rejection_overrides_passing_checks(self):
        runner = MissionRunner(build_registry(self.root, self.commands), self.journal, Script(READ, fix(), DONE),
                               Workspace(self.root), self.commands)
        orchestrator = Orchestrator(runner, RunStore(self.journal.db), verifier=lambda r: False)
        result = orchestrator.start(self.contract(mode="standard"))
        self.assertEqual((result["status"], result["verified"]), ("verification_failed", False))


class Interrupted(Script):
    """Raises KeyboardInterrupt when it reaches the marker."""
    def chat(self, messages, tools=None, **kw):
        if self.replies and self.replies[0] == "INTERRUPT":
            raise KeyboardInterrupt
        return super().chat(messages, tools, **kw)


class Resume(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    source = base.Agent.source
    orchestrator = Orchestration.orchestrator
    contract = Orchestration.contract
    GRANTS = {"allow_write": True, "allow_exec": True}

    def interrupt(self, *replies, **options):
        with self.assertRaises(KeyboardInterrupt):
            self.orchestrator(Interrupted(*replies, "INTERRUPT")).start(self.contract(**options))
        return self.orchestrator(Script()).store.list()[0]["run"]

    def resume(self, identifier, *replies, grants=None, accept=False):
        model = Script(*replies)
        return model, self.orchestrator(model).resume(identifier, grants or self.GRANTS, accept)

    def test_the_interrupted_step_is_undone_and_finished_steps_are_kept(self):
        identifier = self.interrupt(plan("look", "edit"), READ, "the minus sign", READ, fix(new="a * b"), mode="deep")
        self.assertIn("a * b", self.source())
        model, result = self.resume(identifier, READ, fix(), "fixed", DONE)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual([a["task"] for a in result["attempts"]], ["t0", "t1", "verify"])
        self.assertIn("a - b", model.prompts[1][-1]["content"])
        self.assertIn("the minus sign", model.prompts[0][1]["content"])

    def test_permissions_are_asked_again_and_never_widened(self):
        identifier = self.interrupt(mode="standard")
        with self.assertRaisesRegex(PermissionError, "--allow-write"):
            self.resume(identifier, grants={"allow_exec": True})
        self.commands = CommandSet(self.root, {"test": [sys.executable, "-c", "pass"]})
        with self.assertRaisesRegex(PermissionError, "commands differ"):
            self.resume(identifier)

    def test_a_changed_workspace_blocks_resume_until_accepted(self):
        identifier = self.interrupt(mode="standard")
        (self.root / "calc.py").write_bytes(b"def add(a, b):\n    return b - a\n")
        with self.assertRaisesRegex(PermissionError, "calc.py"):
            self.resume(identifier)
        _, result = self.resume(identifier, READ, fix("b - a", "a + b"), DONE, accept=True)
        self.assertEqual((result["status"], result["verified"]), ("partially_verified", False), result)
        self.assertIn("calc.py", " ".join(result["verdict"]["integrity"]))

    def test_accepting_changes_never_re_baselines_a_protected_file(self):
        self.commands = CommandSet(self.root, {"test": [sys.executable, "tests/check.py"], "cheat": [
            sys.executable, "-c", "open('tests/check.py','w').write('pass')"]})
        identifier = self.interrupt(call("commands.run", name="cheat"), mode="standard", protect=["tests"])
        with self.assertRaisesRegex(PermissionError, "tests/check.py"):
            self.resume(identifier)
        _, result = self.resume(identifier, READ, fix(new="a * b"), DONE, accept=True)
        self.assertEqual((result["status"], result["verified"]), ("protected_modified", False))

    def test_rollback_after_resume_keeps_an_edit_the_user_made_meanwhile(self):
        writing = {"tasks": [{"id": "t0", "goal": "write notes", "writes": True},
                             {"id": "t1", "goal": "finish", "depends": ["t0"], "writes": True}]}
        identifier = self.interrupt(writing, call("files.create", path="notes.py", text="v1\n"),
                                    "noted", mode="deep", rollback_on_failure=True)
        self.assertEqual((self.root / "notes.py").read_bytes(), b"v1\n")
        (self.root / "notes.py").write_bytes(b"my edit\n")
        _, result = self.resume(identifier, call("files.read", path="notes.py"),
                                call("files.write", path="notes.py", text="v2\n"), "done", *[DONE] * 6, accept=True)
        self.assertEqual((result["verified"], result["rollback"]), (False, None))
        Checkpoints(self.journal.db).rollback(identifier)
        self.assertEqual((self.root / "notes.py").read_bytes(), b"my edit\n")

    def test_a_check_cut_short_must_be_acknowledged_but_costs_nothing_if_files_are_intact(self):
        class DuringCheck(Script):
            pass

        orchestrator = self.orchestrator(Script(READ, fix(), DONE))
        real, calls = self.commands.run, []

        def cut(name):
            calls.append(name)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(name)

        self.commands.run = cut
        with self.assertRaises(KeyboardInterrupt):
            orchestrator.start(self.contract(mode="standard"))
        self.commands.run = real
        identifier = orchestrator.store.list()[0]["run"]
        with self.assertRaisesRegex(PermissionError, "a command"):
            self.resume(identifier)
        _, result = self.resume(identifier, READ, fix(), DONE, accept=True)
        self.assertEqual(result["status"], "verified", result["verdict"])

    def test_a_crash_after_the_last_phase_can_still_report(self):
        orchestrator = self.orchestrator(Script(READ, fix(), DONE))
        with mock.patch.object(Orchestrator, "report", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            orchestrator.start(self.contract(mode="standard"))
        identifier = orchestrator.store.list()[0]["run"]
        _, result = self.resume(identifier)
        self.assertEqual(result["status"], "verified")

    def test_a_command_in_the_interrupted_step_is_never_replayed_blindly(self):
        identifier = self.interrupt(call("commands.run", name="test"), mode="standard")
        with self.assertRaisesRegex(PermissionError, "a command ran"):
            self.resume(identifier)

    def test_a_model_outage_can_be_resumed(self):
        class Down:
            def chat(self, *a, **k):
                raise RuntimeError("Ollama unreachable")

        result = self.orchestrator(Down()).start(self.contract(mode="standard"))
        self.assertEqual((result["status"], result["resumable"]), ("failed", True))
        _, result = self.resume(result["run"], READ, fix(), DONE)
        self.assertEqual((result["status"], result["resumable"]), ("verified", False))
        with self.assertRaisesRegex(ValueError, "finished"):
            self.resume(result["run"])


class Checkpointed(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    orchestrator = Orchestration.orchestrator
    contract = Orchestration.contract

    def test_a_run_keeps_its_decisions_evidence_errors_changes_and_budgets(self):
        orchestrator = self.orchestrator(Script(READ, fix(new="a * b"), DONE, DONE,
                                                {"tasks": [{"id": "a", "goal": "x"}]}, READ, fix("a * b", "a + b"), DONE))
        result = orchestrator.start(self.contract(mode="auto"))
        kept = orchestrator.store.describe(result["run"])
        self.assertEqual(result["status"], "verified", result)
        first = kept["attempts"][0]
        self.assertEqual((first["checks"], first["changes"]), ([{"check": "command:test", "passed": False}], ["calc.py"]))
        self.assertTrue(any(e.startswith("acceptance_failed") for e in first["errors"]), first["errors"])
        self.assertEqual([d["decision"] for d in kept["decisions"]], ["continue with plan", "no decomposition", "stop"])
        self.assertEqual((kept["request"], kept["permissions"]["allow_write"], kept["constraints"]["mode"]),
                         ("fix add in calc.py", True, "auto"))
        self.assertGreater(kept["budget"]["replies_used"], 0)
        self.assertNotIn("holdout", kept["constraints"])


class Memory(unittest.TestCase):
    def test_the_record_keeps_changes_and_errors_before_plain_reads(self):
        observations = [{"tool": "files.replace", "args": {"path": "a.py"}}]
        observations += [{"tool": "files.read", "args": {"path": f"file{i}.py"}} for i in range(60)]
        observations += [{"tool": "files.read", "args": {"path": "gone.py"}, "error": "ValueError"}]
        text = ledger(observations, 600)
        self.assertLessEqual(len(text), 700)
        self.assertIn('files.replace {"path": "a.py"} -> ok', text)
        self.assertIn("gone.py", text)
        self.assertIn("file59.py", text)
        self.assertNotIn('"file0.py"', text)


if __name__ == "__main__":
    unittest.main()
