"""Defects found by reviewing the coverage and memory-watch code before closing."""
import json
import unittest
from pathlib import Path
from potklin import coverage
from potklin.mods import Workspace
from potklin.watchdog import ResourceSuspend, Watchdog
from tests.test_watchdog import DIRE, FINE, wait_for
from tests.test_coverage import STRICT, Base, Confirming, case
from tests.test_coverage_and_watch import SPEC, Base as Runtime, writing
from tests.test_coverage_and_watch import STUB


class DamageStillApplies(unittest.TestCase):
    def test_a_repeated_mixed_text_is_still_damage(self):
        self.assertIn("v1.2v1.2", coverage.damaged_forms("v1.2", "Return the parts.", ["v1.2"]))
        self.assertIn("1h30m1h30m", coverage.damaged_forms("1h30m", "Return the seconds.", ["1h30m"]))
        for plain in ("55", "abc"):
            self.assertNotIn(plain * 2, coverage.damaged_forms(plain, "Return it.", [plain]))


class CorrectCodeMustNotBeRejected(Base):
    def judged(self, source, *stated):
        self.write(source)
        found = self.found()
        wanted = coverage.requirements(found, "")
        criteria = coverage.generate(Confirming({"cases": list(stated)}, {"cases": []}), found, wanted)
        return coverage.report(criteria, coverage.execute(criteria["cases"], self.run_python))

    def assert_accepted(self, found):
        self.assertEqual(found["failed"], [], found["failed"])

    def test_repeating_a_number_gives_another_number(self):
        self.assert_accepted(self.judged(
            'def count(text):\n    """Return the integer written in text, made of digits. Raise ValueError for anything else."""\n'
            '    if not (text.isascii() and text.isdigit()):\n        raise ValueError(text)\n    return int(text)\n',
            case("R1", "count", ["5"], returns=5), case("R2", "count", ["x"], raises="ValueError")))

    def test_a_sign_the_docstring_allows_is_not_damage(self):
        self.assert_accepted(self.judged(
            'def signed(text):\n    """Return the integer in text, which may carry a leading sign. Raise ValueError for anything else."""\n'
            '    body = text[1:] if text[:1] in "+-" else text\n'
            '    if not (body.isascii() and body.isdigit()):\n        raise ValueError(text)\n    return int(text)\n',
            case("R1", "signed", ["5"], returns=5), case("R2", "signed", ["x"], raises="ValueError")))

    def test_blanks_the_docstring_allows_are_not_damage(self):
        self.assert_accepted(self.judged(
            'def spaced(text):\n    """Return the digits of text as an integer, ignoring surrounding whitespace. Raise ValueError for anything else."""\n'
            '    body = text.strip()\n    if not (body.isascii() and body.isdigit()):\n        raise ValueError(text)\n    return int(body)\n',
            case("R1", "spaced", ["7a"], raises="ValueError"), case("R1", "spaced", ["70"], returns=70)))

    def test_a_generator_is_compared_by_what_it_yields(self):
        self.assert_accepted(self.judged(
            'def evens(limit):\n    """Yield the even numbers below the limit, in order."""\n'
            '    yield from range(0, limit, 2)\n',
            case("R1", "evens", [5], returns=[0, 2, 4]), case("R1", "evens", [1], returns=[0])))

    def test_a_generator_that_raises_while_iterated_counts_as_raising(self):
        found = self.judged(
            'def checked(limit):\n    """Yield numbers below the limit. Raise ValueError if the limit is negative."""\n'
            '    if limit < 0:\n        raise ValueError(limit)\n    yield from range(limit)\n',
            case("R2", "checked", [-1], raises="ValueError"), case("R1", "checked", [2], returns=[0, 1]))
        self.assert_accepted(found)

    def test_a_required_keyword_only_argument_cannot_be_judged_by_these_cases(self):
        self.write('def scale(value, *, factor):\n    """Return the value multiplied by the factor."""\n    return value * factor\n')
        found = self.found()
        kept, rejected = coverage.parse_cases({"cases": [case("R1", "scale", [2], returns=4)]}, found,
                                              coverage.requirements(found, ""), "examples")
        self.assertEqual((kept, rejected), ([], 1))

    def test_a_module_with_a_relative_import_loads(self):
        package = self.root / "pkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "base.py").write_text("OFFSET = 10\n")
        (package / "tool.py").write_text('from .base import OFFSET\n\ndef shift(n):\n    """Return n plus the offset of ten."""\n'
                                         '    return n + OFFSET\n')
        found = coverage.targets(Workspace(self.root), ["pkg/tool.py"])
        cases, _ = coverage.parse_cases({"cases": [case("R1", "shift", [1], returns=11)]}, found,
                                        coverage.requirements(found, ""), "examples")
        cases[0]["id"] = "C1"
        self.assertEqual(coverage.execute(cases, self.run_python)[0]["passed"], True)

    def test_a_forged_unreadable_report_fails_the_cases_without_crashing(self):
        cases = [{"id": "C1", "path": "version.py", "call": "parse_version", "args": ["1.2"], "expect": {"returns": [1, 2]}}]
        for output in ("POTKLIN-COVERAGE:{not json", "POTKLIN-COVERAGE:5", 'POTKLIN-COVERAGE:[{"nope": 1}]'):
            with self.subTest(output=output):
                self.assertEqual(coverage.execute(cases, lambda argv: output)[0]["passed"], False)


class CoverageSideEffects(Runtime):
    """Running the criteria runs the delivered code, after the verification that looks for side effects."""
    PLANTING = STRICT.replace("    parts = text.split(\".\")\n",
                              "    if text == \"10.2\":\n        open(\"planted.py\", \"w\").write(\"x = 1\")\n"
                              "    parts = text.split(\".\")\n")

    def test_files_created_while_covering_void_the_proof(self):
        model = Confirming(*SPEC, *writing(self.PLANTING))
        result = self.orchestrator(model).start(self.contract(coverage=True))
        self.assertTrue((self.root / "planted.py").exists())
        self.assertFalse(result["verified"], result["verdict"])
        self.assertIn("planted.py", " ".join(result["verdict"]["integrity"]))

    def test_files_created_by_the_first_run_of_the_criteria_are_flagged(self):
        (self.root / "version.py").write_text(STUB.replace(
            "    raise NotImplementedError\n",
            # Only a criterion calls it with this input: the visible check never creates the file.
            "    if text == '10.2':\n        open('early.txt', 'w').write('x')\n    raise NotImplementedError\n"),
            encoding="utf-8")
        model = Confirming(*SPEC, *writing(STRICT))
        result = self.orchestrator(model).start(self.contract(coverage=True))
        self.assertFalse(result["verified"], result["verdict"])
        self.assertIn("early.txt", " ".join(result["verdict"]["integrity"]))

    def test_a_memory_suspension_while_covering_is_an_interruption(self):
        model = Confirming(*SPEC, *writing(STRICT))
        orchestrator = self.orchestrator(model)
        real, calls = orchestrator.run_python, []

        def short(argv):
            calls.append(argv)
            if len(calls) > 1:
                raise ResourceSuspend("memory critical")
            return real(argv)

        orchestrator.run_python = short
        result = orchestrator.start(self.contract(coverage=True))
        self.assertEqual((result["status"], result["verified"], result["resumable"]), ("suspended", False, True))


if __name__ == "__main__":
    unittest.main()


class RehearsalIsWatched(Runtime):
    def test_the_replay_on_a_fresh_copy_runs_under_the_memory_watch(self):
        import contextlib, io, sys
        from unittest import mock
        from potklin import __main__ as cli
        from tests.test_coverage_and_watch import VISIBLE
        commands = Path(self.tmp.name).parent / (Path(self.tmp.name).name + ".c.json")
        commands.write_text(json.dumps({"test": [sys.executable, "-c", VISIBLE]}))
        journal = Path(str(commands) + ".sqlite3")
        seen, real = [], cli.prove

        def spy(stage, specs, commands_for):
            def watched_commands(place):
                built = commands_for(place)
                seen.append(built.abort is not None)
                return built
            return real(stage, specs, watched_commands)

        try:
            with mock.patch.object(cli, "prove", spy), mock.patch.object(cli, "Ollama", lambda *a, **k: Confirming(*writing(STRICT))), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                cli.main(["--workspace", str(self.root), "--journal", str(journal), "mission", "Implement it.",
                          "--allow-write", "--only", "version.py", "--commands", str(commands), "--allow-exec",
                          "--check", "command:test", "--no-review", "--isolate"])
        finally:
            commands.unlink(missing_ok=True)
            journal.unlink(missing_ok=True)
        self.assertEqual(seen, [True])


class Interrupting(Confirming):
    """Raises the memory suspension on the first request whose system prompt contains `at`."""

    def __init__(self, *replies, at):
        super().__init__(*replies)
        self.at = at

    def chat(self, messages, tools=None, **kw):
        if self.at in messages[0]["content"]:
            raise ResourceSuspend("memory critical")
        return super().chat(messages, tools=tools, **kw)


class SuspendedOutsideAnAttempt(Runtime):
    def assert_suspended(self, result):
        self.assertEqual((result["status"], result["verified"], result["resumable"]), ("suspended", False, True))
        self.assertIn("memory critical", result["error"])

    def test_while_the_criteria_are_written(self):
        model = Interrupting(*SPEC, *writing(STRICT), at="acceptance")
        self.assertIn("acceptance", coverage.PROMPT)
        first = self.orchestrator(model).start(self.contract(coverage=True))
        self.assert_suspended(first)

    def test_while_the_plan_is_made_and_the_run_can_resume(self):
        from potklin import planner
        marker = planner.PROMPT[:40]
        first = self.orchestrator(Interrupting(*writing(STRICT), at=marker)).start(self.contract(mode="deep"))
        self.assert_suspended(first)
        granted = {"allow_write": True, "allow_exec": True}
        again = self.orchestrator(Confirming(*writing(STRICT))).resume(first["run"], granted, False)
        self.assertNotEqual(again["status"], "suspended")


class WatchRobustness(unittest.TestCase):
    def test_an_unexpected_sensor_error_does_not_end_the_watch(self):
        calls = []

        def broken():
            calls.append(1)
            if len(calls) == 2:
                raise TypeError("sensor")
            return FINE

        dog = Watchdog(interval=0.01, sample=broken).start()
        wait_for(lambda: len(calls) > 4, 3)
        dog.stop()
        self.assertGreater(len(calls), 4)

    def test_a_watch_started_again_watches_again(self):
        calls = []
        dog = Watchdog(interval=0.01, sample=lambda: calls.append(1) or FINE).start()
        dog.stop()
        seen = len(calls)
        dog.start()
        wait_for(lambda: len(calls) > seen + 3, 3)
        dog.stop()
        self.assertGreater(len(calls), seen + 3)

    def test_a_model_that_cannot_be_unloaded_still_suspends_cleanly(self):
        dog = Watchdog(interval=0.01, sample=lambda: DIRE)
        dog.observe()
        dog.observe()

        def refuses():
            raise RuntimeError("the engine did not release the model")

        with self.assertRaises(ResourceSuspend):
            dog.gate(refuses, wait=0.05)
