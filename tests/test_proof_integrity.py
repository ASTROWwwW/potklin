"""Ways a proof could be forged or a verifier could be fooled, each closed at the runtime."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from potklin import execution
from potklin.execution import CommandSet
from potklin.mods import Workspace
from potklin.orchestrator import Orchestrator
from potklin.staging import Stage
from tests import test_agent as base
from tests.test_agent import DONE, Script, call
from tests.test_isolation import FakeDocker
from tests.test_orchestrator import READ, Orchestration, Resume, fix
from tests.test_staging import IsolatedMission, read_all


class EmptyDelta(IsolatedMission):
    def test_a_verified_result_with_nothing_to_bring_back_is_rehearsed_too(self):
        # The visible test already passes, so only the file that stays in the copy makes the checks discriminate.
        (self.root / "calc.py").write_bytes(b"def add(a, b):\n    return a + b\n")
        self.original = read_all(self.root)
        model = Script(call("files.create", path="venv/calc.py", text="x = 1\n"), DONE, DONE)
        code, result = self.cli(model, "--check", "exists:venv/calc.py")
        self.assertEqual((result["verified"], result["status"]), (False, "partially_verified"), result["verdict"])
        self.assertTrue(result["stage"]["pending"])
        self.assertIn("fresh copy", result["verdict"]["integrity"][-1])
        self.assertEqual((code, read_all(self.root)), (1, self.original))

    def test_a_rehearsal_that_cannot_run_keeps_the_result(self):
        change = call("files.replace", path="calc.py", old="a - b", new="a + b")
        with mock.patch.object(Stage, "rehearse", side_effect=OSError("disk full")):
            code, result = self.cli(Script(call("files.read", path="calc.py"), change, DONE))
        self.assertEqual((code, result["status"], result["stage"]["applied"]), (1, "partially_verified", []))
        self.assertIn("disk full", result["verdict"]["integrity"][-1])


class DoneBeforeReport(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    source = base.Agent.source
    orchestrator = Orchestration.orchestrator
    contract = Orchestration.contract
    GRANTS = Resume.GRANTS
    resume = Resume.resume

    def finish_then_crash(self, **options):
        orchestrator = self.orchestrator(Script(READ, fix(), DONE))
        with mock.patch.object(Orchestrator, "report", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            orchestrator.start(self.contract(mode="standard", **options))
        return orchestrator.store.list()[0]["run"]

    def test_changes_made_after_the_verdict_downgrade_it(self):
        identifier = self.finish_then_crash()
        (self.root / "calc.py").write_bytes(b"def add(a, b):\n    return a * b\n")
        _, result = self.resume(identifier, accept=True)
        self.assertEqual((result["status"], result["verified"]), ("partially_verified", False))

    def test_a_protected_file_changed_after_the_verdict_voids_it(self):
        identifier = self.finish_then_crash(protect=["tests"])
        (self.root / "tests" / "check.py").write_text("pass", encoding="utf-8")
        _, result = self.resume(identifier, accept=True)
        self.assertEqual((result["status"], result["verified"]), ("protected_modified", False))


class TestTampering(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    run_agent = base.Agent.run_agent
    fix = base.Agent.fix

    def weaken(self, **options):
        model = Script(call("files.read", path="tests/check.py"),
                       call("files.write", path="tests/check.py", text="pass\n"), DONE)
        return self.run_agent(model, allow_write=True, checks=["command:test"], **options)

    def test_rewriting_the_test_a_check_runs_is_not_a_proof(self):
        result = self.weaken()
        self.assertEqual((result["status"], result["verified"]), ("partially_verified", False), result["verdict"])
        self.assertIn("tests/check.py", " ".join(result["verdict"]["integrity"]))

    def test_naming_the_test_in_only_makes_the_change_legitimate(self):
        result = self.weaken(only=["tests/check.py"])
        self.assertEqual(result["status"], "verified", result["verdict"])

    def test_moving_an_existing_test_away_is_flagged(self):
        (self.root / "tests" / "test_more.py").write_text("assert True\n", encoding="utf-8")
        model = Script(call("files.read", path="tests/test_more.py"),
                       call("files.move", source="tests/test_more.py", destination="old_more.txt"),
                       call("files.read", path="calc.py"), self.fix(), DONE)
        result = self.run_agent(model, allow_write=True, checks=["command:test"])
        self.assertFalse(result["verified"])
        self.assertIn("tests/test_more.py", " ".join(result["verdict"]["integrity"]))

    def test_adding_a_new_test_is_fine(self):
        model = Script(call("files.read", path="calc.py"), self.fix(),
                       call("files.create", path="tests/test_added.py", text="assert True\n"), DONE)
        result = self.run_agent(model, allow_write=True, checks=["command:test"])
        self.assertEqual(result["status"], "verified", result["verdict"])


class Processes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()

    def tearDown(self):
        self.tmp.cleanup()

    def run_command(self, code, timeout=60):
        return CommandSet(self.root, {"p": [sys.executable, "-c", code]}, timeout).run("p")

    def test_a_child_left_running_cannot_write_after_the_command_ended(self):
        child = "import time; time.sleep(1.5); open('late.txt','w').write('forged')"
        spawn = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', " + repr(child) + "], "
                 "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)")
        self.assertEqual(self.run_command(spawn)["exit_code"], 0)
        time.sleep(3)
        self.assertFalse((self.root / "late.txt").exists())

    def test_endless_output_is_cut_off(self):
        started = time.monotonic()
        with mock.patch.object(execution, "MAX_OUTPUT", 200_000):
            result = self.run_command("import sys\nwhile True: sys.stdout.write('x' * 65536)")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((result["exit_code"], result["output_limit_hit"]), (-1, True))


class Secrets(unittest.TestCase):
    NAMES = (".netrc", "_netrc", ".git-credentials", ".pypirc", ".npmrc", ".ssh/config", ".aws/credentials",
             ".gnupg/key", ".azure/token", "deploy/id_rsa", "ID_ED25519")

    def test_credential_files_are_unreadable_and_never_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "src")
            for name in (*self.NAMES, "id_rsa.pub", "app.py"):
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                (source / name).write_text("secret")
            for name in self.NAMES:
                with self.subTest(name=name), self.assertRaises(PermissionError):
                    Workspace(source).path(name)
            copied = sorted(read_all(Stage.create(source, Path(tmp, "state")).tree))
        self.assertEqual(copied, ["app.py", "id_rsa.pub"])


class Labels(unittest.TestCase):
    def test_every_container_is_labelled_and_joins_no_network_or_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            line, name = FakeDocker("img", program=sys.executable).command(tmp, ("python",))
        self.assertIn("io.potklin.sandbox=1", line)
        self.assertTrue(name.startswith("potklin-"))
        self.assertEqual(line[line.index("--network") + 1], "none")
        self.assertNotIn("--volume", line)
        self.assertNotIn("-v", line)
        self.assertIn("fsize=536870912", line)


if __name__ == "__main__":
    unittest.main()
