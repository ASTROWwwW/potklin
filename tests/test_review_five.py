"""Defects the second pass of the fourth reviewer found in the first round of fixes."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from potklin import memory, placement, teaching
from potklin.core import Journal
from potklin.limits import size_of
from potklin.ollama import ModelTimeout
from potklin.orchestrator import RunStore
from tests.test_placement import FakeClient, Governing, profile


class Ownership(unittest.TestCase):
    """N1 and M4."""
    governor = Governing.governor
    ask = Governing.ask

    def test_an_evicted_model_returns_no_memory_and_is_not_unloaded(self):
        client = FakeClient([30, 20])
        governor = self.governor(client, free_vram=6000, profiles=[profile(6, 4000, 10), profile(12, 8000, 20, context=65536)])
        self.ask(governor)
        client.held = 0
        self.readings.update(vram_used_mb=16303 - 12000, ram_free_gb=2.0, commit_free_gb=1.0)
        with self.assertRaises(placement.ResourceExhausted):
            self.ask(governor, size=60000)
        self.assertEqual((client.unloads, len(client.sent)), (0, 1))

    def test_a_first_reply_that_times_out_still_leaves_a_load_we_own(self):
        class Stays(FakeClient):
            def chat(self, messages, **options):
                try:
                    return super().chat(messages, **options)
                except ModelTimeout:
                    self.held = 9000
                    raise

        client = Stays([None, 20])
        governor = self.governor(client, profiles=[profile(24, 10000, 30), profile(16, 8000, 22)])
        self.ask(governor)
        self.assertEqual([layers for _, layers in client.sent], [24, 16])
        governor.release()
        self.assertEqual(client.held, 0)
        client = Stays([None, None])
        governor = self.governor(client)
        with self.assertRaises(ModelTimeout):
            self.ask(governor)
        governor.release()
        self.assertEqual(client.held, 0)

    def test_a_refused_optional_reconfiguration_keeps_the_slow_load_working(self):
        client = FakeClient([30, 3, 3, 3])
        governor = self.governor(client, profiles=[profile(24, 10000, 30), profile(4, 3000, 5)])
        for _ in range(3):
            self.ask(governor)
        self.readings.update(ram_free_gb=2.0, commit_free_gb=1.0)
        self.ask(governor)
        self.assertEqual(([layers for _, layers in client.sent], client.unloads), ([24] * 4, 0))


class SecretsInCode(unittest.TestCase):
    """N2, M1 and the slow expression."""
    LEAKS = ["password: str = 'Zq9!xx'", 'self.password: Optional[str] = "Zq9!xx"', 'token := "Zq9!xx"',
             "'password' => 'Zq9!xx'", 'if token == "Zq9!xx":', 'PASSWORD="correct horse Zq9!xx"', "DB_PASS=Zq9!xx",
             "Authorization: Basic dXNlcjpacTkheHg=", "password: hunterZq9", "tokens=ghx_Zq9!xx"]
    ORDINARY = ["max_tokens: 4096", "TOKEN_LIMIT=5000", "prompt_tokens = 1200", "def f(token: str) -> None:",
                "secret=None", "Count tokens: use the tokenizer.", "access_key_rotation: monthly",
                "password = os.environ['PASSWORD']", "token = request.token", "api_key: ${API_KEY}",
                "a basic understanding of authentication", "bypass=1 skips the cache"]

    def test_values_are_removed_whole_and_refused(self):
        store = memory.Memory(":memory:")
        for text in self.LEAKS:
            with self.subTest(text=text):
                cleaned = teaching.redact(text)
                for piece in ("Zq9", "horse", "dXNlcjpacTkheHg", "hunter"):
                    self.assertNotIn(piece, cleaned, cleaned)
                with self.assertRaisesRegex(ValueError, "secret"):
                    store.add("user", text)
        store.close()

    def test_counts_types_placeholders_and_references_stay(self):
        store = memory.Memory(":memory:")
        for text in self.ORDINARY:
            with self.subTest(text=text):
                self.assertEqual(teaching.redact(text), text)
                store.add("user", text)
        store.close()

    def test_hostile_input_stays_fast(self):
        for text in ("-eyJ" * 50000, "a" * 200000, "password" * 25000, "x_pass=" * 28000, "-----BEGIN " * 18000,
                     "a.b-c_" * 33000 + "@"):
            with self.subTest(text=text[:12]):
                started = time.perf_counter()
                teaching.redact(text)
                self.assertLess(time.perf_counter() - started, 3.0)


class Churn(unittest.TestCase):
    """M2."""

    def test_a_refusal_that_does_not_repeat_is_not_an_unreadable_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "sub").mkdir()
            real = os.walk

            def walk(top, *args, onerror=None, **kwargs):
                error = PermissionError(13, "delete pending", str(Path(tmp, "sub")))
                onerror(error)
                return real(top, *args, onerror=onerror, **kwargs)

            with mock.patch("os.walk", walk):
                self.assertFalse(size_of(tmp)[1])


class OldRecords(unittest.TestCase):
    """M3."""

    def test_an_old_run_can_still_be_shown(self):
        journal = Journal(":memory:")
        store = RunStore(journal.db)
        store.save({"id": "a", "status": "done", "phase": "done", "outcome": "failed", "tasks": [], "attempts": [],
                    "integrity": [], "budget": 1, "steps_used": 1, "inflight": None,
                    "contract": {"request": "x", "mods": [], "allow_write": False, "allow_delete": False, "only": [],
                                 "protect": [], "mode": "standard", "checks": [], "review": False,
                                 "rollback_on_failure": False, "commands": "", "sandbox": None, "apply": "verified"}})
        self.assertEqual(store.describe("a")["decisions"], [])
        journal.close()


if __name__ == "__main__":
    unittest.main()
