# Precision Stopwatch & Countdown Web App

A high-performance, dark-themed **Precision Stopwatch and Countdown Timer Web Application** delivered via a self-contained single file (`index.html`), backed by a robust Python core logic module (`stopwatch_logic.py`) with 100% unit test coverage (`test_stopwatch.py`).

---

## Features & Functional Requirements

- **Dual Mode Operation**:
  - **Stopwatch Mode**: Drift-free elapsed timekeeping with high-precision split/lap recording.
  - **Countdown Timer Mode**: Configurable target minutes and seconds with automatic zero-reach alerts and Web Audio API chime.
- **Drift-Free Timing**: Built using `performance.now()` delta tracking in JavaScript and monotonic time precision in Python.
- **Lap History & CSV Export**:
  - Automatically records splits and total times.
  - Highlights fastest lap in **green** and slowest lap in **red** (active when 2+ laps exist).
  - **Export CSV** button enabling instant download of `laps.csv` containing Lap #, Split Time, and Total Time.
- **Keyboard Shortcuts**:
  - `Space`: Start / Pause / Resume
  - `L`: Record Lap
  - `R`: Reset Stopwatch / Countdown
- **Sleek Dark Theme UI**: Monospace / tabular numbers (`tabular-nums`), responsive CSS card layout, and smooth transitions.

---

## Architecture & Module Breakdown

- **`index.html`**: Self-contained frontend combining CSS styling, HTML5 markup, and vanilla JS application logic.
- **`stopwatch_logic.py`**: Pure Python core implementing the `Stopwatch` class and `format_elapsed(ms)` helper supporting countdown state management and zero-reach detection.
- **`test_stopwatch.py`**: Comprehensive `unittest` test suite covering state transitions, laps, time formatting, countdown targets, and edge cases.

---

## Installation & Running Tests

1. **Clone or navigate to the workspace root**.
2. **Run the automated Python test suite**:
   ```bash
   python3 -m unittest discover -v
   ```
   All unit tests will execute and pass successfully.

---

## Usage Examples

### Python Usage (`stopwatch_logic.py`)
```python
from stopwatch_logic import Stopwatch, format_elapsed

# Stopwatch mode
sw = Stopwatch(mode='stopwatch')
sw.start()
# ... elapsed time accumulates ...
lap_info = sw.lap()
print(lap_info) # {'lap_number': 1, 'split_ms': 1230, 'total_ms': 1230}
sw.pause()

# Countdown mode (5 seconds target)
cd = Stopwatch(mode='countdown', countdown_target_ms=5000)
cd.start()
```

### Web UI Usage (`index.html`)
Open `index.html` directly in any modern browser (Chrome, Firefox, Safari, Edge):
- Switch between **Stopwatch** and **Countdown** mode via the top tabs.
- Set target duration in Countdown mode (minutes and seconds).
- Click **Start**, **Lap**, **Pause**, or **Reset**, or use keyboard shortcuts (`Space`, `L`, `R`).
- Click **Export CSV** once laps are recorded to download `laps.csv`.
