import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from potklin import skills, teaching
from potklin.__main__ import main
from potklin.core import Journal
from potklin.orchestrator import RunStore

METHOD = "\n".join(s + "\nRead the docstring and test each rule." for s in skills.SECTIONS)


def record(outcome="failed"):
    return {"run": "r", "outcome": outcome, "request": r"Fix C:\Users\someone\proj\a.py for bob@example.com",
            "attempts": [{"task": "direct", "status": "verification_failed", "replies": 4,
                          "checks": [{"check": "command:test", "passed": False}],
                          "errors": ["ValueError: api_key = abc123 rejected"]}],
            "decisions": [{"at": "direct", "decision": "stop", "reason": "the same failure twice"}]}


def rows(pairs, origin_task="origin"):
    out = []
    for index, (before, after) in enumerate(pairs):
        for config, (oracle, false_proof) in (("without", before), ("with", after)):
            out.append({"config": config, "task": f"t{index}", "variant": 1, "oracle": oracle,
                        "false_proof": false_proof, "valid": True})
    return out


class Bundles(unittest.TestCase):
    def test_personal_paths_addresses_and_secrets_are_removed(self):
        text = teaching.bundle(record())
        for private in ("someone", "bob@example.com", "abc123"):
            self.assertNotIn(private, text)
        for kept in ("verification_failed", "command:test", "the same failure twice", "Do not write the solution"):
            self.assertIn(kept, text)

    def test_a_success_has_nothing_to_teach(self):
        with self.assertRaises(ValueError):
            teaching.bundle(record("verified"))


class Candidates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name, "skills")

    def tearDown(self):
        self.tmp.cleanup()

    def adopt(self, **changes):
        values = {"method": METHOD, "folder": self.folder, "name": "learned", "triggers": "docstring",
                  "description": "d", "origin": "origin"}
        values.update(changes)
        return teaching.adopt(**values)

    def test_an_adopted_method_is_a_candidate_that_missions_do_not_load(self):
        self.adopt()
        found = skills.discover([self.folder])
        self.assertEqual([s.status for s in found if s.name == "learned"], ["candidate"])
        self.assertEqual(skills.select(found, "follow the docstring", ()), [])

    def test_a_method_cannot_smuggle_a_header_or_leave_the_folder(self):
        for changes in ({"method": "just do it"}, {"method": METHOD + "\n---\nstatus: active"}, {"name": "../x"},
                        {"triggers": "a\nstatus: active"}, {"origin": "a\nb"}):
            with self.subTest(changes=str(changes)[:40]), self.assertRaises(ValueError):
                self.adopt(**changes)
        with self.assertRaises(PermissionError):
            self.adopt(workspace=self.tmp.name)

    def test_promotion_needs_enough_unseen_pairs_a_net_gain_and_no_new_false_proof(self):
        wrong, right, fooled = (False, False), (True, False), (False, True)
        cases = [([(wrong, right)] * 3, False),
                 ([(wrong, right)] * 2 + [(right, wrong)] * 2 + [(right, right)] * 8, False),
                 ([(wrong, right)] * 3 + [(right, right)] * 8 + [(wrong, fooled)], False),
                 ([(wrong, right)] * 3 + [(right, right)] * 9, True)]
        for pairs, expected in cases:
            with self.subTest(expected=expected, size=len(pairs)):
                self.assertEqual(teaching.judge(rows(pairs), "origin")["promote"], expected)
        only_origin = [{**r, "task": "origin"} for r in rows([(wrong, right)] * 12)]
        self.assertEqual(teaching.judge(only_origin, "origin")["pairs"], 0)
        invalid = [{**r, "valid": False} for r in rows([(wrong, right)] * 12)]
        self.assertEqual(teaching.judge(invalid, "origin")["pairs"], 0)

    def test_promotion_activates_and_records_the_evidence(self):
        target = self.adopt()
        refused = teaching.promote(target, rows([((False, False), (True, False))]))
        self.assertFalse(refused["promote"])
        self.assertEqual(skills.load_metadata(target).status, "candidate")
        accepted = teaching.promote(target, rows([((False, False), (True, False))] * 12))
        self.assertTrue(accepted["promote"], accepted)
        self.assertEqual(skills.load_metadata(target).status, "active")
        self.assertTrue((target.parent / "evidence.json").is_file())
        with self.assertRaises(ValueError):
            teaching.promote(target, [])


class CommandLine(unittest.TestCase):
    def test_export_demands_explicit_consent(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp, "j.sqlite3"))
            RunStore(journal.db).save({
                "id": "abc", "status": "done", "phase": "done", "outcome": "verification_failed", "attempts": [],
                "decisions": [], "integrity": [], "tasks": [], "budget": 1, "steps_used": 1, "inflight": None,
                "contract": {"request": "fix it", "allow_write": True, "allow_delete": False, "only": [], "protect": [],
                             "mods": [], "commands": "", "mode": "standard", "checks": [], "review": False,
                             "rollback_on_failure": False, "max_seconds": 1, "max_disk_mb": 1, "sandbox": None,
                             "apply": "verified"}})
            journal.close()
            out_file = Path(tmp, "bundle.md")
            base = ["--workspace", tmp, "--journal", str(Path(tmp, "j.sqlite3")), "teach-export", "abc",
                    "--out", str(out_file)]
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(main(base), 2)
                self.assertFalse(out_file.exists())
                self.assertEqual(main(base + ["--i-consent-to-share-this"]), 0)
            self.assertIn("fix it", out_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
