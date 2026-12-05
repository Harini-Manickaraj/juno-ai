# Architecture Specification: Precision Stopwatch Web App & Python Logic

## 1. Exact File Layout at Workspace Root
- `stopwatch_logic.py` — Pure Python backend module containing the `Stopwatch` class and `format_elapsed()` utility.
- `test_stopwatch.py` — Python unit test suite utilizing Python's built-in `unittest` module.
- `index.html` — Self-contained single-file web application embedding dark-themed CSS styling, HTML markup, and vanilla JavaScript for drift-free timing, keyboard shortcuts, and lap analysis.

---

## 2. Data Models & Function/Class Signatures

### A. Python Module (`stopwatch_logic.py`)

```python
class Stopwatch:
    """
    Manages precision stopwatch state, time accumulation, and lap recording.
    States: 'stopped', 'running', 'paused'
    """
    def __init__(self) -> None:
        self.state: str = 'stopped'  # 'stopped' | 'running' | 'paused'
        self.elapsed_ms: int = 0
        self._start_timestamp: float = 0.0
        self.laps: list[dict] = []  # List of dicts: {'lap_number': int, 'split_ms': int, 'total_ms': int}
        self._last_lap_total_ms: int = 0

    def start(self) -> None:
        """
        Starts or resumes the stopwatch.
        Transitions from 'stopped' or 'paused' to 'running'.
        Raises ValueError if already 'running'.
        """
        pass

    def pause(self) -> None:
        """
        Pauses the stopwatch, accumulating elapsed time.
        Transitions from 'running' to 'paused'.
        Raises ValueError if not running.
        """
        pass

    def reset(self) -> None:
        """
        Resets the stopwatch to initial 'stopped' state with 0 elapsed time and cleared laps.
        """
        pass

    def lap(self) -> dict:
        """
        Records a lap split.
        Raises ValueError if not running.
        Returns the recorded lap dictionary: {'lap_number': int, 'split_ms': int, 'total_ms': int}.
        """
        pass

    def get_elapsed_ms(self) -> int:
        """
        Returns total elapsed milliseconds. If running, includes current delta from start timestamp.
        """
        pass


def format_elapsed(ms: int) -> str:
    """
    Formats milliseconds into HH:MM:SS.cs (centiseconds / 10ms intervals).
    Example: 366155 -> "00:06:06.15" (or standard formatting: HH:MM:SS.cc)
    Raises ValueError if ms < 0.
    """
    pass
```

### B. Python Unit Tests (`test_stopwatch.py`)
- `TestStopwatch`: Test case inheriting from `unittest.TestCase`.
  - `test_initial_state`: Verifies initial state ('stopped', 0 elapsed, empty laps).
  - `test_start_and_pause`: Verifies state transitions and elapsed accumulation.
  - `test_resume`: Verifies pausing and resuming correctly continues timing without resetting.
  - `test_reset`: Verifies resetting clears elapsed time, state, and laps.
  - `test_lap_recording`: Verifies split and total times for multiple laps.
  - `test_invalid_state_transitions`: Verifies `ValueError` when starting while running, pausing while stopped, or lapping while paused/stopped.
  - `test_format_elapsed`: Verifies millisecond formatting across various time scales (seconds, minutes, hours, centiseconds) and negative input error handling.

---

### C. Web Frontend (`index.html`)

Embedded JavaScript architecture mirroring the Python logic with high-precision browser timing:
- **State Object / Variables**:
  - `state`: `'stopped'` | `'running'` | `'paused'`
  - `elapsedMs`: integer milliseconds
  - `startTime`: `performance.now()` reference
  - `laps`: array of lap objects `{ lapNumber, splitMs, totalMs }`
  - `rafId`: `requestAnimationFrame` handle
- **Core Functions**:
  - `updateTimer()`: Calculates delta via `performance.now()`, updates DOM timer element (`HH:MM:SS.cs`), and schedules next frame via `requestAnimationFrame`.
  - `formatTime(ms)`: Formats milliseconds into `HH:MM:SS.cs` string with tabular numerals (`font-variant-numeric: tabular-nums`).
  - `startStopwatch()`, `pauseStopwatch()`, `resumeStopwatch()`, `lapStopwatch()`, `resetStopwatch()`: State handlers updating UI button disabled states.
  - `renderLaps()`: Renders lap table rows and applies `.fastest` (green) and `.slowest` (red) CSS classes when `laps.length >= 2`.
  - Event Listeners: Click handlers for buttons and `keydown` listener for shortcuts (`Space`, `L`, `R`).

---

## 3. Error Handling Strategy
- **Python Backend**:
  - `ValueError` raised for invalid state transitions (e.g., lapping while paused/stopped, starting while running).
  - `ValueError` raised for negative millisecond inputs in `format_elapsed()`.
- **Web Frontend**:
  - Guard clauses in UI action functions (`if (state === 'running')`, etc.).
  - Button disabled attributes synchronized dynamically on every state change (`disabled` boolean property).
  - Keyboard shortcuts check active element context (e.g., avoiding triggering shortcuts inside text inputs if any exist) and only trigger if the action is valid in the current state.
