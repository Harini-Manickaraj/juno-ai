"""
stopwatch_logic.py

Provides pure Python precision stopwatch logic, state management, lap tracking,
time formatting utilities, and Countdown mode support.
"""

import time
from typing import List, Dict, Any, Optional


def format_elapsed(ms: int) -> str:
    """
    Formats milliseconds into a high-precision string: "HH:MM:SS.cs"
    where cs represents centiseconds (hundredths of a second).
    
    Raises ValueError if ms is negative (EC-3).
    """
    if ms < 0:
        raise ValueError("Elapsed milliseconds cannot be negative.")
    
    total_centiseconds = ms // 10
    centiseconds = total_centiseconds % 100
    
    total_seconds = total_centiseconds // 100
    seconds = total_seconds % 60
    
    total_minutes = total_seconds // 60
    minutes = total_minutes % 60
    
    hours = total_minutes // 60
    
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


class Stopwatch:
    """
    Manages precision stopwatch state, time accumulation, lap recording,
    and Countdown timer mode support.
    States: 'stopped', 'running', 'paused'
    Modes: 'stopwatch', 'countdown'
    """
    def __init__(self, mode: str = 'stopwatch', countdown_target_ms: int = 0) -> None:
        self.state: str = 'stopped'  # 'stopped' | 'running' | 'paused'
        self.mode: str = mode        # 'stopwatch' | 'countdown'
        self.elapsed_ms: int = 0
        self.countdown_target_ms: int = countdown_target_ms
        self._start_timestamp: float = 0.0  # Monotonic timestamp in seconds when started/resumed
        self.laps: List[Dict[str, Any]] = []  # List of dicts: {'lap_number': int, 'split_ms': int, 'total_ms': int}
        self._last_lap_total_ms: int = 0

    def set_mode(self, mode: str, countdown_target_ms: Optional[int] = None) -> None:
        """
        Sets the mode ('stopwatch' or 'countdown') and optional target duration for countdown in ms.
        Resets stopwatch state and elapsed time when mode changes.
        """
        if mode not in ('stopwatch', 'countdown'):
            raise ValueError("Invalid mode. Must be 'stopwatch' or 'countdown'.")
        self.mode = mode
        if countdown_target_ms is not None:
            if countdown_target_ms < 0:
                raise ValueError("Countdown target cannot be negative.")
            self.countdown_target_ms = countdown_target_ms
        self.reset()

    def start(self) -> None:
        """
        Starts or resumes the stopwatch / countdown.
        Transitions from 'stopped' or 'paused' to 'running'.
        Raises ValueError if already 'running' (EC-2).
        In countdown mode, cannot start if target is 0 or if already at/past zero.
        """
        if self.state == 'running':
            raise ValueError("Stopwatch is already running.")
        
        if self.mode == 'countdown':
            if self.countdown_target_ms <= 0:
                raise ValueError("Countdown target must be greater than 0.")
            if self.elapsed_ms >= self.countdown_target_ms:
                raise ValueError("Countdown has already reached zero.")
        
        self.state = 'running'
        self._start_timestamp = time.monotonic()

    def pause(self) -> None:
        """
        Pauses the stopwatch, accumulating elapsed time.
        Transitions from 'running' to 'paused'.
        Raises ValueError if not running (EC-1).
        In countdown mode, automatically caps elapsed_ms at countdown_target_ms if reached.
        """
        if self.state != 'running':
            raise ValueError("Stopwatch is not running, cannot pause.")
        
        now = time.monotonic()
        delta_ms = int((now - self._start_timestamp) * 1000)
        new_elapsed = self.elapsed_ms + delta_ms
        
        if self.mode == 'countdown' and new_elapsed >= self.countdown_target_ms:
            self.elapsed_ms = self.countdown_target_ms
            self.state = 'stopped'  # or paused? If target reached, usually stopped or completed
        else:
            self.elapsed_ms = new_elapsed
            self.state = 'paused'

    def reset(self) -> None:
        """
        Resets the stopwatch to initial 'stopped' state with 0 elapsed time and cleared laps.
        Can be called from any state ('stopped', 'running', 'paused').
        """
        self.state = 'stopped'
        self.elapsed_ms = 0
        self._start_timestamp = 0.0
        self.laps = []
        self._last_lap_total_ms = 0

    def lap(self) -> Dict[str, Any]:
        """
        Records a lap while the stopwatch is running.
        Computes split time (duration since last lap or start) and total time.
        Raises ValueError if not running (EC-1).
        """
        if self.state != 'running':
            raise ValueError("Stopwatch must be running to record a lap.")
        
        current_total_ms = self.get_elapsed_ms()
        split_ms = current_total_ms - self._last_lap_total_ms
        
        lap_number = len(self.laps) + 1
        lap_entry = {
            'lap_number': lap_number,
            'split_ms': split_ms,
            'total_ms': current_total_ms
        }
        
        self.laps.append(lap_entry)
        self._last_lap_total_ms = current_total_ms
        return lap_entry

    def get_elapsed_ms(self) -> int:
        """
        Returns the current total elapsed milliseconds.
        If running, includes time elapsed since the last start/resume timestamp.
        In countdown mode, returns remaining time until target (or 0 if zero reached).
        """
        raw_elapsed = self.elapsed_ms
        if self.state == 'running':
            now = time.monotonic()
            delta_ms = int((now - self._start_timestamp) * 1000)
            raw_elapsed = self.elapsed_ms + delta_ms

        if self.mode == 'countdown':
            remaining = self.countdown_target_ms - raw_elapsed
            return max(0, remaining)
        
        return raw_elapsed

    def is_expired(self) -> bool:
        """
        Returns True if in countdown mode and the countdown target has been reached (0 remaining).
        """
        if self.mode != 'countdown':
            return False
        return self.get_elapsed_ms() == 0 and (self.state == 'stopped' or self._has_reached_zero())

    def _has_reached_zero(self) -> bool:
        raw_elapsed = self.elapsed_ms
        if self.state == 'running':
            now = time.monotonic()
            delta_ms = int((now - self._start_timestamp) * 1000)
            raw_elapsed = self.elapsed_ms + delta_ms
        return raw_elapsed >= self.countdown_target_ms and self.countdown_target_ms > 0
