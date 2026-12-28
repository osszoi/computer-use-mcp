"""Guard logic that needs neither X nor a device.

The live behaviour -- mid-drag abort, kernel button state, the touch watcher --
is proven by cu/guardtest.py.
"""

import time
import unittest

from cu.guard import (
    OPTIONAL_PATTERNS,
    SECRET_PATTERNS,
    AbortError,
    AbortLatch,
    GuardError,
    RateLimiter,
    SecretScanner,
)


class FakeClock:
    """Deterministic time, so latch tests never race a loaded machine."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestAbortLatch(unittest.TestCase):
    def test_clean_latch_allows(self):
        AbortLatch().check()

    def test_trip_blocks(self):
        latch = AbortLatch(quiet_period=10)
        latch.trip("test")
        with self.assertRaises(AbortError):
            latch.check()

    def test_unwinding_bypasses(self):
        # Cleanup must get through, or a mid-drag abort cannot release its own
        # button and it stays down until the process dies.
        latch = AbortLatch(quiet_period=10)
        latch.trip("test")
        with latch.unwinding():
            latch.check()

    def test_unwinding_is_reentrant_and_restores(self):
        latch = AbortLatch(quiet_period=10)
        latch.trip("test")
        with latch.unwinding():
            with latch.unwinding():
                latch.check()
            latch.check()
        with self.assertRaises(AbortError):
            latch.check()

    def test_auto_clears_after_quiet_period(self):
        clock = FakeClock()
        latch = AbortLatch(quiet_period=3.0, hard_after=99, clock=clock)
        latch.trip("test")
        with self.assertRaises(AbortError):
            latch.check()
        clock.advance(2.9)
        with self.assertRaises(AbortError):
            latch.check()
        clock.advance(0.2)
        latch.check()

    def test_touching_again_extends_the_block(self):
        clock = FakeClock()
        latch = AbortLatch(quiet_period=3.0, hard_after=99, clock=clock)
        latch.trip("test")
        clock.advance(2.9)
        latch.touch()
        clock.advance(2.9)
        with self.assertRaises(AbortError):
            latch.check()
        clock.advance(0.2)
        latch.check()

    def test_hard_latch_cannot_be_waited_out(self):
        clock = FakeClock()
        latch = AbortLatch(quiet_period=1.0, hard_after=2, clock=clock)
        for _ in range(2):
            latch.trip("again")
            clock.advance(2.0)
            try:
                latch.check()
            except AbortError:
                pass
        clock.advance(3600.0)
        with self.assertRaises(AbortError):
            latch.check()

    def test_resume_clears_everything(self):
        latch = AbortLatch(quiet_period=100, hard_after=1)
        latch.trip("test")
        latch.resume()
        latch.check()
        self.assertFalse(latch.latched)

    def test_carries_on_after_any_number_of_touches(self):
        clock = FakeClock()
        latch = AbortLatch(quiet_period=1.0, hard_after=2, clock=clock, carry_on=True)
        for _ in range(9):
            latch.trip("mouse")
            with self.assertRaises(AbortError) as ctx:
                latch.check()
            self.assertIn("go on", str(ctx.exception))
            self.assertNotIn("ask the user", str(ctx.exception))
            clock.advance(1.1)
            latch.wait_for_quiet()
            latch.check()

    def test_carrying_on_waits_until_they_are_still(self):
        latch = AbortLatch(quiet_period=0.3, carry_on=True)
        latch.trip("mouse")
        start = time.monotonic()
        latch.wait_for_quiet()
        self.assertGreaterEqual(time.monotonic() - start, 0.28)
        latch.check()
        latch.trip("mouse")
        with self.assertRaises(AbortError):
            latch.wait_for_quiet(at_most=0.05)
            latch.check()

    def test_never_carries_on_unless_told(self):
        clock = FakeClock()
        latch = AbortLatch(quiet_period=1.0, clock=clock, carry_on=False)
        latch.trip("mouse")
        latch.wait_for_quiet()
        with self.assertRaises(AbortError):
            latch.check()

    def test_refusal_tells_the_model_not_to_retry(self):
        latch = AbortLatch(quiet_period=10)
        latch.trip("physical input")
        with self.assertRaises(AbortError) as ctx:
            latch.check()
        self.assertIn("retry", str(ctx.exception).lower())


class TestRateLimiter(unittest.TestCase):
    def test_allows_up_to_the_cap(self):
        rl = RateLimiter(per_minute=3, blind_streak=1000)
        for _ in range(3):
            rl.check()
        with self.assertRaises(GuardError):
            rl.check()

    def test_blind_streak_forces_a_capture(self):
        rl = RateLimiter(per_minute=1000, blind_streak=2)
        rl.check()
        rl.check()
        with self.assertRaises(GuardError):
            rl.check()
        rl.note_capture()
        rl.check()

    def test_blind_streak_fires_before_rate_when_lower(self):
        rl = RateLimiter(per_minute=100, blind_streak=2)
        rl.check()
        rl.check()
        with self.assertRaises(GuardError) as ctx:
            rl.check()
        self.assertIn("without looking", str(ctx.exception))

    def test_status_reports_both_counters(self):
        rl = RateLimiter(per_minute=10, blind_streak=5)
        rl.check()
        st = rl.status()
        self.assertEqual(st["actions_last_minute"], 1)
        self.assertEqual(st["actions_since_capture"], 1)


class TestSecretScanner(unittest.TestCase):
    def setUp(self):
        self.sc = SecretScanner()

    def test_catches_known_credential_shapes(self):
        cases = [
            "sk-ant-api03-" + "x" * 40,
            "ghp_" + "a" * 36,
            "github_pat_" + "b" * 30,
            "AKIAIOSFODNN7EXAMPLE",
            "AIza" + "c" * 35,
            "xoxb-123456789012-abcdefghijkl",
            "sk_live_" + "d" * 24,
            "-----BEGIN OPENSSH PRIVATE KEY-----",
        ]
        for text in cases:
            with self.subTest(text=text[:20]):
                self.assertTrue(self.sc.scan(text), f"missed {text[:20]}")

    def test_ignores_ordinary_developer_text(self):
        # These fire on a real keyboard every day; a false positive here is
        # worse than a miss, because the user stops trusting the guard.
        cases = [
            "git checkout 3f2a1b9c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f90",
            "SELECT * FROM users WHERE id = 42;",
            "docker run -it --rm ubuntu:24.04 bash",
            "https://github.com/anthropics/claude-code/pull/1234",
            "export PATH=/usr/local/bin:$PATH",
            "def type_text(self, text, wpm=None): ...",
            "the quick brown fox jumps over the lazy dog",
        ]
        for text in cases:
            with self.subTest(text=text[:30]):
                self.assertEqual(self.sc.scan(text), [], f"false positive on {text!r}")

    def test_entropy_patterns_are_off_by_default(self):
        # long_base64 and long_hex match git SHAs and checksums.
        self.assertNotIn("long_base64", self.sc.patterns)
        self.assertNotIn("long_hex", self.sc.patterns)
        self.assertIn("long_base64", OPTIONAL_PATTERNS)

    def test_can_be_narrowed_by_config(self):
        only = SecretScanner(enabled=["aws_access_key"])
        self.assertTrue(only.scan("AKIAIOSFODNN7EXAMPLE"))
        self.assertEqual(only.scan("ghp_" + "a" * 36), [])

    def test_check_raises_and_names_the_pattern(self):
        with self.assertRaises(GuardError) as ctx:
            self.sc.check("my key is sk-ant-api03-" + "z" * 40)
        self.assertIn("anthropic_key", str(ctx.exception))

    def test_every_default_pattern_compiles(self):
        self.assertTrue(set(SECRET_PATTERNS).issubset(set(self.sc.patterns)))


if __name__ == "__main__":
    unittest.main()
