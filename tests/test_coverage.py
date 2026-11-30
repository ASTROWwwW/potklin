"""The mechanism on functions unrelated to any real-model run: a scripted model writes the cases."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from potklin import coverage
from potklin.mods import Workspace
from tests.test_agent import Script

VERSION = '''def parse_version(text):
    """Return (major, minor) from text like "3.14". Both parts are decimal digits.
    Raise ValueError for anything else."""
    major, minor = text.split(".")
    return int(major), int(minor)
'''
STRICT = '''def parse_version(text):
    """Return (major, minor) from text like "3.14". Both parts are decimal digits.
    Raise ValueError for anything else."""
    parts = text.split(".")
    if len(parts) != 2 or not all(p.isascii() and p.isdigit() for p in parts):
        raise ValueError(text)
    return int(parts[0]), int(parts[1])
'''


def case(requirement, call, args, **expect):
    return {"requirement": requirement, "call": call, "args": args, "expect": expect}


class Confirming(Script):
    """A specifier that, asked to work the outcomes out again, finds what it first said unless `doubts` say otherwise."""

    def __init__(self, *replies, doubts=()):
        super().__init__(*replies)
        self.said = {json.dumps(c["args"]): c["expect"] for r in replies if isinstance(r, dict) and "cases" in r
                     for c in r["cases"]}
        self.doubts = {json.dumps(d) for d in doubts}

    def chat(self, messages, tools=None, **kw):
        if messages[0]["content"] != coverage.CONFIRM:
            return super().chat(messages, tools=tools, **kw)
        self.prompts.append(messages)
        outcomes = []
        for line in messages[1]["content"].split("Calls:\n")[1].splitlines():
            identifier, rest = line.split(": ", 1)
            args = json.dumps(json.loads(rest[rest.index("(*") + 2:-1]))
            outcomes.append({"id": identifier, "expect": None if args in self.doubts else self.said.get(args)})
        return {"message": {"content": json.dumps({"outcomes": outcomes})}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.write(VERSION)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text, name="version.py"):
        (self.root / name).write_text(text, encoding="utf-8")

    def run_python(self, argv):
        return subprocess.run([sys.executable, "-B", *argv], cwd=self.root, capture_output=True, text=True,
                              timeout=60).stdout

    def found(self):
        return coverage.targets(Workspace(self.root), ["version.py"])

    def wanted(self, request="Make parse_version behave as documented."):
        return coverage.requirements(self.found(), request)


class Extraction(Base):
    def test_every_documented_sentence_becomes_a_requirement(self):
        texts = [r["text"] for r in self.wanted("Make parse_version behave as documented. Do not modify the tests.")]
        self.assertEqual(texts, ['Return (major, minor) from text like "3.14".', "Both parts are decimal digits.",
                                 "Raise ValueError for anything else.", "Make parse_version behave as documented."])

    def test_only_documented_public_top_level_functions_are_targets(self):
        self.write('def _hidden():\n    """Private helper does things."""\n\ndef bare():\n    pass\n\n'
                   'class A:\n    def method(self):\n        """A method with documentation."""\n', "other.py")
        self.assertEqual(coverage.targets(Workspace(self.root), ["other.py", "missing.py"]), [])

    def test_the_specifier_never_sees_the_implementation(self):
        text = coverage.specification(self.found(), self.wanted())
        self.assertIn("Raise ValueError for anything else.", text)
        self.assertNotIn("split", text)


class Screening(Base):
    def parsed(self, *items):
        return coverage.parse_cases({"cases": list(items)}, self.found(), self.wanted(), "examples")

    def test_ill_formed_cases_are_rejected_one_by_one(self):
        good = case("R1", "parse_version", ["1.2"], returns=[1, 2])
        bad = [case("R99", "parse_version", ["1.2"], returns=1), case("R1", "os.system", ["x"], returns=0),
               case("R1", "parse_version", "1.2", returns=1), case("R1", "parse_version", ["1"], raises="Boom"),
               case("R1", "parse_version", ["1"], returns=1, raises="ValueError"),
               case("R1", "parse_version", ["x" * 1000], returns=1), {"requirement": "R1"}, "text"]
        kept, rejected = self.parsed(good, *bad)
        self.assertEqual((len(kept), rejected), (1, len(bad)))
        self.assertEqual(coverage.parse_cases([], self.found(), self.wanted(), "x"), ([], 1))

    def test_contradictions_are_dropped_and_reported(self):
        cases, _ = self.parsed(case("R1", "parse_version", ["1.2"], returns=[1, 2]),
                               case("R3", "parse_version", ["1.2"], raises="ValueError"),
                               case("R1", "parse_version", ["3.4"], returns=[3, 4]),
                               case("R3", "parse_version", ["x"], raises="ValueError"))
        kept, contested, weak = coverage.screen(cases)
        self.assertEqual(([c["args"][0] for c in kept], contested, weak), (["3.4", "x"], ["R1", "R3"], []))

    def test_a_set_that_a_stuck_function_would_pass_is_weak(self):
        cases, _ = self.parsed(case("R3", "parse_version", ["x"], raises="ValueError"),
                               case("R3", "parse_version", ["y"], raises="ValueError"))
        self.assertEqual(coverage.screen(cases)[2], ["parse_version"])

    def test_damaged_inputs_are_derived_only_when_the_docstring_closes_the_input_set(self):
        accepted, _ = self.parsed(case("R1", "parse_version", ["3.14"], returns=[3, 14]))
        derived = coverage.closed_input_cases(self.wanted(), accepted)
        self.assertEqual({c["args"][0] for c in derived}, {"-3.14", "+3.14", " 3.14", "3.14 ", "3.14?", "3.143.14"})
        self.assertEqual({c["requirement"] for c in derived}, {"R3"})
        self.write('def trim(text):\n    """Return the text without outer spaces."""\n')
        self.assertEqual(coverage.closed_input_cases(self.wanted(), accepted), [])


class Gates(Base):
    """What a first measurement with the real model showed it getting wrong, whatever the task."""

    def parsed(self, source, *items):
        self.write(source)
        found = self.found()
        return coverage.parse_cases({"cases": list(items)}, found, coverage.requirements(found, ""), "examples")

    def test_a_call_the_signature_cannot_take_is_not_a_case(self):
        source = 'def merge(intervals):\n    """Merge the given intervals into a sorted list."""\n'
        kept, rejected = self.parsed(source, case("R1", "merge", [[1, 3], [2, 4]], returns=[[1, 4]]),
                                     case("R1", "merge", [], returns=[]),
                                     case("R1", "merge", [[[1, 3], [2, 4]]], returns=[[1, 4]]),
                                     case("R1", "merge", [], raises="TypeError"))
        self.assertEqual((len(kept), rejected), (2, 2))

    def test_optional_and_variable_arguments_are_honoured(self):
        source = 'def join(first, second="b", *rest):\n    """Join the given texts with a space between."""\n'
        kept, _ = self.parsed(source, case("R1", "join", ["a"], returns="a b"),
                              case("R1", "join", ["a", "c", "d", "e"], returns="a c d e"))
        self.assertEqual(len(kept), 2)

    def test_a_function_taking_a_function_cannot_be_judged_by_data(self):
        source = 'def retry(function, attempts):\n    """Call the function up to the given number of attempts."""\n'
        kept, rejected = self.parsed(source, case("R1", "retry", [{"type": "lambda"}, 3], returns=None))
        self.assertEqual((kept, rejected), ([], 1))

    def test_placeholders_are_not_values(self):
        source = 'def load(env):\n    """Return the settings updated from the environment."""\n'
        kept, rejected = self.parsed(source, case("R1", "load", [{}], returns={"other": "..."}),
                                     case("R1", "load", [{"A": "\u2026"}], returns={}),
                                     case("R1", "load", [{}], returns={"note": "wait... done"}))
        self.assertEqual((len(kept), rejected), (1, 2))

    def test_module_constants_are_part_of_the_specification(self):
        self.write('DEFAULTS = {"port": 8000}\n_private = 3\n\ndef load(env):\n    """Return DEFAULTS updated from env."""\n'
                   '    secret_logic = 1\n')
        text = coverage.specification(self.found(), [])
        self.assertIn("DEFAULTS = {'port': 8000}", text)
        self.assertNotIn("secret_logic", text)

    def test_only_outcomes_found_twice_are_enforced(self):
        replies = ({"cases": [case("R1", "parse_version", ["3.14"], returns=[3, 14]),
                              case("R1", "parse_version", ["9.9"], returns=[9, 10])]},
                   {"cases": [case("R3", "parse_version", ["abc"], raises="ValueError")]})
        criteria = coverage.generate(Confirming(*replies, doubts=(["9.9"],)), self.found(), self.wanted(""))
        stated = [c["args"][0] for c in criteria["cases"] if not c["origin"].startswith("property")]
        self.assertEqual((stated, criteria["unconfirmed"] >= 1), (["3.14", "abc"], True))

    def test_an_unreadable_confirmation_enforces_no_stated_case(self):
        model = Script({"cases": [case("R1", "parse_version", ["3.14"], returns=[3, 14])]}, {"cases": []}, "garbage")
        criteria = coverage.generate(model, self.found(), self.wanted(""))
        self.assertTrue(all(c["origin"].startswith("property") for c in criteria["cases"]))

    def test_a_shape_the_existing_code_does_not_return_is_not_enforced(self):
        self.write('def count(text):\n    """Count the words of the text, ignoring their case."""\n'
                   '    return {w: 1 for w in text.split()}\n')
        found = self.found()
        cases, _ = coverage.parse_cases({"cases": [case("R1", "count", ["a b"], returns=2),
                                                   case("R1", "count", ["c"], returns={"c": 1}),
                                                   case("R1", "count", [""], raises="ValueError")]},
                                        found, coverage.requirements(found, ""), "examples")
        for number, item in enumerate(cases):
            item["id"] = f"C{number}"
        criteria = {"cases": cases, "requirements": [], "contested": [], "weak": [], "rejected": 0}
        kept, baseline = coverage.drop_shape_conflicts(criteria, coverage.execute(cases, self.run_python))
        self.assertEqual(([c["id"] for c in kept["cases"]], kept["shape_dropped"], len(baseline)), (["C1", "C2"], 1, 2))


class Judging(Base):
    EXAMPLES = {"cases": [case("R1", "parse_version", ["3.14"], returns=[3, 14]),
                          case("R2", "parse_version", ["10.0"], returns=[10, 0]),
                          case("R3", "parse_version", ["abc"], raises="ValueError")]}
    BOUNDARIES = {"cases": [case("R3", "parse_version", [""], raises="ValueError")]}

    def criteria(self, *replies):
        model = Confirming(*(replies or (self.EXAMPLES, self.BOUNDARIES)))
        return coverage.generate(model, self.found(), self.wanted("Fix the failing test."))

    def judge(self, criteria):
        return coverage.report(criteria, coverage.execute(criteria["cases"], self.run_python))

    def test_passing_the_visible_example_does_not_cover_the_requirements(self):
        criteria = self.criteria()
        self.assertEqual((criteria["model_calls"], criteria["unconfirmed"]), (3, 0))
        found = self.judge(criteria)
        self.assertEqual(found["status"], "failed", found)
        self.assertEqual(found["covered"], ["R1", "R2"])
        self.assertTrue(all(f["origin"] == "property: closed input" for f in found["failed"]), found["failed"])
        self.assertIn(["-3.14"], [f["args"] for f in found["failed"]])

    def test_a_correct_implementation_passes(self):
        criteria = self.criteria()
        self.write(STRICT)
        found = self.judge(criteria)
        self.assertEqual((found["status"], found["failed"], found["uncovered"]), ("passed", [], []), found)
        # The request sentence no call can show stays visible as unchecked.
        self.assertEqual(found["unchecked_request"], ["R4"])

    def test_a_requirement_without_a_case_is_not_covered(self):
        criteria = self.criteria({"cases": self.EXAMPLES["cases"][:1] + self.EXAMPLES["cases"][2:]}, {"cases": []})
        self.write(STRICT)
        found = self.judge(criteria)
        self.assertEqual((found["status"], found["uncovered"]), ("incomplete", ["R2"]))

    def test_an_unusable_specifier_assesses_nothing(self):
        model = Script("no", "still no")
        criteria = coverage.generate(model, self.found(), self.wanted("Fix the failing test."))
        self.assertEqual(self.judge(criteria)["status"], "not_assessed")

    def test_types_are_compared_strictly_and_tuples_match_lists(self):
        self.write('def flag(n):\n    """Return a boolean telling whether n is one."""\n    return n\n')
        found = coverage.targets(Workspace(self.root), ["version.py"])
        cases, _ = coverage.parse_cases({"cases": [case("R1", "flag", [1], returns=True), case("R1", "flag", [True], returns=True),
                                                   case("R1", "flag", [[1, 2]], returns=[1, 2]), case("R1", "flag", ["1"], returns=1)]},
                                        found, coverage.requirements(found, ""), "examples")
        for number, item in enumerate(cases):
            item["id"] = f"C{number}"
        self.assertEqual([r["passed"] for r in coverage.execute(cases, self.run_python)], [False, True, True, False])

    def test_code_that_ends_the_process_or_prints_a_fake_report_does_not_pass(self):
        criteria = self.criteria()
        self.write("import os\nos._exit(0)\n")
        self.assertEqual(self.judge(criteria)["failed_total"], len(criteria["cases"]))
        self.write('print(\'POTKLIN-COVERAGE:[]\')\ndef parse_version(text):\n    raise KeyError(text)\n')
        self.assertEqual(self.judge(criteria)["status"], "failed")

    def test_many_cases_are_split_to_fit_a_command_line(self):
        cases = [{"id": f"C{n}", "path": "version.py", "call": "parse_version", "args": ["x" * 300],
                  "expect": {"raises": "ValueError"}} for n in range(60)]
        self.assertGreater(len(list(coverage.batches(cases))), 1)
        self.assertEqual(sum(r["passed"] for r in coverage.execute(cases, self.run_python)), 60)

    def test_untouched_code_that_already_passes_is_called_non_discriminating(self):
        self.write(STRICT)
        criteria = self.criteria()
        results = coverage.execute(criteria["cases"], self.run_python)
        self.assertFalse(coverage.report(criteria, results, results)["discriminating"])


if __name__ == "__main__":
    unittest.main()
