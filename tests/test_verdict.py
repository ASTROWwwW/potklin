import sys
import unittest
from unittest import mock
from potklin.checkpoint import Checkpoints
from potklin.execution import CommandSet
from tests import test_agent as base
from tests.test_agent import DONE, Script, call


class Verdict(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    run_agent = base.Agent.run_agent
    fix = base.Agent.fix

    def declare(self, **scripts):
        commands = {"test": [sys.executable, "tests/check.py"]}
        for name, body in scripts.items():
            commands[name] = [sys.executable, "-c", body]
        self.commands = CommandSet(self.root, commands)

    def solve(self, *after, **options):
        options.setdefault("checks", ["command:test"])
        model = Script(call("files.read", path="calc.py"), self.fix(), *after)
        return self.run_agent(model, steps=2 + len(after), allow_write=True, **options)

    def assert_state(self, result, status, outcome):
        self.assertEqual((result["status"], result["outcome"], result["verified"]),
                         (status, outcome, outcome == "verified"), result["verdict"])

    def test_budget_exhausted_before_the_review_is_only_partial(self):
        result = self.solve(review=True)
        self.assert_state(result, "partially_verified", "partial")
        self.assertEqual(result["verdict"]["review"], "not_completed")
        self.assertEqual(result["verdict"]["execution"], "budget_exhausted")

    def test_budget_exhausted_during_the_review_is_only_partial(self):
        result = self.solve(DONE, review=True)
        self.assert_state(result, "partially_verified", "partial")

    def test_a_completed_review_is_verified(self):
        result = self.solve(DONE, DONE, review=True)
        self.assert_state(result, "verified", "verified")
        self.assertEqual(result["verdict"], {"execution": "completed", "checks": "passed", "holdout": "none",
                                             "review": "completed", "integrity": []})

    def test_a_stalled_mission_is_not_reviewed(self):
        repeat = call("files.list", path=".")
        result = self.solve(repeat, repeat, repeat, repeat, review=True)
        self.assert_state(result, "partially_verified", "partial")
        self.assertEqual(result["verdict"]["execution"], "stalled")

    def test_without_checks_nothing_is_verified(self):
        result = self.run_agent(Script(DONE))
        self.assert_state(result, "model_finished_unverified", "unverified")
        self.assertEqual(result["verdict"]["checks"], "none")

    def test_a_checkpoint_error_voids_the_result(self):
        with mock.patch.object(Checkpoints, "paths", side_effect=OSError("disk")):
            result = self.solve(DONE)
        self.assert_state(result, "checkpoint_failed", "failed")
        self.assertIn("checkpoint", result["error"])

    def test_a_check_command_that_edits_files_voids_the_proof(self):
        (self.root / "notes.txt").write_text("keep", encoding="utf-8")
        self.declare(dirty="open('notes.txt', 'w').write('changed')")
        result = self.solve(DONE, checks=["command:test", "command:dirty"])
        self.assert_state(result, "partially_verified", "partial")
        self.assertTrue(any("notes.txt" in issue for issue in result["verdict"]["integrity"]), result["verdict"])

    def test_a_command_run_by_the_model_leaves_changes_the_diff_cannot_show(self):
        (self.root / "notes.txt").write_text("keep", encoding="utf-8")
        self.declare(tidy="import os; os.remove('notes.txt')")
        result = self.solve(call("commands.run", name="tidy"), DONE)
        self.assert_state(result, "partially_verified", "partial")
        self.assertEqual(result["untracked_changes"], {"created": [], "modified": [], "deleted": ["notes.txt"]})

    def test_a_new_file_from_a_command_is_not_part_of_the_proof(self):
        self.declare(report="open('report.txt', 'w').write('x')")
        result = self.solve(call("commands.run", name="report"), DONE)
        self.assert_state(result, "partially_verified", "partial")
        self.assertEqual(result["untracked_changes"]["created"], ["report.txt"])

    def test_coverage_data_left_by_a_test_run_is_tolerated(self):
        self.declare(measure="open('.coverage', 'w').write('x')")
        result = self.solve(call("commands.run", name="measure"), DONE)
        self.assert_state(result, "verified", "verified")

    def test_file_checks_see_what_the_commands_left(self):
        self.declare(wipe="import pathlib; pathlib.Path('calc.py').unlink(missing_ok=True)")
        result = self.run_agent(Script(DONE, DONE), checks=["exists:calc.py", "command:wipe"])
        self.assertEqual([r["passed"] for r in result["checks"]], [False, True])
        self.assertEqual([r["check"] for r in result["checks"]], ["exists:calc.py", "command:wipe"])
        self.assertFalse(result["verified"])


if __name__ == "__main__":
    unittest.main()
