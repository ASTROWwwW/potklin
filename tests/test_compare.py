import argparse
import tempfile
import unittest
from scripts.agent_eval import run_one
from scripts.compare_engines import configurations, rotated, summarise
from tests.test_agent import DONE, Script, call


class Harness(unittest.TestCase):
    def run_row(self, mode, *replies):
        args = argparse.Namespace(steps=25, context=24576, think=False, guarded=True, review=False, trace=False, mode=mode)
        with tempfile.TemporaryDirectory() as workdir:
            return run_one("bugfix", 7, Script(*replies), args, workdir)

    def test_every_mode_produces_a_graded_row_with_its_costs(self):
        plan = {"tasks": [{"id": "a", "goal": "only step"}]}
        for mode, replies in ((None, (DONE, DONE)), ("standard", (DONE, DONE)),
                              ("auto", (DONE, DONE, plan, DONE, DONE)), ("deep", (plan, DONE, DONE, DONE, DONE))):
            with self.subTest(mode=mode):
                row = self.run_row(mode, *replies)
                self.assertEqual((row["task"], row["verified"], row["oracle"], row["false_proof"]),
                                 ("bugfix", False, False, False), row)
                self.assertEqual(row["model_calls"], len(replies))

    def test_the_order_of_configurations_rotates(self):
        labels = [c[0] for c in configurations(".")]
        self.assertEqual(labels, ["rc2", "standard", "auto", "deep"])
        self.assertEqual({rotated(labels, turn)[0] for turn in range(4)}, set(labels))

    def test_extras_run_as_their_own_configurations(self):
        labels = [c[0] for c in configurations(".", ["skills", "coverage"], "auto")]
        self.assertEqual(labels[-2:], ["auto+skills", "auto+coverage"])
        self.assertEqual(configurations(None, ["coverage"])[-1][2], ["--mode", "standard", "--coverage"])
        with self.assertRaisesRegex(ValueError, "independently"):
            configurations(None, ["memory"])

    def test_extras_reach_the_mission(self):
        args = argparse.Namespace(steps=25, context=24576, think=False, guarded=True, review=False, trace=False,
                                  mode="standard", skills=True, coverage=False, memory_notes=None)
        model = Script(DONE, DONE)
        with tempfile.TemporaryDirectory() as workdir:
            row = run_one("pagination", 7, model, args, workdir)
        self.assertIn("### Skill:", model.prompts[0][1]["content"])
        self.assertEqual((row["coverage"], row["prompt_tokens"]), ("not_assessed", 0))

    def test_invalid_rows_never_enter_the_figures(self):
        def row(config, task, oracle, seconds, valid=True, verified=False, false_proof=False):
            return {"config": config, "task": task, "variant": 1, "oracle": oracle, "seconds": seconds,
                    "valid": valid, "verified": verified, "false_proof": false_proof}

        report = summarise([row("rc2", "a", False, 10), row("auto", "a", True, 30, verified=True),
                            row("rc2", "b", True, 10), row("auto", "b", False, 20, false_proof=True),
                            row("rc2", "c", True, 1), row("auto", "c", False, 999, valid=False)])
        self.assertEqual(report["configurations"]["auto"], {
            "median_seconds_to_correct_verified": 30, "tokens": None,
            "runs": 2, "invalid": 1, "correct": 1, "correct_and_verified": 1, "false_proofs": 1,
            "median_seconds": 25.0, "median_seconds_when_correct": 30, "model_calls": None})
        self.assertEqual(report["paired"]["auto against rc2"],
                         {"pairs": 2, "gained": 1, "lost": 1, "median_time_ratio": 2.5})


if __name__ == "__main__":
    unittest.main()
