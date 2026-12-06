# Product Requirements Specification: Precision Stopwatch Web App & Python Logic

## 1. Problem Summary & Goals
The goal is to build a sleek, dark-themed **Precision Stopwatch Web App** delivered via a self-contained `index.html` (with embedded CSS and JavaScript) for high-performance browser preview, accompanied by a robust Python backend/logic module (`stopwatch_logic.py`) and a comprehensive unit test suite (`test_stopwatch.py`).

### Key Goals:
- **Drift-Free Timing**: Accurate timekeeping using `performance.now()` delta tracking in JavaScript and precise millisecond handling in Python.
- **Sleek Dark Theme UI**: Responsive, modern dark aesthetic with tabular numbers, dynamic button states, keyboard shortcuts, and highlighted fastest/slowest lap analysis.
- **Robust Python Architecture**: Pure-Python `Stopwatch` class managing exact elapsed time, state transitions (stopped, running, paused), laps, splits, and formatting with 100% test coverage.

---

## 2. Functional Requirements

### Python Logic (`stopwatch_logic.py`)
- **FR-1**: Implement a `Stopwatch` class supporting state attributes: `state` (`'stopped'`, `'running'`, `'paused'`), `elapsed_ms` (integer milliseconds), `start_time` (reference timestamp), and `laps` (list of dictionaries/tuples containing lap number, split time, and total time).
- **FR-2**: `Stopwatch.start()`: Transitions state from `'stopped'` or `'paused'` to `'running'`. If starting from stopped, resets elapsed time to `0` and clears laps unless resumed. Records reference start time. Raises ValueError if called while already `'running'`.
- **FR-3**: `Stopwatch.pause()`: Transitions state from `'running'` to `'paused'`, accumulating elapsed time. Raises ValueError if called when not `'running'`.
- **FR-4**: `Stopwatch.reset()`: Resets stopwatch state to `'stopped'`, clears elapsed time (`0`), and clears all recorded laps.
- **FR-5**: `Stopwatch.lap()`: Records a lap while `'running'`, calculating split time (time since last lap or start) and total elapsed time. Appends the lap record to `laps`. Raises ValueError if called when not `'running'`.
- **FR-6**: `Stopwatch.format_elapsed(ms)`: Static/utility method that converts integer milliseconds into a formatted string `"HH:MM:SS.ms"` (where `ms` is centiseconds/two digits, e.g., `00:03:45.12`).

### Web UI (`index.html`)
- **FR-7**: Single self-contained HTML file featuring an embedded dark-themed CSS styling framework and vanilla JavaScript application logic.
- **FR-8**: Large digital timer display utilizing monospace / tabular numbers showing `HH:MM:SS.ms` updating smoothly at ~10ms intervals using `performance.now()` delta tracking.
- **FR-9**: Control buttons: **Start**, **Pause/Resume**, **Lap**, and **Reset** with dynamic reactive disabled states (e.g., Lap disabled when not running; Reset disabled while actively running).
- **FR-10**: Keyboard shortcut listeners: `Space` for Start/Pause/Resume, `L` for Lap, and `R` for Reset (when valid).
- **FR-11**: Scrollable Lap History table displaying Lap #, Split Time, and Total Time, with automatic conditional styling highlighting the fastest lap in green and slowest lap in red (active when 2+ laps exist).

---

## 3. Edge Cases & Validation Rules

- **EC-1 (FR-2, FR-5)**: Attempting to call `lap()` or `pause()` when the stopwatch is not in the `'running'` state must raise a `ValueError`.
- **EC-2 (FR-2)**: Calling `start()` while already `'running'` must raise a `ValueError` or safely no-op without corrupting elapsed time.
- **EC-3 (FR-6)**: Handling negative millisecond inputs in `format_elapsed()` by clamping to `0` or raising a `ValueError`.
- **EC-4 (FR-8, FR-9)**: In the web UI, preventing UI button spam or rapid double-triggering of keyboard shortcuts using debounce or direct state checks matching valid button disabled states.
- **EC-5 (FR-11)**: When fewer than 2 laps exist in the lap history table, fastest/slowest highlighting must not be applied. When multiple laps share identical split times, standard fallback styling applies without erratic toggling.

---

## 4. Acceptance Criteria

- **AC-1**: `stopwatch_logic.py` passes all unit tests in `test_stopwatch.py` covering start, pause, resume, reset, lap recording, split calculations, and `format_elapsed()` formatting.
- **AC-2**: `index.html` loads cleanly in any modern browser without external CDN dependencies (or graceful standard fallbacks), rendering a polished dark theme with working timer updates.
- **AC-3**: UI buttons and keyboard shortcuts (`Space`, `L`, `R`) correctly trigger the expected state transitions and respect disabled constraints.
- **AC-4**: Lap history correctly computes and highlights the fastest (green) and slowest (red) laps as soon as 2 or more laps are recorded.
