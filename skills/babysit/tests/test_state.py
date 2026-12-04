"""Unit tests for the persisted tick counter and the hard limit."""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..", "scripts")))

from babysit_ctl import state  # noqa: E402

T0 = 1_800_000_000.0


class AdvanceTest(unittest.TestCase):
    def test_first_tick_starts_a_session(self):
        self.assertEqual(state.advance(None, T0),
                         {"schema": state.SCHEMA, "session_started_at": T0, "tick": 1, "last_tick_at": T0,
                          "ended": None, "new_session": "first"})

    def test_ticks_count_up_from_the_saved_state(self):
        s = state.advance(None, T0)
        for n in range(2, 6):
            s = state.advance(s, T0 + n * 300)
            self.assertEqual(s["tick"], n)
            self.assertEqual(s["session_started_at"], T0)

    def test_reset_starts_over(self):
        s = state.advance({"schema": state.SCHEMA, "session_started_at": T0, "tick": 30}, T0 + 9999, reset=True)
        self.assertEqual((s["tick"], s["session_started_at"], s["new_session"]), (1, T0 + 9999, "reset"))

    def test_gap_of_more_than_15_minutes_starts_a_new_session(self):
        prev = {"session_started_at": T0, "tick": 5, "last_tick_at": T0 + 20 * 60, "ended": None}
        self.assertEqual(state.advance(prev, T0 + 35 * 60)["tick"], 6)
        s = state.advance(prev, T0 + 35 * 60 + 1)
        self.assertEqual((s["tick"], s["new_session"], s["session_started_at"]), (1, "gap", T0 + 35 * 60 + 1))

    def test_stale_state_from_an_earlier_build_starts_fresh(self):
        prev = {"session_started_at": T0 - 3 * 86400, "tick": 20, "last_tick_at": T0 - 3 * 86400 + 6000}
        s = state.advance(prev, T0)
        self.assertEqual((s["tick"], s["new_session"]), (1, "gap"))
        self.assertFalse(state.limit_reached(s, T0))

    def test_tick_after_an_auto_stop_starts_fresh(self):
        for reason in state.END_REASONS:
            prev = {"session_started_at": T0, "tick": 24, "last_tick_at": T0 + 60, "ended": reason}
            s = state.advance(prev, T0 + 120)
            self.assertEqual((s["tick"], s["new_session"]), (1, "ended"))

    def test_forty_ticks_over_200_minutes_hit_the_guard_once_per_session(self):
        prev, stops = None, []
        for i in range(40):
            now = T0 + i * 5 * 60
            s = state.advance(prev, now)
            if state.limit_reached(s, now):
                stops.append((i, s["tick"]))
                s["ended"] = "hard_limit"
            prev = s
        # Tick 24 of the first session is at minute 115; the next tick starts session 2.
        self.assertEqual(stops, [(23, 24)])
        self.assertEqual(prev["tick"], 16)
        self.assertEqual(prev["session_started_at"], T0 + 24 * 5 * 60)


class HardLimitTest(unittest.TestCase):
    def test_limit_values(self):
        self.assertEqual((state.MAX_TICKS, state.MAX_MINUTES), (24, 120))

    def test_tick_24_is_the_last(self):
        self.assertFalse(state.limit_reached({"tick": 23, "session_started_at": T0}, T0 + 60))
        self.assertTrue(state.limit_reached({"tick": 24, "session_started_at": T0}, T0 + 60))
        self.assertTrue(state.limit_reached({"tick": 31, "session_started_at": T0}, T0 + 60))

    def test_two_hours_is_the_limit_even_with_fewer_ticks(self):
        self.assertFalse(state.limit_reached({"tick": 3, "session_started_at": T0}, T0 + 119 * 60))
        self.assertTrue(state.limit_reached({"tick": 3, "session_started_at": T0}, T0 + 120 * 60))


class PersistenceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, state.STATE_FILE)

    def write(self, text):
        with open(self.path, "w") as handle:
            handle.write(text)

    def test_missing_file_means_no_session(self):
        self.assertIsNone(state.load(self.path))

    def test_round_trip_leaves_no_tmp(self):
        s = state.advance(None, T0)
        state.save(self.path, s)
        self.assertEqual(state.load(self.path), s)
        self.assertEqual(os.listdir(self.dir), [state.STATE_FILE])

    def test_lock_is_exclusive(self):
        import fcntl
        with state.tick_lock(self.dir):
            fd = os.open(os.path.join(self.dir, state.LOCK_FILE), os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        fd = os.open(os.path.join(self.dir, state.LOCK_FILE), os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(fd)

    def test_corrupt_or_foreign_files_are_errors(self):
        for text in ("{not json", "[]", json.dumps({"tick": 3}),
                     json.dumps({"schema": state.SCHEMA, "tick": 0, "session_started_at": T0}),
                     json.dumps({"schema": state.SCHEMA, "tick": True, "session_started_at": T0}),
                     json.dumps({"schema": state.SCHEMA, "tick": 2, "session_started_at": "x"}),
                     json.dumps({"schema": state.SCHEMA, "tick": 2, "session_started_at": T0}),
                     json.dumps({"schema": state.SCHEMA, "tick": 2, "session_started_at": T0,
                                 "last_tick_at": T0, "ended": "bored"})):
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaises(state.StateError) as ctx:
                    state.load(self.path)
                self.assertIn("--reset", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
