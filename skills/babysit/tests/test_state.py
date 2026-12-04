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
                         {"schema": state.SCHEMA, "session_started_at": T0, "tick": 1, "last_tick_at": T0})

    def test_ticks_count_up_from_the_saved_state(self):
        s = state.advance(None, T0)
        for n in range(2, 6):
            s = state.advance(s, T0 + n * 300)
            self.assertEqual(s["tick"], n)
            self.assertEqual(s["session_started_at"], T0)

    def test_reset_starts_over(self):
        s = state.advance({"schema": state.SCHEMA, "session_started_at": T0, "tick": 30}, T0 + 9999, reset=True)
        self.assertEqual((s["tick"], s["session_started_at"]), (1, T0 + 9999))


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

    def test_corrupt_or_foreign_files_are_errors(self):
        for text in ("{not json", "[]", json.dumps({"tick": 3}),
                     json.dumps({"schema": state.SCHEMA, "tick": 0, "session_started_at": T0}),
                     json.dumps({"schema": state.SCHEMA, "tick": True, "session_started_at": T0}),
                     json.dumps({"schema": state.SCHEMA, "tick": 2, "session_started_at": "x"})):
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaises(state.StateError) as ctx:
                    state.load(self.path)
                self.assertIn("--reset", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
