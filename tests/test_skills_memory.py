import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
from potklin import memory, skills
from potklin.__main__ import main
from potklin.mods import build_registry
from tests.test_agent import DONE, Script, call

TOOLS = ("files.read", "files.read_lines", "files.search", "coding.overview", "coding.find_symbol", "coding.references")


def pack(folder, name, extra="", body=None, triggers="deploy"):
    target = Path(folder, name)
    target.mkdir(parents=True)
    sections = body or "\n".join(s + "\ntext" for s in skills.SECTIONS)
    (target / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\nversion: 1\ntriggers: {triggers}\n{extra}---\n"
                                     + sections, encoding="utf-8")


class Skills(unittest.TestCase):
    def test_every_built_in_skill_is_well_formed_and_asks_only_for_existing_read_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = build_registry(tmp).select({"filesystem", "coding"})
        found = skills.discover()
        self.assertGreaterEqual(len(found), 4)
        for skill in found:
            with self.subTest(skill=skill.name):
                self.assertTrue(skill.body())
                for tool in skill.tools:
                    self.assertIn(tool, registry)
                    self.assertFalse(registry[tool].side_effect)

    def test_selection_is_by_whole_words_ranked_and_bounded(self):
        found = skills.discover()
        names = [s.name for s in skills.select(found, "Fix the failing test: rename the broken key everywhere", TOOLS)]
        self.assertEqual(names, ["debugging", "rename"])
        self.assertEqual(skills.select(found, "prefixed debugger information", TOOLS), [])

    def test_a_skill_never_brings_a_tool_the_mission_lacks(self):
        chosen = skills.select(skills.discover(), "explore this codebase", ("files.read",))
        self.assertEqual(chosen, [])

    def test_only_the_header_is_read_until_a_skill_is_chosen(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack(tmp, "broken-body", body="no sections")
            found = {s.name: s for s in skills.discover([tmp])}
            self.assertIn("broken-body", found)
            with self.assertRaises(skills.SkillError):
                found["broken-body"].body()

    def test_a_user_folder_overrides_and_can_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack(tmp, "debugging", "status: disabled\n", triggers="fix")
            pack(tmp, "learned", "status: candidate\n", triggers="fix")
            self.assertEqual(skills.select(skills.discover([tmp]), "fix it", TOOLS), [])

    def test_headers_are_strict_and_the_workspace_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack(tmp, "greedy", "allow_exec: true\n")
            with self.assertRaisesRegex(skills.SkillError, "invalid header"):
                skills.discover([tmp])
            inside = Path(tmp, "project", "skills")
            pack(inside, "planted")
            with self.assertRaisesRegex(PermissionError, "never read from the workspace"):
                skills.discover([inside], Path(tmp, "project"))


class Remembering(unittest.TestCase):
    def test_scope_kind_correction_and_expiry(self):
        store = memory.Memory(":memory:")
        old = store.add("user", "the tests run with pytest", "project", "A")
        store.add("user", "the tests run with unittest", "project", "B")
        store.add("user", "answer in french about tests", "preference")
        found = [n["body"] for n in store.search("how do tests run", scope="A")]
        self.assertEqual(sorted(found), ["answer in french about tests", "the tests run with pytest"])
        store.add("user", "the tests now run with nose", "project", "A", replaces=old)
        self.assertNotIn("the tests run with pytest", [n["body"] for n in store.live("A")])
        with self.assertRaises(ValueError):
            store.add("user", "x y z", "project", "B", replaces=old)
        store.add("user", "temporary tests branch", "temporary", "A")
        with mock.patch("potklin.memory.time.time", return_value=10**11):
            self.assertNotIn("temporary tests branch", [n["body"] for n in store.live("A")])
        store.close()

    def test_secrets_and_unknown_kinds_are_refused(self):
        store = memory.Memory(":memory:")
        for body in ("password = hunter2", "token: abc123", "ghp_" + "a" * 36, "-----BEGIN RSA PRIVATE KEY-----"):
            with self.subTest(body=body[:12]), self.assertRaisesRegex(ValueError, "secret"):
                store.add("user", body)
        with self.assertRaises(ValueError):
            store.add("user", "x", "fact")
        store.close()

    def test_an_older_database_is_upgraded_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp, "m.sqlite3")
            db = sqlite3.connect(file)
            db.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, source TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL)")
            db.execute("INSERT INTO notes VALUES ('k','user','old knowledge',1)")
            db.commit()
            db.close()
            store = memory.Memory(file)
            self.assertEqual(store.search("knowledge")[0]["kind"], "note")
            store.close()


class InMissions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name, "project")
        self.root.mkdir()
        (self.root / "calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *argv, model=None):
        out = StringIO()
        base = ["--workspace", str(self.root), "--journal", str(Path(self.tmp.name, "j.sqlite3"))]
        with mock.patch("potklin.__main__.Ollama", lambda *a, **k: model), redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(base + list(argv))
        return code, json.loads(out.getvalue())

    def fixing(self):
        return Script(call("files.read", path="calc.py"), call("files.replace", path="calc.py", old="a - b", new="a + b"), DONE)

    def test_neither_is_added_unless_asked(self):
        self.cli("remember", "calc uses integers", "--kind", "project")
        model = self.fixing()
        _, result = self.cli("mission", "fix the failing add", "--allow-write", "--no-review", model=model)
        self.assertEqual(result["guidance"], {"skills": [], "memory": []})
        self.assertNotIn("Skill:", json.dumps(model.prompts))
        self.assertNotIn("integers", json.dumps(model.prompts))

    def test_guidance_reaches_the_model_and_only_a_verified_run_is_remembered(self):
        self.cli("remember", "calc adds integers", "--kind", "project")
        model = self.fixing()
        code, result = self.cli("mission", "fix the failing add in calc", "--allow-write", "--no-review", "--skills",
                                "--memory", "--check", "contains:calc.py::a + b", model=model)
        self.assertEqual((code, result["verified"]), (0, True), result)
        self.assertEqual([s["name"] for s in result["guidance"]["skills"]], ["debugging"])
        task = model.prompts[0][1]["content"]
        self.assertIn("### Skill: debugging", task)
        self.assertIn("calc adds integers", task)
        _, notes = self.cli("memories")
        kinds = sorted(n["kind"] for n in notes)
        self.assertEqual(kinds, ["experience", "project"])
        record = next(n for n in notes if n["kind"] == "experience")
        self.assertIn("Files changed: calc.py", record["body"])
        self.assertTrue(record["source"].startswith("runtime:run "))
        self.cli("mission", "what is here?", "--memory", model=Script("I am sure the config lives in x.yml"))
        self.assertEqual(len(self.cli("memories")[1]), 2, "a model claim must never become memory")

    def test_a_skill_grants_nothing(self):
        model = Script(call("files.write", path="calc.py", text="x"), DONE)
        _, result = self.cli("mission", "fix the bug", "--skills", model=model)
        self.assertIn("tool not available", json.dumps(result["observations"]))
        self.assertIn(b"a - b", (self.root / "calc.py").read_bytes())


if __name__ == "__main__":
    unittest.main()
