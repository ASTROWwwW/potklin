import tempfile
import unittest
from pathlib import Path
from potklin import placement
from potklin.governor import Governor
from potklin.ollama import ModelTimeout

SHOW = {"model_info": {"general.architecture": "toy", "toy.block_count": 40, "toy.embedding_length": 2048,
                       "toy.attention.head_count": 16, "toy.attention.head_count_kv": 4}}
SHAPE = placement.shape_from(SHOW, 20000 * placement.MB)


def profile(num_gpu, footprint, tps, context=32768, digest="d"):
    return placement.Profile(digest, num_gpu, context, footprint, tps, "2026-01-01")


class Decisions(unittest.TestCase):
    def test_the_shape_comes_from_what_the_engine_reports(self):
        self.assertEqual((SHAPE.layers, round(SHAPE.weights_mb)), (40, 20000))
        # 40 layers x 4 heads x (128 + 128) x 1.0625 bytes x 1000 tokens
        self.assertAlmostEqual(SHAPE.kv_mb_per_1k_tokens, 40 * 4 * 256 * 34 / 32 * 1000 / placement.MB)
        with self.assertRaises(ValueError):
            placement.shape_from({"model_info": {}}, 1)

    def test_layers_follow_the_free_memory(self):
        none = placement.layers_that_fit(SHAPE, 1000, 8192, 2000)
        some = placement.layers_that_fit(SHAPE, 8000, 8192, 2000)
        more = placement.layers_that_fit(SHAPE, 12000, 8192, 2000)
        self.assertEqual(none, 0)
        self.assertTrue(0 < some < more <= 40)
        self.assertLessEqual(placement.gpu_need_mb(SHAPE, some, 8192, 2000), 8000)
        self.assertGreater(placement.gpu_need_mb(SHAPE, some + 1, 8192, 2000), 8000)

    def test_the_fastest_measured_profile_that_fits_wins(self):
        profiles = [profile(None, 12900, 55), profile(16, 8000, 22), profile(24, 11000, 30)]
        roomy = placement.choose(profiles, SHAPE, "d", 15000, 24576, 1024, 2000)
        tight = placement.choose(profiles, SHAPE, "d", 10000, 24576, 1024, 2000)
        self.assertEqual((roomy.name, roomy.source, tight.name), ("auto", "measured", "num_gpu=16"))

    def test_other_weights_smaller_contexts_and_failed_choices_are_ignored(self):
        profiles = [profile(8, 5000, 99, digest="other"), profile(12, 5000, 90, context=8192), profile(16, 8000, 22)]
        chosen = placement.choose(profiles, SHAPE, "d", 12000, 24576, 1024, 2000)
        self.assertEqual(chosen.name, "num_gpu=16")
        fallback = placement.choose(profiles, SHAPE, "d", 12000, 24576, 1024, 2000, avoid={"num_gpu=16"})
        self.assertEqual(fallback.source, "estimated")
        again = placement.choose([], SHAPE, "d", 12000, 24576, 1024, 2000, avoid={fallback.name})
        self.assertLess(again.num_gpu, fallback.num_gpu)

    def test_automatic_placement_is_never_assumed(self):
        chosen = placement.choose([], SHAPE, "d", 64000, 24576, 1024, 2000)
        self.assertEqual((chosen.num_gpu, chosen.source), (40, "estimated"))

    def test_the_context_holds_prompt_and_reply_and_only_grows(self):
        self.assertEqual(placement.context_for(3000, 1024, 32768), 8192)
        self.assertEqual(placement.context_for(40000, 4096, 32768), 24576)
        self.assertEqual(placement.context_for(3000, 1024, 32768, current=24576), 24576)
        self.assertEqual(placement.context_for(10**6, 4096, 32768), 32768)

    def test_loading_is_refused_when_it_would_swap(self):
        choice = placement.Choice(10, 8192, None, "estimated", "")
        with self.assertRaisesRegex(placement.ResourceExhausted, "needed to load"):
            placement.require_room(SHAPE, choice, 8.0, 20.0, None, 4.0)
        with self.assertRaisesRegex(placement.ResourceExhausted, "commit"):
            placement.require_room(SHAPE, choice, 60.0, 0.9, None, 4.0)
        # Reloading the same layout, or one with fewer layers in main memory, adds no pressure.
        placement.require_room(SHAPE, choice, 1.0, 0.1, choice, 4.0)
        placement.require_room(SHAPE, placement.Choice(30, 8192, None, "estimated", ""), 1.0, 0.1, choice, 4.0)
        # Moving most of the model to main memory is checked, counting only what the old layout returns.
        moved = placement.Choice(2, 8192, None, "estimated", "")
        with self.assertRaisesRegex(placement.ResourceExhausted, "needed to load"):
            placement.require_room(SHAPE, moved, 2.0, 30.0, placement.Choice(36, 8192, None, "estimated", ""), 4.0)

    def test_a_collapse_needs_several_slow_replies_of_enough_tokens(self):
        watch = placement.Watch(expected=30)
        self.assertEqual(watch.observe(5, 10), (None, False))
        self.assertFalse(watch.observe(100, 30)[1])
        self.assertTrue(watch.observe(100, 30)[1])
        unprofiled = placement.Watch()
        unprofiled.observe(100, 4)
        self.assertEqual([unprofiled.observe(100, 30)[1], unprofiled.observe(100, 5)[1], unprofiled.observe(100, 30)[1]],
                         [False, False, False])

    def test_profiles_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp, "sub", "profiles.json")
            self.assertEqual(placement.load_profiles(file), [])
            placement.save_profiles(file, [profile(8, 5000, 12)])
            self.assertEqual(placement.load_profiles(file), [profile(8, 5000, 12)])


class FakeClient:
    model = "m"

    def __init__(self, speeds, context=32768):
        self.speeds, self.context, self.options, self.not_after = list(speeds), context, {}, None
        self.held, self.unloads, self.sent = 0, 0, []

    def request(self, path):
        return {"models": [{"name": "m", "digest": "d", "size": 20000 * placement.MB}]}

    def show(self):
        return SHOW

    def vram_held(self):
        return self.held

    def unload(self):
        self.unloads += 1
        self.held = 0

    def chat(self, messages, **options):
        self.sent.append((self.context, self.options.get("num_gpu", "auto")))
        speed = self.speeds.pop(0)
        if speed == "crash":
            raise RuntimeError('Ollama returned HTTP 500: {"error":"llama-server process has terminated"}')
        if speed is None:
            raise ModelTimeout("silent", {"phase": "before any visible output"})
        self.held = 9000
        return {"message": {"content": "ok"}, "eval_count": 100, "eval_duration": int(100 / speed * 1e9)}


class Governing(unittest.TestCase):
    def governor(self, client, free_vram=12000, ram=60.0, **options):
        readings = {"vram_total_mb": 16303, "vram_used_mb": 16303 - free_vram, "ram_free_gb": ram, "commit_free_gb": 30.0}
        self.readings = readings

        def sample():
            return {**readings, "vram_used_mb": readings["vram_used_mb"] + client.held}

        return Governor(client, sample=sample, **options)

    def ask(self, governor, size=100):
        return governor.chat([{"role": "user", "content": "x" * size}], tokens=1024)

    def test_it_loads_with_what_fits_and_keeps_it(self):
        client = FakeClient([20, 20, 20])
        governor = self.governor(client, profiles=[profile(24, 10000, 30), profile(None, 13000, 55)])
        for _ in range(3):
            reply = self.ask(governor)
        self.assertEqual(client.sent, [(16384, 24)] * 3)
        self.assertEqual((client.unloads, reply["placement"]["choice"]), (0, "num_gpu=24"))

    def test_two_slow_replies_move_layers_off_the_gpu_between_requests(self):
        client = FakeClient([30, 3, 3, 25])
        governor = self.governor(client, profiles=[profile(24, 10000, 30), profile(16, 8000, 22)])
        for _ in range(4):
            self.ask(governor)
        self.assertEqual([g for _, g in client.sent], [24, 24, 24, 16])
        self.assertEqual(client.unloads, 1)
        self.assertEqual(governor.history[-1]["why"], "decode speed collapsed")

    def test_a_silent_reply_is_cancelled_reconfigured_and_sent_again(self):
        client = FakeClient([None, 20])
        governor = self.governor(client, profiles=[profile(24, 10000, 30), profile(16, 8000, 22)])
        self.assertEqual(self.ask(governor)["message"]["content"], "ok")
        self.assertEqual([g for _, g in client.sent], [24, 16])

    def test_retries_are_bounded(self):
        client = FakeClient([None] * 10)
        governor = self.governor(client)
        for _ in range(5):
            with self.assertRaises(ModelTimeout):
                self.ask(governor)
        self.assertLessEqual(len(client.sent), 5 + 3)

    def test_an_engine_crash_is_retried_elsewhere_once_then_blocks(self):
        client = FakeClient(["crash", 20])
        governor = self.governor(client, profiles=[profile(24, 10000, 30), profile(16, 8000, 22)])
        self.assertEqual(self.ask(governor)["message"]["content"], "ok")
        self.assertEqual([g for _, g in client.sent], [24, 16])
        client = FakeClient(["crash", "crash", 20])
        with self.assertRaisesRegex(placement.ResourceExhausted, "crashed twice"):
            self.ask(self.governor(client))
        self.assertEqual(len(client.sent), 2)

    def test_the_context_grows_once_when_needed(self):
        client = FakeClient([20, 20, 20])
        governor = self.governor(client)
        self.ask(governor)
        self.ask(governor, size=50000)
        self.ask(governor)
        self.assertEqual([c for c, _ in client.sent], [16384, 24576, 24576])
        self.assertEqual(client.unloads, 1)

    def test_it_refuses_to_load_into_a_saturated_machine(self):
        client = FakeClient([20])
        with self.assertRaises(placement.ResourceExhausted):
            self.ask(self.governor(client, ram=3.0))
        self.assertEqual(client.sent, [])

    def test_without_a_reading_it_changes_nothing(self):
        client = FakeClient([20])
        governor = Governor(client, sample=lambda: {})
        self.ask(governor)
        self.assertEqual(client.sent, [(16384, "auto")])


if __name__ == "__main__":
    unittest.main()
