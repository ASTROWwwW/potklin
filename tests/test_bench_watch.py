"""Benches stop for lack of memory instead of pushing the machine until something is killed."""
import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from potklin.watchdog import ResourceSuspend, Watchdog
from scripts import agent_eval, bench_watch, compare_engines, coverage_eval, placement_ab
from tests.test_watchdog import DIRE, FINE


def machine(*readings):
    """A watch over scripted readings; the last one repeats."""
    feed = list(readings)

    def make(**kw):
        return Watchdog(interval=0.01, sample=lambda: feed.pop(0) if len(feed) > 1 else feed[0], **kw)

    return make


def short_of_memory(module):
    return mock.patch.object(module, "watching", lambda: bench_watch.watching(machine(DIRE)))


class Engine:
    """Answers the questions a bench asks before running, and records any request for a reply."""

    def __init__(self, model="m", *a, **k):
        self.model, self.chats, self.unloaded, self.abort = model, 0, 0, None

    def chat(self, *a, **k):
        self.chats += 1
        raise AssertionError("the model must not be called")

    def request(self, path, data=None):
        return {"models": [{"name": "m", "digest": "d"}]}

    def vram_held(self):
        return 0

    def unload(self):
        self.unloaded += 1


class Helper(unittest.TestCase):
    def test_pressure_alone_refuses_a_start(self):
        tight = {**FINE, "commit_free_gb": 4.0}
        with bench_watch.watching(machine(tight)) as watch, self.assertRaises(ResourceSuspend):
            watch.admit()
        with bench_watch.watching(machine(FINE)) as watch:
            watch.admit()


class Benches(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name, "rows.jsonl")

    def run_main(self, module, *argv):
        engine = Engine()
        said = io.StringIO()
        with short_of_memory(module), mock.patch.object(module, "Ollama", lambda *a, **k: engine), \
                mock.patch.object(sys, "argv", ["bench", *argv]), contextlib.redirect_stdout(said), \
                contextlib.redirect_stderr(io.StringIO()):
            code = module.main()
        self.assertEqual((code, engine.chats), (bench_watch.STOPPED, 0), said.getvalue())
        self.assertIn("memory", said.getvalue())
        return said.getvalue()

    def test_coverage_eval(self):
        self.run_main(coverage_eval, "--model", "m", "--out", str(self.out), "--set", "unseen")

    def test_agent_eval(self):
        self.run_main(agent_eval, "--model", "m", "--allow-busy")

    def test_compare_engines(self):
        self.run_main(compare_engines, "--model", "m", "--out", str(self.out), "--allow-busy")

    def test_placement_ab(self):
        self.run_main(placement_ab, "--model", "m", "--out", str(self.out))

    def test_a_running_cell_is_killed_when_memory_turns_critical(self):
        dog = Watchdog(interval=0.01, sample=lambda: DIRE)
        dog.observe()
        dog.observe()
        args = SimpleNamespace(model="m", steps=1, context=4096, allow_busy=False, cell_timeout=60)
        sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
        started = time.monotonic()
        with mock.patch.object(compare_engines, "cell_command", lambda *a: sleeper), self.assertRaises(ResourceSuspend):
            compare_engines.run_cell(("standard", Path(self.tmp.name), []), "t", 7, args, bench_watch.BenchWatch(dog))
        self.assertLess(time.monotonic() - started, 30)

    def test_a_finished_cell_still_returns_its_row(self):
        row = json.dumps({"task": "t", "oracle": True})
        args = SimpleNamespace(model="m", steps=1, context=4096, allow_busy=False, cell_timeout=60)
        printer = [sys.executable, "-c", f"print({row!r})"]
        with mock.patch.object(compare_engines, "cell_command", lambda *a: printer):
            found = compare_engines.run_cell(("standard", Path(self.tmp.name), []), "t", 7, args)
        self.assertEqual(found, {"task": "t", "oracle": True})


if __name__ == "__main__":
    unittest.main()
