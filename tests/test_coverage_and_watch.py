"""Coverage and the memory watch through the real engine, orchestrator and command line."""
import json
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
from potklin.__main__ import main
from potklin.app import assemble
from potklin.core import Journal
from potklin.execution import CommandSet
from potklin.ollama import Ollama
from potklin.orchestrator import Contract
from potklin.watchdog import ResourceSuspend, Watchdog
from tests import test_agent as base
from tests.test_agent import DONE, Script, call
from tests.test_coverage import STRICT, VERSION, Confirming, case
from tests.test_measure import Stream
from tests.test_staging import read_all

VISIBLE = "import sys; sys.path.insert(0, '.'); from version import parse_version; assert parse_version('3.14') == (3, 14)"
STUB = 'def parse_version(text):\n    """Return (major, minor) from text like "3.14". Both parts are decimal digits.\n    Raise ValueError for anything else."""\n    raise NotImplementedError\n'
SPEC = ({"cases": [case("R1", "parse_version", ["3.14"], returns=[3, 14]),
                   case("R2", "parse_version", ["10.2"], returns=[10, 2]),
                   case("R3", "parse_version", ["abc"], raises="ValueError")]},
        {"cases": [case("R3", "parse_version", [""], raises="ValueError")]})
DIRE = {"ram_free_gb": 30.0, "commit_free_gb": 0.1}
FINE = {"ram_free_gb": 30.0, "commit_free_gb": 20.0}


def writing(version):
    return (call("files.read", path="version.py"), call("files.write", path="version.py", text=version), DONE)


class Base(unittest.TestCase):
    def setUp(self):
        base.Agent.setUp(self)
        (self.root / "version.py").write_text(STUB, encoding="utf-8")
        self.commands = CommandSet(self.root, {"test": [sys.executable, "-c", VISIBLE]})

    tearDown = base.Agent.tearDown

    def orchestrator(self, model, watchdog=None, commands=True):
        return assemble(model, self.journal, self.root, self.commands if commands else None, watchdog=watchdog)

    def contract(self, **options):
        values = {"request": "Implement parse_version in version.py as documented.", "mods": ["filesystem", "commands"],
                  "allow_write": True, "only": ["version.py"], "checks": ["command:test"]}
        return Contract(**{**values, **options})


class CoverageThroughTheRuntime(Base):
    def run_covered(self, version, **options):
        model = Confirming(*SPEC, *writing(version))
        return model, self.orchestrator(model).start(self.contract(coverage=True, **options))

    def test_without_coverage_the_weak_solution_is_verified_and_says_nothing_was_assessed(self):
        result = self.orchestrator(Script(*writing(VERSION))).start(self.contract())
        self.assertEqual((result["status"], result["verdict"]["coverage"]), ("verified", {"status": "not_assessed"}))

    def test_with_coverage_the_same_solution_is_not_verified(self):
        model, result = self.run_covered(VERSION)
        self.assertEqual((result["status"], result["verified"], result["outcome"], result["verdict"]["checks"]),
                         ("requirements_failed", False, "failed", "passed"), result["verdict"]["coverage"])
        self.assertIn("-3.14", json.dumps(result["verdict"]["coverage"]["failed"]))
        self.assertTrue(result["verdict"]["coverage"]["discriminating"])

    def test_a_solution_that_meets_the_requirements_stays_verified(self):
        _, result = self.run_covered(STRICT)
        self.assertEqual((result["status"], result["verdict"]["coverage"]["status"]), ("verified", "passed"),
                         result["verdict"]["coverage"])
        self.assertEqual(result["metrics"]["by_kind"]["specify"]["calls"], 3)
        self.assertEqual(result["steps_used"], 6)

    def test_criteria_exist_before_the_agent_acts_and_it_never_sees_them(self):
        model, result = self.run_covered(STRICT)
        self.assertIn("never see", model.prompts[0][0]["content"])
        executor = json.dumps(model.prompts[3:])
        for secret in ("10.2", "-3.14", "3.14?"):
            self.assertNotIn(secret, executor)
        kept = self.orchestrator(Script()).store.load(result["run"])
        self.assertGreater(len(kept["criteria"]["cases"]), 8)
        self.assertEqual([p.name for p in self.root.rglob("*criteria*")], [])

    def test_a_failed_criterion_is_final_and_never_rolls_work_back(self):
        model = Confirming(*SPEC, *writing(VERSION))
        result = self.orchestrator(model).start(self.contract(coverage=True, mode="auto", rollback_on_failure=True))
        self.assertEqual(([a["task"] for a in result["attempts"]], result["rollback"], model.replies),
                         (["direct"], None, []))
        self.assertIn("major, minor", (self.root / "version.py").read_text())

    def test_criteria_that_cannot_be_written_leave_the_result_partial(self):
        model = Script("no", "no", *writing(STRICT))
        result = self.orchestrator(model).start(self.contract(coverage=True))
        self.assertEqual((result["status"], result["verdict"]["coverage"]["status"]),
                         ("partially_verified", "not_assessed"))

    def test_it_needs_permission_to_run_code(self):
        with self.assertRaisesRegex(PermissionError, "execute"):
            self.orchestrator(Script(), commands=False).start(self.contract(coverage=True, checks=[]))


class Watching(Base):
    def dog(self, readings):
        queue = list(readings)
        dog = Watchdog(sample=lambda: queue.pop(0) if len(queue) > 1 else queue[0])
        dog.interval = 0.01
        return dog

    def critical(self, then=(DIRE,)):
        dog = self.dog([DIRE, DIRE, *then])
        dog.observe()
        dog.observe()
        return dog

    def test_critical_memory_suspends_before_the_request_and_resumes_later(self):
        dog = self.critical()
        real = dog.gate
        model = Script()
        with mock.patch.object(dog, "gate", lambda relieve=None: real(relieve, wait=0.05, pause=lambda: None)):
            result = self.orchestrator(model, dog).start(self.contract())
        self.assertEqual((result["status"], result["outcome"], result["resumable"], model.prompts),
                         ("suspended", "blocked", True, []))
        self.assertEqual(result["checks"], [])
        later = self.orchestrator(Script(*writing(STRICT))).resume(result["run"], {"allow_write": True, "allow_exec": True})
        self.assertEqual(later["status"], "verified", later["verdict"])

    def test_freeing_the_model_is_tried_a_limited_number_of_times(self):
        dog, freed = self.critical(then=(FINE,)), []
        for expected in (None, None):
            dog.level = "critical"
            dog.gate(lambda: (freed.append(True), setattr(dog, "level", "ok")), wait=1, pause=lambda: None)
        dog.level = "critical"
        with self.assertRaisesRegex(ResourceSuspend, "again"):
            dog.gate(lambda: freed.append(True))
        self.assertEqual(len(freed), 2)

    def test_a_command_is_stopped_when_memory_turns_critical(self):
        reasons = [None] * 3 + ["commit_free_gb 0.1 below 1.5"] * 50
        self.commands = CommandSet(self.root, {"test": [sys.executable, "-c", "import time; time.sleep(60)"]})
        self.commands.abort = lambda: reasons.pop(0) if len(reasons) > 1 else reasons[0]
        started = time.monotonic()
        with self.assertRaisesRegex(ResourceSuspend, "commit_free_gb"):
            self.commands.run("test")
        self.assertLess(time.monotonic() - started, 20)

    def test_a_reply_in_progress_is_dropped(self):
        client = Ollama("m")
        client.abort = lambda: "commit_free_gb 0.1 below 1.5"
        with mock.patch.object(Ollama, "open", return_value=Stream({"message": {"content": "a"}})), \
                self.assertRaisesRegex(ResourceSuspend, "reply dropped"):
            client.chat([])

    def test_one_watch_covers_replies_commands_and_requests(self):
        dog, client = Watchdog(sample=lambda: FINE), Ollama("m")
        orchestrator = assemble(client, self.journal, self.root, self.commands, watchdog=dog)
        self.assertEqual((client.abort, self.commands.abort, orchestrator.runner.watchdog),
                         (dog.critical, dog.critical, dog))


class CommandLine(Base):
    def cli(self, model, *extra):
        commands = Path(self.tmp.name).parent / (Path(self.tmp.name).name + ".commands.json")
        commands.write_text(json.dumps({"test": [sys.executable, "-c", VISIBLE]}))
        journal = Path(str(commands) + ".sqlite3")
        out = StringIO()
        try:
            with mock.patch("potklin.__main__.Ollama", lambda *a, **k: model), redirect_stdout(out), \
                    redirect_stderr(StringIO()):
                code = main(["--workspace", str(self.root), "--journal", str(journal), "mission",
                             "Implement parse_version in version.py as documented.", "--allow-write", "--only",
                             "version.py", "--commands", str(commands), "--allow-exec", "--check", "command:test",
                             "--no-review", *extra])
            return code, json.loads(out.getvalue())
        finally:
            commands.unlink(missing_ok=True)
            journal.unlink(missing_ok=True)

    def test_coverage_blocks_an_isolated_result_from_being_applied(self):
        before = read_all(self.root)
        code, result = self.cli(Confirming(*SPEC, *writing(VERSION)), "--coverage", "--isolate")
        self.assertEqual((code, result["status"], result["stage"]["applied"], result["stage"]["pending"]),
                         (1, "requirements_failed", [], True))
        self.assertEqual(read_all(self.root), before)

    def test_the_watch_is_on_by_default_and_can_be_turned_off(self):
        _, watched = self.cli(Script(*writing(STRICT)))
        self.assertGreaterEqual(watched["memory_watch"]["readings"], 1)
        (self.root / "version.py").write_text(STUB, encoding="utf-8")
        _, unwatched = self.cli(Script(*writing(STRICT)), "--no-watch")
        self.assertIsNone(unwatched["memory_watch"])


if __name__ == "__main__":
    unittest.main()
