"""
test_stopwatch.py

Comprehensive unit test suite for stopwatch_logic.py covering state transitions,
lap calculations, time formatting, and edge cases using unittest.
"""

import unittest
import time
from stopwatch_logic import Stopwatch, format_elapsed


class TestFormatElapsed(unittest.TestCase):
    """Test suite for format_elapsed utility function."""

    def test_format_zero(self):
        self.assertEqual(format_elapsed(0), "00:00:00.00")

    def test_format_centiseconds(self):
        self.assertEqual(format_elapsed(50), "00:00:00.05")
        self.assertEqual(format_elapsed(990), "00:00:00.99")

    def test_format_seconds_minutes_hours(self):
        # 1 hour, 23 minutes, 45 seconds, 67 centiseconds (670 ms)
        ms = (1 * 3600 + 23 * 60 + 45) * 1000 + 670
        self.assertEqual(format_elapsed(ms), "01:23:45.67")

    def test_format_negative_raises_value_error(self):
        with self.assertRaises(ValueError):
            format_elapsed(-1)


class TestStopwatchLogic(unittest.TestCase):
    """Test suite for Stopwatch class state transitions, timekeeping, and laps."""

    def setUp(self):
        self.stopwatch = Stopwatch()

    def test_initial_state(self):
        self.assertEqual(self.stopwatch.state, 'stopped')
        self.assertEqual(self.stopwatch.elapsed_ms, 0)
        self.assertEqual(self.stopwatch.laps, [])

    def test_start_transition(self):
        self.stopwatch.start()
        self.assertEqual(self.stopwatch.state, 'running')

    def test_start_while_running_raises_value_error(self):
        self.stopwatch.start()
        with self.assertRaises(ValueError):
            self.stopwatch.start()

    def test_pause_transition(self):
        self.stopwatch.start()
        time.sleep(0.05)
        self.stopwatch.pause()
        self.assertEqual(self.stopwatch.state, 'paused')
        self.assertGreater(self.stopwatch.elapsed_ms, 0)

    def test_pause_while_not_running_raises_value_error(self):
        # Paused when stopped
        with self.assertRaises(ValueError):
            self.stopwatch.pause()

        # Paused when already paused
        self.stopwatch.start()
        self.stopwatch.pause()
        with self.assertRaises(ValueError):
            self.stopwatch.pause()

    def test_resume_and_accumulate(self):
        self.stopwatch.start()
        time.sleep(0.05)
        self.stopwatch.pause()
        first_paused_ms = self.stopwatch.elapsed_ms

        self.stopwatch.start()  # resume
        self.assertEqual(self.stopwatch.state, 'running')
        time.sleep(0.05)
        self.stopwatch.pause()
        self.assertGreater(self.stopwatch.elapsed_ms, first_paused_ms)

    def test_reset_from_any_state(self):
        # Reset from stopped
        self.stopwatch.reset()
        self.assertEqual(self.stopwatch.state, 'stopped')
        self.assertEqual(self.stopwatch.elapsed_ms, 0)

        # Reset from running
        self.stopwatch.start()
        time.sleep(0.02)
        self.stopwatch.reset()
        self.assertEqual(self.stopwatch.state, 'stopped')
        self.assertEqual(self.stopwatch.elapsed_ms, 0)
        self.assertEqual(self.stopwatch.laps, [])

        # Reset from paused
        self.stopwatch.start()
        self.stopwatch.pause()
        self.stopwatch.reset()
        self.assertEqual(self.stopwatch.state, 'stopped')
        self.assertEqual(self.stopwatch.elapsed_ms, 0)

    def test_lap_recording(self):
        self.stopwatch.start()
        time.sleep(0.05)
        lap1 = self.stopwatch.lap()
        self.assertEqual(lap1['lap_number'], 1)
        self.assertGreater(lap1['split_ms'], 0)
        self.assertEqual(lap1['total_ms'], lap1['split_ms'])
        self.assertEqual(len(self.stopwatch.laps), 1)

        time.sleep(0.05)
        lap2 = self.stopwatch.lap()
        self.assertEqual(lap2['lap_number'], 2)
        self.assertGreater(lap2['split_ms'], 0)
        self.assertGreater(lap2['total_ms'], lap1['total_ms'])
        self.assertEqual(len(self.stopwatch.laps), 2)

    def test_lap_while_not_running_raises_value_error(self):
        with self.assertRaises(ValueError):
            self.stopwatch.lap()

        self.stopwatch.start()
        self.stopwatch.pause()
        with self.assertRaises(ValueError):
            self.stopwatch.lap()


if __name__ == '__main__':
    unittest.main()
