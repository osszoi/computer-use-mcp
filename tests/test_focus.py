"""Focus policy logic.

The live behaviour is proven by cu/focustest.py, which needs a real X server and
a real terminal. These cover the parts that decide whether input is allowed.
"""

import os
import unittest

from cu.focus import FocusError, FocusPolicy, ancestor_pids


class TestAncestry(unittest.TestCase):
    def test_starts_at_self_and_reaches_init(self):
        chain = ancestor_pids()
        self.assertEqual(chain[0], os.getpid())
        self.assertEqual(chain[-1], 1)

    def test_is_ordered_child_to_parent(self):
        chain = ancestor_pids()
        self.assertGreater(len(chain), 2)
        self.assertEqual(len(chain), len(set(chain)), "a pid appeared twice")

    def test_bounded_even_if_the_tree_is_pathological(self):
        self.assertLessEqual(len(ancestor_pids(limit=3)), 3)


class TestDenial(unittest.TestCase):
    def setUp(self):
        self.policy = FocusPolicy()

    def test_our_own_process_tree_is_denied(self):
        for pid in list(self.policy.ancestors)[:5]:
            with self.subTest(pid=pid):
                self.assertTrue(self.policy._is_own(pid, 0x1234))

    def test_an_unrelated_pid_is_allowed(self):
        stranger = max(self.policy.ancestors) + 999_999
        self.assertFalse(self.policy._is_own(stranger, 0x1234))

    def test_explicit_window_denial(self):
        p = FocusPolicy(extra_wids=[0xDEAD])
        self.assertTrue(p._is_own(None, 0xDEAD))
        self.assertFalse(p._is_own(None, 0xBEEF))

    def test_explicit_pid_denial(self):
        p = FocusPolicy(extra_pids=[424242])
        self.assertTrue(p._is_own(424242, 0x1))

    def test_a_window_with_no_pid_is_not_denied_by_accident(self):
        # Windows without _NET_WM_PID must not be treated as ours; that would
        # deny half the desktop.
        self.assertFalse(self.policy._is_own(None, 0x1234))

    def test_no_focused_window_is_refused(self):
        with self.assertRaises(FocusError):
            self.policy.check(wid=None)


class TestKeyboardAndPointerAreSeparateGates(unittest.TestCase):
    """Keystrokes follow focus; clicks follow the pointer.

    A focus-only denylist would let a click through to a window we would refuse
    to type into, so the two gates are deliberately distinct.
    """

    def test_policy_exposes_both_gates(self):
        self.assertTrue(hasattr(self.policy_cls, "check"))
        self.assertTrue(hasattr(self.policy_cls, "check_point"))

    policy_cls = FocusPolicy

    def test_session_gates_are_wired(self):
        import inspect

        from cu import session

        for method, gate in (
            ("click", "_gate_point"),
            ("scroll", "_gate_point"),
            ("drag", "_gate_point"),
        ):
            with self.subTest(method=method):
                src = inspect.getsource(getattr(session.DriverSession, method))
                self.assertIn(gate, src)

    def test_movement_and_capture_are_not_gated(self):
        # Moving the cursor is observation, not input; gating it would break the
        # verify loop and the round-trip test.
        import inspect

        from cu import session

        src = inspect.getsource(session.DriverSession.move_to)
        self.assertNotIn("_gate", src)


if __name__ == "__main__":
    unittest.main()
