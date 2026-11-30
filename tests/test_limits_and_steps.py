"""Whole-mission ceilings, and what a plan step must show besides its own report."""
import sys
import time
import unittest
from potklin.execution import CommandSet
from potklin.limits import Limits
from potklin.mission import MissionRunner
from potklin.mods import Workspace, build_registry
from tests import test_agent as base
from tests.test_agent import DONE, Script, call
from tests.test_orchestrator import READ, Orchestration, Resume, fix, plan


class Slow(Script):
    def chat(self, messages, tools=None, **kw):
        time.sleep(0.4)
        return super().chat(messages, tools=tools, **kw)


class Ceilings(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    source = base.Agent.source
    orchestrator = Orchestration.orchestrator
    contract = Orchestration.contract
    run_with = Orchestration.run_with

    def test_a_mission_stops_when_its_time_is_spent(self):
        model = Slow(*[call("files.read_lines", path="calc.py", start="1", count=str(n)) for n in range(1, 30)])
        result = self.run_with(model, mode="auto", max_seconds=1)
        self.assertEqual((result["status"], result["verified"], result["outcome"]), ("limit_exceeded", False, "blocked"))
        self.assertIn("time", result["limit"])
        self.assertLess(len(model.prompts), 6)

    def test_a_command_cannot_outlive_the_mission(self):
        self.commands = CommandSet(self.root, {"test": [sys.executable, "-c", "import time; time.sleep(60)"]})
        started = time.monotonic()
        result = self.run_with(Script(DONE), mode="standard", max_seconds=2)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((result["status"], result["verified"]), ("limit_exceeded", False))

    def test_a_command_filling_the_disk_is_stopped(self):
        body = ("import time\nwith open('fill.bin','wb') as f:\n    while True:\n"
                "        f.write(b'x' * 1_000_000); f.flush(); time.sleep(0.02)\n")
        self.commands = CommandSet(self.root, {"test": [sys.executable, "tests/check.py"],
                                               "fill": [sys.executable, "-c", body]})
        started = time.monotonic()
        result = self.run_with(Script(call("commands.run", name="fill"), DONE), mode="standard", max_disk_mb=8)
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual((result["status"], result["verified"]), ("limit_exceeded", False))
        self.assertIn("disk", result["limit"])
        self.assertLess((self.root / "fill.bin").stat().st_size, 120_000_000)

    def test_file_tools_count_against_the_disk_ceiling(self):
        writes = [call("files.create", path=f"f{n}.txt", text="x" * 60000) for n in range(40)]
        result = self.run_with(Script(*writes), mode="standard", max_disk_mb=1, checks=[])
        self.assertEqual(result["status"], "limit_exceeded")
        self.assertLess(len(list(self.root.glob("f*.txt"))), 25)

    def test_limits_survive_a_resume(self):
        limits = Limits(self.root, 100, 1 << 30, spent=99.5)
        self.assertLess(limits.remaining(), 1)
        time.sleep(0.6)
        self.assertIn("time", limits.breached())

    def test_bad_ceilings_are_refused(self):
        for values in ({"max_seconds": 0}, {"max_disk_mb": 0}, {"max_seconds": 10**7}):
            with self.assertRaises(ValueError):
                self.run_with(Script(DONE), mode="standard", **values)


class StepEvidence(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    orchestrator = Orchestration.orchestrator
    contract = Orchestration.contract
    run_with = Orchestration.run_with

    def statuses(self, result):
        return {t["id"]: t["status"] for t in result["tasks"]}

    def test_a_report_without_any_observation_is_not_a_step_done(self):
        model = Script(plan("look", "edit"), "I looked everywhere", {"tasks": [{"id": "a", "goal": "x"}]},
                       DONE, DONE)
        result = self.run_with(model, mode="deep")
        self.assertEqual(self.statuses(result), {"t0": "failed", "t1": "blocked"})
        self.assertIn("nothing was observed", result["tasks"][0]["problem"])

    def test_a_writing_step_that_changed_nothing_is_not_a_step_done(self):
        model = Script(plan("look", "edit"), READ, "the minus sign", READ, "I fixed it",
                       {"tasks": [{"id": "a", "goal": "x"}]}, DONE, DONE)
        result = self.run_with(model, mode="deep")
        self.assertEqual(self.statuses(result), {"t0": "reported", "t1": "failed"})
        self.assertIn("changed no file", result["tasks"][1]["problem"])
        self.assertFalse(result["verified"])

    def test_the_best_a_step_can_be_is_reported_with_observed_evidence(self):
        model = Script(plan("look", "edit"), READ, "the minus sign", READ, fix(), "fixed", DONE)
        result = self.run_with(model, mode="deep")
        self.assertEqual((result["status"], self.statuses(result)), ("verified", {"t0": "reported", "t1": "reported"}))
        self.assertEqual(result["tasks"][1]["evidence"]["files_changed"], ["calc.py"])
        self.assertEqual(result["tasks"][0]["evidence"]["tool_results"], 1)
        notes = model.prompts[-1][1]["content"]
        self.assertIn("observed: changed calc.py", notes)
        self.assertIn("claimed: ", notes)


if __name__ == "__main__":
    unittest.main()
