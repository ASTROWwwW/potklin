import sys
import time
import unittest
from potklin import watchdog
from potklin.pdh import Counters
from potklin.watchdog import ResourceSuspend, Thresholds, Watchdog, classify

FINE = {"ram_free_gb": 30.0, "commit_free_gb": 20.0, "vram_used_mb": 9000, "vram_total_mb": 16303, "pages_input_s": 3}
LOW = {**FINE, "commit_free_gb": 4.0}
DIRE = {**FINE, "commit_free_gb": 0.1}


class Levels(unittest.TestCase):
    def test_each_reading_is_graded_with_its_reason(self):
        limits = Thresholds()
        self.assertEqual(classify(FINE, limits), ("ok", []))
        self.assertEqual(classify(LOW, limits)[0], "pressure")
        self.assertEqual(classify(DIRE, limits)[0], "critical")
        self.assertEqual(classify({**FINE, "ram_free_gb": 1.0}, limits)[0], "critical")
        self.assertEqual(classify({**FINE, "vram_used_mb": 16200}, limits)[0], "pressure")
        self.assertEqual(classify({**FINE, "pages_input_s": 20000}, limits)[0], "pressure")
        self.assertEqual(classify({}, limits), ("ok", []))
        with self.assertRaises(ValueError):
            Thresholds(commit_free_gb=(1.0, 5.0))

    def watch(self, *readings, **options):
        dog = Watchdog(sample=lambda: {}, **options)
        return dog, [dog.observe(r) for r in readings]

    def test_one_spike_changes_nothing_and_two_do(self):
        _, levels = self.watch(FINE, DIRE, FINE, DIRE, DIRE)
        self.assertEqual(levels, ["ok", "ok", "ok", "ok", "critical"])

    def test_recovery_needs_several_good_readings(self):
        dog, levels = self.watch(DIRE, DIRE, FINE, FINE, DIRE, FINE, FINE, FINE)
        self.assertEqual(levels[-4:], ["critical", "critical", "critical", "ok"])
        self.assertEqual([e["level"] for e in dog.events], ["critical", "ok"])
        self.assertEqual(dog.summary()["extremes"]["commit_free_gb"], 0.1)

    def test_pressure_then_critical(self):
        _, levels = self.watch(LOW, LOW, DIRE, DIRE)
        self.assertEqual(levels, ["ok", "pressure", "pressure", "critical"])


class Gate(unittest.TestCase):
    def critical_dog(self, later):
        readings = [DIRE, DIRE, *later]
        dog = Watchdog(sample=lambda: readings.pop(0) if len(readings) > 1 else readings[0])
        dog.observe()
        dog.observe()
        return dog

    def test_it_passes_when_all_is_well(self):
        Watchdog(sample=lambda: FINE).gate(wait=0)

    def test_it_relieves_then_waits_for_recovery(self):
        dog, freed = self.critical_dog([FINE]), []
        dog.gate(lambda: freed.append(True), wait=5, pause=lambda: None)
        self.assertEqual((freed, dog.level), ([True], "ok"))

    def test_it_suspends_when_nothing_improves(self):
        dog = self.critical_dog([DIRE])
        with self.assertRaisesRegex(ResourceSuspend, "commit_free_gb 0.1"):
            dog.gate(wait=0.05, pause=lambda: time.sleep(0.01))

    def test_the_thread_samples_continuously_and_stops(self):
        seen = []
        dog = Watchdog(interval=0.02, sample=lambda: seen.append(1) or DIRE).start()
        wait_for(lambda: len(seen) > 3)
        dog.stop()
        count = len(seen)
        time.sleep(0.1)
        self.assertGreater(count, 3)
        self.assertEqual(len(seen), count)
        self.assertIsNotNone(dog.critical())

    def test_a_failing_sensor_does_not_kill_the_watch(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 2:
                raise OSError("sensor")
            return FINE

        dog = Watchdog(interval=0.01, sample=flaky).start()
        wait_for(lambda: len(calls) > 3)
        dog.stop()
        self.assertGreater(len(calls), 3)


def wait_for(condition, seconds=10.0):
    """A busy CI machine schedules threads late: wait for the fact, not for a fixed time."""
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)


@unittest.skipUnless(sys.platform == "win32", "Windows performance counters")
class WindowsCounters(unittest.TestCase):
    def test_english_counter_names_work_here(self):
        counters = Counters()
        try:
            time.sleep(1.1)
            values = counters.read()
        finally:
            counters.close()
        self.assertIn("pages_input_s", values)
        self.assertTrue(all(v >= 0 for v in values.values()), values)


if __name__ == "__main__":
    unittest.main()
