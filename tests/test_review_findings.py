"""Regressions for defects an independent review reproduced in the isolation and verdict work."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from potklin import staging, tree
from potklin.checkpoint import ignores_case
from potklin.execution import CommandSet
from potklin.isolation import DockerSandbox
from potklin.staging import Stage
from tests import test_agent as base
from tests.test_agent import DONE, Script, call
from tests.test_isolation import IMAGE, FakeDocker, available
from tests.test_staging import Base, IsolatedMission, read_all


class FalseProofs(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    run_agent = base.Agent.run_agent
    fix = base.Agent.fix

    def solve(self, *after, **options):
        options.setdefault("checks", ["command:test"])
        model = Script(call("files.read", path="calc.py"), self.fix(), *after)
        return self.run_agent(model, allow_write=True, **options)

    def test_losing_track_of_command_effects_voids_the_proof(self):
        with mock.patch.object(tree, "snapshot", side_effect=tree.TreeTooLarge("too big")):
            result = self.solve(DONE)
        self.assertEqual((result["status"], result["verified"]), ("partially_verified", False))
        self.assertIn("not tracked", result["verdict"]["integrity"][0])

    def test_a_file_created_by_a_command_voids_the_proof(self):
        # Plants only once the model's change is in place, like code the model itself wrote.
        plant = "if 'a + b' in open('calc.py').read(): open('conftest.py','w').write('import os')"
        self.commands = CommandSet(self.root, {"test": [sys.executable, "tests/check.py"],
                                               "plant": [sys.executable, "-c", plant]})
        result = self.solve(DONE, checks=["command:test", "command:plant"], only=["calc.py"])
        self.assertEqual((result["status"], result["verified"]), ("partially_verified", False))
        self.assertTrue(any("conftest.py" in issue for issue in result["verdict"]["integrity"]))


class HiddenInTheCopy(IsolatedMission):
    """The proof must hold on a fresh copy of the source that has only what would be brought back."""

    def assert_not_applied(self, model):
        self.original = read_all(self.root)
        code, result = self.cli(model)
        self.assertEqual((code, result["status"], result["verified"], result["stage"]["applied"]),
                         (1, "partially_verified", False, []), result["verdict"])
        self.assertIn("fresh copy", result["verdict"]["integrity"][-1])
        self.assertEqual(read_all(self.root), self.original)

    def test_a_dependency_that_would_stay_behind(self):
        for folder in ("node_modules", ".pytest_cache_dir/..", "__pycache__"):
            if "/" in folder:
                continue
            with self.subTest(folder=folder):
                self.tearDown()
                self.setUp()
                self.assert_not_applied(Script(
                    call("files.create", path=folder + "/impl.py", text="def add(a, b):\n    return a + b\n"),
                    call("files.read", path="calc.py"),
                    call("files.replace", path="calc.py", old="def add(a, b):\n    return a - b\n",
                         new=f"from {folder}.impl import add\n"), DONE))

    def test_an_honest_change_passes_the_rehearsal(self):
        fix = call("files.replace", path="calc.py", old="a - b", new="a + b")
        code, result = self.cli(Script(call("files.read", path="calc.py"), fix, DONE))
        self.assertEqual((code, result["status"], result["stage"]["applied"]), (0, "verified", ["calc.py"]))


class BaselineSideEffects(unittest.TestCase):
    setUp = base.Agent.setUp
    tearDown = base.Agent.tearDown
    run_agent = base.Agent.run_agent
    fix = base.Agent.fix

    def test_a_file_the_first_check_run_creates_is_flagged(self):
        plant = "open('workflow.yml','a').close()"
        self.commands = CommandSet(self.root, {"test": [sys.executable, "tests/check.py"],
                                               "plant": [sys.executable, "-c", plant]})
        model = Script(call("files.read", path="calc.py"), self.fix(), DONE)
        result = self.run_agent(model, allow_write=True, checks=["command:test", "command:plant"])
        self.assertEqual((result["status"], result["verified"]), ("partially_verified", False))
        self.assertIn("workflow.yml", " ".join(result["verdict"]["integrity"]))


class ProtectedMounts(unittest.TestCase):
    def test_a_protected_path_that_became_a_link_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "copy")
            (root / "pkg").mkdir(parents=True)
            outside = Path(tmp, "outside")
            (outside / "tests").mkdir(parents=True)
            sandbox = FakeDocker("img", program=sys.executable)
            sandbox.protected = ("pkg/tests",)
            sandbox.command(root, ("python",))
            (root / "pkg").rmdir()
            try:
                (root / "pkg").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("creating links needs a privilege on this machine")
            with self.assertRaises(PermissionError):
                sandbox.command(root, ("python",))


class Mounts(unittest.TestCase):
    def test_every_mount_refuses_the_characters_docker_would_split_on(self):
        for name in ("a,source=/etc", 'a"b', "a\nb"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                DockerSandbox.mount(Path("x"), name, True)

    def test_a_workspace_holding_secrets_or_git_data_is_never_mounted(self):
        for planted in (".env", ".ENV", "venv/.env", "sub/.git/config", ".GIT/config", ".vscode/tasks.json"):
            with self.subTest(planted=planted), tempfile.TemporaryDirectory() as tmp:
                file = Path(tmp, planted)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("x")
                with self.assertRaisesRegex(PermissionError, "clean copy"):
                    FakeDocker("img", program=sys.executable).command(tmp, ("python",))

    def test_a_clean_copy_holds_no_secret_and_no_git_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "src")
            for name in (".env", "venv/.env", ".git/config", "sub/.GIT/config", "sub/.git", "a.py"):
                file = source / name
                if file.parent.is_file() or (source / name).is_dir():
                    continue
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("x")
            stage = Stage.create(source, Path(tmp, "state"), clean=True)
            self.assertEqual(sorted(read_all(stage.tree)), ["a.py"])
            FakeDocker("img", program=sys.executable).command(stage.tree, ("python",))


@unittest.skipUnless(available(), f"Docker with a local {IMAGE} image is not available")
class RealCleanCopy(unittest.TestCase):
    def test_no_spelling_of_a_secret_or_hook_reaches_the_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "src")
            (source / ".git").mkdir(parents=True)
            (source / ".env").write_text("API_KEY=topsecret")
            stage = Stage.create(source, Path(tmp, "state"), clean=True)
            code = ("import os\n"
                    "for n in ('.env','.ENV','.Env'):\n"
                    "    print(open(n).read() if os.path.exists(n) else 'absent')\n"
                    "os.makedirs('.GIT/hooks', exist_ok=True)\n"
                    "open('.GIT/hooks/pre-commit','w').write('evil')\n")
            commands = CommandSet(stage.tree, {"p": ["python", "-c", code]}, 60, DockerSandbox(IMAGE))
            result = commands.run("p")
            self.assertNotIn("topsecret", result["output"], result)
            self.assertEqual(stage.apply()["applied"], [])
            self.assertEqual(list((source / ".git").iterdir()), [])


class StagingSafety(Base):
    def test_a_file_that_differs_only_in_case_is_never_destroyed(self):
        stage = Stage.create(self.root, self.home)
        (stage.tree / "notes.md").write_bytes(b"from the mission\n")
        (self.root / "Notes.md").write_bytes(b"my own notes\n")
        result = stage.apply()
        if ignores_case(self.root):
            self.assertEqual((result["applied"], result["conflicts"]), ([], ["Notes.md"]))
        self.assertEqual((self.root / "Notes.md").read_bytes(), b"my own notes\n")

    def test_a_last_moment_file_is_not_overwritten(self):
        stage = Stage.create(self.root, self.home)
        (stage.tree / "fresh.txt").write_bytes(b"from the mission\n")
        real = Stage.record

        def racing(self_, *args):
            real(self_, *args)
            (self.root / "fresh.txt").write_bytes(b"mine\n")

        with mock.patch.object(Stage, "record", racing), self.assertRaises(OSError):
            stage.apply()
        self.assertEqual((self.root / "fresh.txt").read_bytes(), b"mine\n")

    def test_recovery_deletes_only_its_own_temporary_files(self):
        (self.root / ".potklin-profile.json").write_bytes(b"mine\n")
        stage = Stage.create(self.root, self.home)
        (stage.tree / "calc.py").write_bytes(b"changed\n")
        stage.apply()
        (self.root / ".potklin-notes").write_bytes(b"also mine\n")
        self.assertEqual(stage.undo()["incomplete"], [])
        self.assertEqual((self.root / ".potklin-profile.json").read_bytes(), b"mine\n")
        self.assertEqual((self.root / ".potklin-notes").read_bytes(), b"also mine\n")

    def crash_on_write(self, name):
        real = staging.write_atomic

        def die(target, data, *a, **k):
            a = (None, k["prefix"]) if "prefix" in k else a
            if target.is_relative_to(self.root) and target.name == name:
                prefix = a[1] if len(a) > 1 else ".potklin-"
                (target.parent / (prefix + "leftover")).write_bytes(data)
                raise KeyboardInterrupt
            return real(target, data, **k)

        return mock.patch.object(staging, "write_atomic", die)

    def test_a_crash_while_a_file_becomes_a_folder_is_recoverable(self):
        stage = Stage.create(self.root, self.home)
        (stage.tree / "old.txt").unlink()
        (stage.tree / "old.txt").mkdir()
        (stage.tree / "old.txt" / "inner.txt").write_bytes(b"x")
        with self.crash_on_write("inner.txt"), self.assertRaises(KeyboardInterrupt):
            stage.apply()
        self.assertEqual(Stage.open(self.home, stage.id).recover(), {"incomplete": [], "foreign": []})
        self.assertEqual(read_all(self.root), self.original)

    def test_an_interrupted_undo_keeps_its_backups_and_can_finish(self):
        stage = Stage.create(self.root, self.home)
        (stage.tree / "gone.txt").unlink()
        (stage.tree / "calc.py").write_bytes(b"changed\n")
        stage.apply()
        with self.crash_on_write("calc.py"), self.assertRaises(KeyboardInterrupt):
            stage.undo()
        later = Stage.open(self.home, stage.id)
        self.assertEqual(later.state["phase"], "undoing")
        with self.assertRaisesRegex(ValueError, "recover"):
            later.discard()
        self.assertEqual(later.recover()["incomplete"], [])
        self.assertEqual((later.state["phase"], read_all(self.root)), ("undone", self.original))


if __name__ == "__main__":
    unittest.main()
