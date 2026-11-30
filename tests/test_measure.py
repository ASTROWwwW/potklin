import io
import json
import unittest
from unittest import mock
from potklin import resources
from potklin.metrics import Metrics
from potklin.mission import FILE_WRITES, render
from potklin.ollama import ModelReplyError, ModelTimeout, Ollama
from potklin.working import WorkingMemory, weigh


class Stream(io.BytesIO):
    """A scripted HTTP body; an exception in the list is raised at that point."""

    def __init__(self, *parts):
        super().__init__()
        self.parts = parts

    def __iter__(self):
        for part in self.parts:
            if isinstance(part, BaseException):
                raise part
            yield (json.dumps(part) + "\n").encode()


class Streaming(unittest.TestCase):
    def reply(self, *parts):
        with mock.patch.object(Ollama, "open", return_value=Stream(*parts)) as opened:
            result = Ollama("m").chat([{"role": "user", "content": "x"}])
        self.assertTrue(opened.call_args.args[1]["stream"])
        return result

    def test_chunks_become_one_reply_with_engine_figures(self):
        call = {"function": {"name": "files.read", "arguments": {"path": "a"}}}
        result = self.reply({"message": {"thinking": "hm"}}, {"message": {"content": "Hel"}},
                            {"message": {"content": "lo", "tool_calls": [call]}},
                            {"message": {"content": ""}, "done": True, "done_reason": "stop",
                             "prompt_eval_count": 40, "eval_count": 3})
        self.assertEqual(result["message"], {"role": "assistant", "content": "Hello", "thinking": "hm",
                                             "tool_calls": [call]})
        self.assertEqual((result["prompt_eval_count"], result["client"]["chunks"]), (40, 3))

    def test_a_timeout_says_how_far_the_reply_got(self):
        for parts, phase, chunks in (((TimeoutError(),), "before any visible output", 0),
                                     (({"message": {"content": "a"}}, TimeoutError()), "while generating", 1)):
            with self.subTest(phase=phase), self.assertRaises(ModelTimeout) as raised:
                self.reply(*parts)
            self.assertEqual((raised.exception.partial["phase"], raised.exception.partial["chunks"]), (phase, chunks))

    def test_a_parse_error_inside_the_stream_is_a_bad_reply(self):
        with self.assertRaises(ModelReplyError):
            self.reply({"error": "XML syntax error on line 3"})
        with self.assertRaises(RuntimeError) as raised:
            self.reply({"error": "model requires more system memory"})
        self.assertNotIsInstance(raised.exception, ModelReplyError)

    def test_a_truncated_stream_is_not_a_reply(self):
        with self.assertRaisesRegex(RuntimeError, "ended before"):
            self.reply({"message": {"content": "half"}})


class Memory(unittest.TestCase):
    def history(self, budget, steps):
        """steps: (tool, args, data or error). Returns what each successive call would send."""
        memory, turns, observations, forgotten, sent = WorkingMemory(budget, set(FILE_WRITES)), [], [], [], []
        for tool, args, data in steps:
            observation = {"tool": tool, "args": args}
            observation.update(data if isinstance(data, dict) else {"data": data})
            observations.append(observation)
            turns.append(({"role": "assistant", "content": f"note {len(observations)}", "tool_calls": []},
                          [("tool", tool, len(observations) - 1)]))
            sent.append(memory.messages("system", "Task: keep the constraint.", turns, observations, render,
                                        forgotten.append))
        return memory, sent, forgotten

    @staticmethod
    def read(path, size=1500, mark="x"):
        return ("files.read", {"path": path}, mark * size)

    def test_history_is_only_appended_until_the_budget_is_exceeded(self):
        memory, sent, _ = self.history(20000, [self.read(f"f{i}") for i in range(8)])
        self.assertEqual(memory.compactions, 0)
        for before, after in zip(sent, sent[1:]):
            self.assertEqual(after[:len(before)], before)

    def test_compaction_is_rare_final_and_stays_inside_the_budget(self):
        memory, sent, _ = self.history(12000, [self.read(f"f{i}") for i in range(40)])
        self.assertTrue(all(weigh(m) <= 12000 for m in sent))
        self.assertLess(memory.compactions, 12)
        rewritten = sum(after[:len(before)] != before for before, after in zip(sent, sent[1:]))
        self.assertEqual(rewritten, memory.compactions)
        self.assertEqual(sent[-1][1]["content"].splitlines()[0], "Task: keep the constraint.")

    def test_superseded_reads_go_first(self):
        steps = [self.read("keep.py", mark="k"), self.read("edited.py", mark="e"),
                 ("files.replace", {"path": "edited.py"}, "{}"), self.read("a.py"), self.read("b.py"),
                 self.read("c.py"), self.read("d.py")]
        memory, sent, forgotten = self.history(8800, steps)
        # The older read of keep.py still says something true, so the stale one of edited.py leaves before it.
        self.assertEqual(forgotten[:2], [1, 0])
        self.assertIn("the file has changed since", json.dumps(sent[-1]))

    def test_what_was_observed_survives_dropping_old_exchanges(self):
        failure = ("files.list", {"path": "."}, {"error": "acceptance_failed", "detail": "not done",
                                                 "data": "AssertionError: total was 41"})
        steps = [failure, ("files.replace", {"path": "core.py"}, "{}")]
        steps += [("files.read", {"path": f"f{i}"}, {"error": "ValueError", "detail": "missing " * 40}) for i in range(60)]
        steps += [self.read(f"g{i}") for i in range(10)]
        memory, sent, _ = self.history(5000, steps)
        head = sent[-1][1]["content"]
        self.assertGreater(memory.dropped, 0)
        for kept in ("Task: keep the constraint.", "Files changed so far (observed): core.py", "total was 41",
                     "earlier notes (claims, not verified)"):
            self.assertIn(kept, head)

    def test_one_huge_result_is_shortened_once(self):
        _, sent, forgotten = self.history(6000, [self.read("huge", 40000), self.read("small", 100)])
        self.assertTrue(all(weigh(m) <= 6600 for m in sent), [weigh(m) for m in sent])
        self.assertIn("shortened", sent[0][-1]["content"])
        self.assertEqual(sent[1][:len(sent[0])], sent[0])


class Accounting(unittest.TestCase):
    def test_calls_are_summed_by_kind_with_the_reusable_prefix(self):
        metrics = Metrics(lambda: {"ram_free_gb": 9.0, "vram_used_mb": 100})
        first = [{"role": "user", "content": "a" * 500}]
        reply = {"prompt_eval_count": 120, "prompt_eval_duration": 2_000_000_000, "eval_count": 7,
                 "eval_duration": 500_000_000}
        metrics.model_call("work", first, [], 3.0, reply)
        entry = metrics.model_call("review", first + [{"role": "assistant", "content": "b"}], [], 1.0, reply)
        self.assertGreater(entry["reused_chars"], 500)
        metrics.tool("files.read", 0.25)
        metrics.verification(1.5)
        summary = metrics.summary()
        self.assertEqual((summary["model_calls"], summary["by_kind"]["review"]["prompt_s"]), (2, 2.0))
        self.assertEqual((summary["tool_seconds"], summary["verification_seconds"]), ({"files.read": 0.25}, 1.5))
        self.assertEqual(summary["lowest_ram_free_gb"], 9.0)
        self.assertNotIn("a" * 20, json.dumps(summary))

    def test_a_failed_call_keeps_how_far_it_got(self):
        error = ModelTimeout("slow", {"phase": "while generating", "chunks": 12, "first_output_s": 4.0})
        entry = Metrics().model_call("work", [], None, 9.0, None, error)
        self.assertEqual((entry["error"], entry["phase"], entry["chunks"]), ("ModelTimeout", "while generating", 12))


class Preflight(unittest.TestCase):
    IDLE = {"ram_free_gb": 40.0, "commit_free_gb": 30.0, "vram_used_mb": 900, "gpu_busy_pct": 3, "cpu_busy_pct": 6}

    def test_an_idle_machine_is_ready(self):
        self.assertTrue(resources.judge(self.IDLE)["ready"])

    def test_each_kind_of_saturation_refuses(self):
        for key, value in (("ram_free_gb", 6.0), ("commit_free_gb", 2.3), ("vram_used_mb", 3900),
                           ("gpu_busy_pct", 80), ("cpu_busy_pct", 60)):
            with self.subTest(key=key):
                verdict = resources.judge({**self.IDLE, key: value})
                self.assertFalse(verdict["ready"])
                self.assertEqual(len(verdict["reasons"]), 1)

    def test_the_tested_models_own_memory_is_not_held_against_it(self):
        self.assertTrue(resources.judge({**self.IDLE, "vram_used_mb": 15000, "ram_free_gb": 8.0}, 13500)["ready"])

    def test_a_missing_reading_is_reported_not_assumed(self):
        verdict = resources.judge({"ram_free_gb": 40.0})
        self.assertTrue(verdict["ready"])
        self.assertIn("gpu_busy_pct", verdict["unknown"])

    def test_sampling_works_on_this_machine(self):
        values = resources.sample(cpu_seconds=0.2)
        self.assertTrue(all(isinstance(v, (int, float)) and v >= 0 for v in values.values()), values)


if __name__ == "__main__":
    unittest.main()
