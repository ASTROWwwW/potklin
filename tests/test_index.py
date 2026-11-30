import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from potklin.index import ProjectIndex
from potklin.mods import Workspace, build_registry
from potklin.orchestrator import Orchestrator, RunStore
from potklin.mission import MissionRunner
from potklin.core import Journal
from tests.test_agent import Script

FILES = {
    "shop/pricing.py": "from . import config\nimport math\n\n\nclass Cart:\n    def total(self, prices):\n        return math.fsum(prices)\n\n\ndef discount(value):\n    return value * config.RATE\n",
    "shop/config.py": "RATE = 0.9\n",
    "shop/broken.py": "def oops(:\n",
    "web/app.ts": "export class Basket {}\nexport const addItem = (id: string) => id\nasync function discount() {}\nconst plain = 3\n",
    "scripts/run.lua": "local function spawn()\nend\nShop.open = function(self) end\n",
    ".env": "TOKEN=1\n",
    "node_modules/lib/index.js": "function hidden() {}\n",
    "notes.md": "discount\n",
}


class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        for name, body in FILES.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(body, encoding="utf-8")
        self.index = ProjectIndex(Workspace(self.root))

    def tearDown(self):
        self.tmp.cleanup()

    def names(self, name):
        return [(d["path"], d["name"], d["line"]) for d in self.index.find_symbol(name)["definitions"]]

    def test_definitions_across_languages(self):
        self.assertEqual(self.names("total"), [("shop/pricing.py", "Cart.total", 6)])
        self.assertEqual(self.names("discount"), [("shop/pricing.py", "discount", 10), ("web/app.ts", "discount", 3)])
        self.assertEqual([n for _, n, _ in self.names("addItem") + self.names("Basket")], ["addItem", "Basket"])
        self.assertEqual([n for _, n, _ in self.names("spawn") + self.names("open")], ["spawn", "Shop.open"])
        self.assertEqual(self.names("plain"), [])

    def test_a_partial_name_is_only_a_fallback_and_says_so(self):
        found = self.index.find_symbol("disco")
        self.assertEqual((found["exact"], found["total"]), (False, 2))

    def test_secrets_dependencies_and_other_files_stay_out(self):
        paths = sorted(self.index.refresh())
        self.assertEqual(paths, ["scripts/run.lua", "shop/broken.py", "shop/config.py", "shop/pricing.py", "web/app.ts"])
        self.assertEqual(self.names("hidden"), [])

    def test_references_are_whole_identifiers(self):
        found = self.index.references("config")
        self.assertEqual([(r["path"], r["line"]) for r in found["references"]], [("shop/pricing.py", 1), ("shop/pricing.py", 11)])
        for bad in ("a.b", "x)|(", "", "a" * 200):
            with self.assertRaises(ValueError):
                self.index.references(bad)

    def test_only_changed_content_is_parsed_again(self):
        self.index.refresh()
        self.assertEqual(self.index.parsed, 5)
        self.index.refresh()
        self.assertEqual(self.index.parsed, 0)
        target = self.root / "shop/config.py"
        os.utime(target, ns=(1, 1))
        self.index.refresh()
        self.assertEqual(self.index.parsed, 0, "same content, new date")
        target.write_text("def rate():\n    return 1\n", encoding="utf-8")
        (self.root / "web/app.ts").unlink()
        self.assertEqual(self.names("rate"), [("shop/config.py", "rate", 1)])
        self.assertEqual(self.names("Basket"), [])

    def test_it_persists_between_missions_without_mixing_projects(self):
        db = sqlite3.connect(self.root.parent / (self.root.name + ".index"))
        try:
            ProjectIndex(Workspace(self.root), db).refresh()
            again = ProjectIndex(Workspace(self.root), db)
            again.refresh()
            self.assertEqual(again.parsed, 0)
            with tempfile.TemporaryDirectory() as other:
                (Path(other) / "x.py").write_text("def only_here():\n    pass\n")
                self.assertEqual(ProjectIndex(Workspace(other), db).find_symbol("discount")["total"], 0)
        finally:
            db.close()
            (self.root.parent / (self.root.name + ".index")).unlink()

    def test_the_overview_is_bounded(self):
        full = self.index.overview()
        self.assertIn("shop/pricing.py: Cart, discount", full["text"])
        small = self.index.overview(limit=40)
        self.assertTrue(small["truncated"])
        self.assertLessEqual(len(small["text"]), 40)
        self.assertEqual(self.index.overview("web")["files"], 1)
        with self.assertRaises(PermissionError):
            self.index.overview("../")

    def test_the_model_reaches_it_through_read_only_tools(self):
        registry = build_registry(self.root)
        tools = registry.select({"coding"})
        for name in ("coding.find_symbol", "coding.references", "coding.overview"):
            self.assertFalse(tools[name].side_effect, name)
        value = tools["coding.find_symbol"].execute(name="discount")
        self.assertTrue(tools["coding.find_symbol"].verify(value, name="discount"))

    def test_the_planner_is_given_the_map_not_just_file_names(self):
        journal = Journal(":memory:")
        try:
            runner = MissionRunner(build_registry(self.root), journal, Script(), Workspace(self.root))
            listing = Orchestrator(runner, RunStore(journal.db)).listing()
        finally:
            journal.close()
        self.assertIn("shop/pricing.py: Cart, discount", listing)
        self.assertIn("notes.md", listing)
        self.assertNotIn(".env", listing)


if __name__ == "__main__":
    unittest.main()
