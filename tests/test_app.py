import tempfile
import unittest
from pathlib import Path
from potklin.app import history_budget, read_only_mission
from potklin.core import Journal
from potklin.orchestrator import RunStore
from tests.test_agent import Script, call


class Window(unittest.TestCase):
    def test_the_window_runs_the_same_orchestrator_without_any_write_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a.txt").write_text("42", encoding="utf-8")
            model = Script(call("files.read", path="a.txt"), call("files.create", path="b.txt", text="x"), "it says 42")
            result = read_only_mission(tmp, "fake", Path(tmp, "journal.sqlite3"), "what does a.txt say?",
                                       lambda name, **options: model)
            self.assertEqual((result["status"], result["mode"], result["outcome"]),
                             ("model_finished_unverified", "standard", "unverified"))
            self.assertIn("error", result["observations"][1])
            self.assertFalse(Path(tmp, "b.txt").exists())
            self.assertEqual(result["metrics"]["model_calls"], 3)
            journal = Journal(Path(tmp, "journal.sqlite3"))
            try:
                self.assertEqual(RunStore(journal.db).list()[0]["run"], result["run"])
            finally:
                journal.close()

    def test_the_history_budget_follows_the_context(self):
        self.assertEqual([history_budget(c) for c in (6000, 24576, 10**6)], [4000, 37152, 128000])


if __name__ == "__main__":
    unittest.main()
