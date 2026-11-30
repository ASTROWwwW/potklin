import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
from potklin import staging
from potklin.__main__ import main
from potklin.staging import Stage
from tests.test_agent import DONE, TEST, Script, call


def read_all(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.root, self.home = base / "project", base / "state"
        self.root.mkdir()
        (self.root / "calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
        (self.root / "old.txt").write_bytes(b"old\n")
        (self.root / "gone.txt").write_bytes(b"gone\n")
        (self.root / ".env").write_bytes(b"API_KEY=1\n")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "check.py").write_text(TEST, encoding="utf-8")
        self.original = read_all(self.root)

    def tearDown(self):
        self.tmp.cleanup()


class Staging(Base):
    def edit(self, stage):
        (stage.tree / "calc.py").write_bytes(b"def add(a, b):\n    return a + b\n")
        (stage.tree / "gone.txt").unlink()
        (stage.tree / "old.txt").rename(stage.tree / "renamed.txt")
        (stage.tree / "new").mkdir()
        (stage.tree / "new" / "file.txt").write_bytes(b"new\n")

    def test_nothing_reaches_the_source_before_apply(self):
        stage = Stage.create(self.root, self.home)
        self.edit(stage)
        self.assertEqual(read_all(self.root), self.original)

    def test_secrets_are_not_copied_and_staged_ones_never_come_back(self):
        stage = Stage.create(self.root, self.home)
        self.assertFalse((stage.tree / ".env").exists())
        (stage.tree / ".env").write_bytes(b"API_KEY=stolen\n")
        (stage.tree / ".git" / "HEAD").write_bytes(b"ref: refs/heads/evil\n")
        self.assertEqual(stage.apply()["applied"], [])
        self.assertEqual(read_all(self.root), self.original)

    def test_apply_then_undo_restores_everything(self):
        stage = Stage.create(self.root, self.home)
        self.edit(stage)
        (self.root / "mine.txt").write_bytes(b"my own work\n")
        result = stage.apply()
        self.assertEqual(result["applied"], ["calc.py", "gone.txt", "new/file.txt", "old.txt", "renamed.txt"])
        self.assertEqual((self.root / "renamed.txt").read_bytes(), b"old\n")
        self.assertFalse((self.root / "gone.txt").exists())
        undone = Stage.open(self.home, stage.id).undo()
        self.assertEqual((undone["conflicts"], undone["incomplete"]), ([], []))
        self.assertEqual(read_all(self.root), {**self.original, "mine.txt": b"my own work\n"})
        self.assertFalse((self.root / "new").exists())

    def test_a_concurrent_edit_blocks_the_whole_apply(self):
        stage = Stage.create(self.root, self.home)
        self.edit(stage)
        (self.root / "calc.py").write_bytes(b"# edited meanwhile\n")
        result = stage.apply()
        self.assertEqual((result["applied"], result["conflicts"]), ([], ["calc.py"]))
        self.assertTrue((self.root / "gone.txt").exists())
        self.assertEqual((self.root / "calc.py").read_bytes(), b"# edited meanwhile\n")

    def test_a_failed_write_undoes_the_apply(self):
        stage = Stage.create(self.root, self.home)
        self.edit(stage)
        real, calls = staging.write_atomic, []

        def flaky(target, data, *a, **k):
            if target.is_relative_to(self.root):
                calls.append(target)
                if len(calls) == 2:
                    raise OSError("disk full")
            return real(target, data, *a, **k)

        with mock.patch.object(staging, "write_atomic", flaky), self.assertRaisesRegex(OSError, "undone"):
            stage.apply()
        self.assertEqual(read_all(self.root), self.original)
        self.assertEqual(Stage.open(self.home, stage.id).state["phase"], "open")

    def test_an_interrupted_apply_is_recovered_later(self):
        stage = Stage.create(self.root, self.home)
        self.edit(stage)
        real = staging.write_atomic

        def die(target, data, *a, **k):
            if target.is_relative_to(self.root):
                raise KeyboardInterrupt
            return real(target, data, *a, **k)

        with mock.patch.object(staging, "write_atomic", die), self.assertRaises(KeyboardInterrupt):
            stage.apply()
        later = Stage.open(self.home, stage.id)
        self.assertEqual(later.state["phase"], "applying")
        with self.assertRaisesRegex(ValueError, "recover"):
            later.discard()
        self.assertEqual(later.recover(), {"incomplete": [], "foreign": []})
        self.assertEqual(read_all(self.root), self.original)

    def test_undo_refuses_to_erase_a_later_edit(self):
        stage = Stage.create(self.root, self.home)
        self.edit(stage)
        stage.apply()
        (self.root / "calc.py").write_bytes(b"# later\n")
        self.assertEqual(stage.undo()["conflicts"], ["calc.py"])
        self.assertEqual((self.root / "calc.py").read_bytes(), b"# later\n")
        self.assertEqual(stage.undo(force=True)["incomplete"], [])
        self.assertEqual(read_all(self.root), self.original)

    def test_case_only_rename_applies_and_undoes(self):
        stage = Stage.create(self.root, self.home)
        (stage.tree / "old.txt").rename(stage.tree / "Old.txt")
        stage.apply()
        self.assertIn("Old.txt", [p.name for p in self.root.iterdir()])
        self.assertEqual(stage.undo()["incomplete"], [])
        self.assertIn("old.txt", [p.name for p in self.root.iterdir()])
        self.assertEqual((self.root / "old.txt").read_bytes(), b"old\n")

    def test_stage_ids_cannot_escape(self):
        with self.assertRaises(ValueError):
            Stage.open(self.home, "../project")


class IsolatedMission(Base):
    def cli(self, model, *extra):
        commands = Path(self.tmp.name) / "commands.json"
        commands.write_text(json.dumps({"test": [sys.executable, "tests/check.py"],
                                        "wreck": [sys.executable, "-c", "open('old.txt', 'w').write('wrecked')"]}))
        argv = ["--workspace", str(self.root), "--journal", str(Path(self.tmp.name) / "journal.sqlite3"), "mission",
                "fix add in calc.py", "--allow-write", "--isolate", "--commands", str(commands), "--allow-exec",
                "--check", "command:test", "--no-review", *extra]
        out = StringIO()
        with mock.patch("potklin.__main__.Ollama", lambda *a, **k: model), redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(argv)
        return code, json.loads(out.getvalue())

    def run_cli(self, *argv):
        out = StringIO()
        with redirect_stdout(out):
            code = main(["--workspace", str(self.root), "--journal", str(Path(self.tmp.name) / "journal.sqlite3"), *argv])
        return code, json.loads(out.getvalue())

    def test_a_verified_mission_is_applied_and_can_be_undone(self):
        fix = call("files.replace", path="calc.py", old="a - b", new="a + b")
        code, result = self.cli(Script(call("files.read", path="calc.py"), fix, DONE))
        self.assertEqual((code, result["status"], result["stage"]["applied"]), (0, "verified", ["calc.py"]))
        self.assertEqual(result["isolation"]["isolated"], False)
        self.assertIn(b"a + b", (self.root / "calc.py").read_bytes())
        code, undone = self.run_cli("undo", result["stage"]["id"])
        self.assertEqual(code, 0, undone)
        self.assertEqual(read_all(self.root), self.original)

    def test_a_failed_mission_leaves_the_source_untouched(self):
        code, result = self.cli(Script(call("commands.run", name="wreck"), DONE, DONE))
        self.assertEqual((code, result["verified"], result["stage"]["applied"]), (1, False, []))
        self.assertEqual(read_all(self.root), self.original)
        code, discarded = self.run_cli("discard", result["stage"]["id"])
        self.assertEqual(code, 0, discarded)

    def test_a_source_edited_during_the_mission_blocks_the_result(self):
        root = self.root

        class Meanwhile(Script):
            def chat(self, messages, tools=None, **kw):
                if len(self.replies) == 1:
                    (root / "calc.py").write_bytes(b"# mine\n")
                return super().chat(messages, tools, **kw)

        fix = call("files.replace", path="calc.py", old="a - b", new="a + b")
        code, result = self.cli(Meanwhile(call("files.read", path="calc.py"), fix, DONE))
        self.assertEqual((code, result["status"], result["verified"]), (1, "apply_conflict", False))
        self.assertEqual((self.root / "calc.py").read_bytes(), b"# mine\n")

    def test_commands_may_not_point_back_at_the_source(self):
        commands = Path(self.tmp.name) / "escape.json"
        commands.write_text(json.dumps({"test": [sys.executable, str(self.root / "tests" / "check.py")]}))
        err = StringIO()
        with redirect_stderr(err):
            code = main(["--workspace", str(self.root), "--journal", str(Path(self.tmp.name) / "j.sqlite3"), "mission",
                         "x", "--isolate", "--commands", str(commands), "--allow-exec"])
        self.assertEqual(code, 2)
        self.assertIn("staged copy", err.getvalue())


if __name__ == "__main__":
    unittest.main()
