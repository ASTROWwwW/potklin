"""A proof must be about exactly what reaches the workspace, and about the workspace it reaches."""
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
from potklin import staging, verdict
from potklin.__main__ import main
from potklin.staging import Stage
from tests import test_agent as base
from tests.test_agent import DONE, Script, call
from tests.test_isolation import FakeDocker
from tests.test_orchestrator import READ, Orchestration, Resume, fix
from tests.test_staging import Base, read_all

FIX = [call("files.read", path="calc.py"), call("files.replace", path="calc.py", old="a - b", new="a + b"), DONE]


class Isolated(Base):
    def cli(self, checks, scripts=None, model=None):
        commands = Path(self.tmp.name) / "commands.json"
        declared = {"test": [sys.executable, "tests/check.py"]}
        declared.update({n: [sys.executable, "-c", body] for n, body in (scripts or {}).items()})
        commands.write_text(json.dumps(declared))
        argv = ["--workspace", str(self.root), "--journal", str(Path(self.tmp.name) / "j.sqlite3"), "mission",
                "fix add", "--allow-write", "--isolate", "--commands", str(commands), "--allow-exec", "--no-review"]
        for check in checks:
            argv += ["--check", check]
        out = StringIO()
        script = model or Script(*FIX)
        with mock.patch("potklin.__main__.Ollama", lambda *a, **k: script), redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(argv)
        return code, json.loads(out.getvalue())

    def assert_not_proven(self, code, result, text):
        self.assertEqual((code, result["verified"], result["stage"]["applied"]), (1, False, []), result["verdict"])
        self.assertIn(text, json.dumps([result["verdict"]["integrity"], result["stage"]]))


class GeneratedEvidence(Isolated):
    BUILD = "import os; os.makedirs('venv', exist_ok=True); open('venv/artifact.txt','w').write('built')"

    def test_a_file_check_cannot_rest_on_a_generated_file(self):
        code, result = self.cli(["command:test", "command:build", "exists:venv/artifact.txt"], {"build": self.BUILD})
        self.assert_not_proven(code, result, "exists:venv/artifact.txt")
        self.assertFalse((self.root / "venv").exists())

    def test_side_effects_of_the_replayed_checks_are_seen_even_where_the_mission_does_not_look(self):
        code, result = self.cli(["command:test", "command:build"], {"build": self.BUILD})
        self.assert_not_proven(code, result, "venv/artifact.txt")

    def test_caches_left_by_a_test_run_are_tolerated(self):
        cache = "import os; os.makedirs('.pytest_cache', exist_ok=True); open('.pytest_cache/v','w').write('x')"
        code, result = self.cli(["command:test", "command:cache"], {"cache": cache})
        self.assertEqual((code, result["status"]), (0, "verified"), result["verdict"])


class BoundProof(Isolated):
    def between(self, action):
        """Run `action` after the checks were replayed and before the result is brought back."""
        real = Stage.apply

        def apply(stage, *args, **kwargs):
            action()
            return real(stage, *args, **kwargs)

        return mock.patch.object(Stage, "apply", apply)

    def test_a_dependency_changed_after_the_proof_blocks_the_apply(self):
        with self.between(lambda: (self.root / "old.txt").write_bytes(b"changed after the proof\n")):
            code, result = self.cli(["command:test"])
        self.assertEqual((result["status"], result["verified"], result["stage"]["applied"]), ("apply_conflict", False, []))
        self.assertIn("old.txt", result["stage"]["conflicts"])
        self.assertIn(b"a - b", (self.root / "calc.py").read_bytes())

    def test_a_new_dependency_directory_file_blocks_the_apply(self):
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "lib.py").write_text("A = 1\n")
        with self.between(lambda: (self.root / "node_modules" / "lib.py").write_text("A = 2222\n")):
            code, result = self.cli(["command:test"])
        self.assertEqual((result["status"], result["stage"]["applied"]), ("apply_conflict", []))

    def test_the_staged_files_must_still_be_the_ones_that_were_proven(self):
        holder = {}
        real = Stage.rehearse

        def rehearse(stage):
            holder["stage"] = stage
            return real(stage)

        with mock.patch.object(Stage, "rehearse", rehearse), \
                self.between(lambda: (holder["stage"].tree / "calc.py").write_bytes(b"swapped\n")):
            code, result = self.cli(["command:test"])
        self.assertEqual((result["verified"], result["stage"]["applied"]), (False, []))
        self.assertIn(b"a - b", (self.root / "calc.py").read_bytes())

    def test_a_change_made_while_applying_withdraws_the_verdict(self):
        real = staging.write_atomic

        def meddle(target, data, *a, **k):
            if target == self.root / "calc.py":
                (self.root / "old.txt").write_bytes(b"changed during apply\n")
            return real(target, data, *a, **k)

        with mock.patch.object(staging, "write_atomic", meddle):
            code, result = self.cli(["command:test"])
        self.assertEqual((code, result["verified"]), (1, False), result["verdict"])
        self.assertEqual(result["stage"]["changed_during_apply"], ["old.txt"])

    def test_two_processes_cannot_apply_to_one_workspace_at_once(self):
        stage = Stage.create(self.root, self.home)
        with staging.workspace_lock(self.home, self.root):
            with self.assertRaisesRegex(RuntimeError, "another"):
                with staging.workspace_lock(self.home, self.root):
                    pass
        with staging.workspace_lock(self.home, self.root):
            stage.discard()


class UnfinishedRuns(unittest.TestCase):
    """Without a review, passing checks still cannot turn a run that did not finish into a success."""
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    run_agent = base.Agent.run_agent
    fix = base.Agent.fix

    def assert_partial(self, result, execution):
        self.assertEqual((result["status"], result["verified"], result["verdict"]["execution"]),
                         ("partially_verified", False, execution), result["verdict"])

    def test_exhausted_budget(self):
        model = Script(call("files.read", path="calc.py"), self.fix())
        self.assert_partial(self.run_agent(model, steps=2, allow_write=True, checks=["command:test"]), "budget_exhausted")

    def test_stalled_model(self):
        repeat = call("files.list", path=".")
        model = Script(call("files.read", path="calc.py"), self.fix(), repeat, repeat, repeat, repeat)
        self.assert_partial(self.run_agent(model, allow_write=True, checks=["command:test"]), "stalled")

    def test_no_input_yields_verified_without_completion(self):
        passing, failing = [{"passed": True}], [{"passed": False}]
        for stopped in ("budget_exhausted", "invalid_action", "repeated_action", "failed", "anything_else"):
            with self.subTest(stopped=stopped):
                result = verdict.decide(stopped, True, failing, passing, [], [], "not_requested", [], False)
                self.assertFalse(result["verified"])
                self.assertNotEqual(result["outcome"], "verified")

    def test_a_requested_holdout_that_never_ran_cannot_be_verified(self):
        result = verdict.decide("checks_passed", True, [{"passed": False}], [{"passed": True}], [], [],
                                "not_requested", [], False, holdout_requested=True)
        self.assertFalse(result["verified"])


class PinnedImage(unittest.TestCase):
    def test_the_container_runs_the_inspected_image_not_the_tag(self):
        sandbox = FakeDocker("python:3.12-slim", program=sys.executable)
        with base.tempfile.TemporaryDirectory() as tmp:
            line, _ = sandbox.command(tmp, ("python", "-V"))
        self.assertEqual(line[-2:], ["sha256:abc", "-V"])
        self.assertNotIn("python:3.12-slim", line)
        self.assertEqual((sandbox.report()["image"], sandbox.report()["image_id"]), ("python:3.12-slim", "sha256:abc"))


class OnlyOurContainers(unittest.TestCase):
    def sandbox(self, label):
        class Recording(FakeDocker):
            calls = []

            def docker(self, *args):
                self.calls.append(args)
                text = "sha256:abc\n" if args[0] == "image" else label + "\n"
                return mock.Mock(returncode=0, stdout=text, stderr="")

        Recording.calls = []
        return Recording("img", program=sys.executable)

    def test_a_foreign_name_is_never_touched(self):
        sandbox = self.sandbox("1")
        for name in ("inoverse-local-n8n-1", "potklin-latest", "potklin-" + "a" * 31, "welcome-to-docker"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                sandbox.remove(name)
        self.assertEqual([c[0] for c in sandbox.calls], ["image"])

    def test_a_matching_name_without_the_label_is_left_alone(self):
        sandbox = self.sandbox("<no value>")
        with self.assertRaises(PermissionError):
            sandbox.remove("potklin-" + "a" * 32)
        self.assertNotIn("rm", [c[0] for c in sandbox.calls])

    def test_the_engine_is_asked_nothing_but_inspect_and_removal_of_our_own(self):
        sandbox = self.sandbox("1")
        with base.tempfile.TemporaryDirectory() as tmp:
            _, name = sandbox.command(tmp, ("python",))
        sandbox.remove(name)
        self.assertEqual([c[:2] for c in sandbox.calls],
                         [("image", "inspect"), ("container", "inspect"), ("rm", "--force")])
        self.assertEqual(sandbox.calls[-1][-1], name)


class InterruptedBaseline(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    source = base.Agent.source
    orchestrator = Orchestration.orchestrator
    contract = Orchestration.contract
    GRANTS = Resume.GRANTS
    resume = Resume.resume

    def cut_first_check(self, effect=None):
        orchestrator = self.orchestrator(Script())
        real = self.commands.run

        def cut(name):
            if effect:
                effect()
            raise KeyboardInterrupt

        self.commands.run = cut
        with self.assertRaises(KeyboardInterrupt):
            orchestrator.start(self.contract(mode="standard"))
        self.commands.run = real
        runs = orchestrator.store.list()
        self.assertEqual(len(runs), 1, "the run must be on record before its first check")
        return runs[0]["run"]

    def test_it_resumes_after_being_acknowledged(self):
        identifier = self.cut_first_check()
        with self.assertRaisesRegex(PermissionError, "a command"):
            self.resume(identifier)
        _, result = self.resume(identifier, READ, fix(), DONE, accept=True)
        self.assertEqual(result["status"], "verified", result["verdict"])

    def test_what_the_cut_check_left_behind_is_not_trusted(self):
        identifier = self.cut_first_check(lambda: (self.root / "half.txt").write_text("half"))
        with self.assertRaisesRegex(PermissionError, "half.txt"):
            self.resume(identifier)
        _, result = self.resume(identifier, READ, fix(), DONE, accept=True)
        self.assertEqual((result["verified"], result["status"]), (False, "partially_verified"), result["verdict"])


if __name__ == "__main__":
    unittest.main()
