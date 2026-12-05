# Implementation Task Checklist: Precision Stopwatch Web App & Python Logic

This checklist maps each implementation task to its corresponding functional requirements (`FR-*`) and edge cases (`EC-*`) specified in `.factory/01_requirements.md`.

- [ ] Task 1 (FR-1, FR-6): Implement `Stopwatch` class initialization and `format_elapsed(ms)` utility function in `stopwatch_logic.py`.
- [ ] Task 2 (FR-2, FR-3, FR-4, FR-5, EC-1, EC-2, EC-3): Implement `start()`, `pause()`, `reset()`, `lap()`, and `get_elapsed_ms()` methods in `stopwatch_logic.py` with rigorous validation and state checking.
- [ ] Task 3 (FR-7, AC-1): Write comprehensive unit test suite in `test_stopwatch.py` covering all state transitions, lap calculations, edge cases, and formatting.
- [ ] Task 4 (FR-8, FR-9, FR-10, FR-11, AC-2, AC-3, AC-4, EC-4, EC-5): Build the self-contained `index.html` with dark-themed CSS, tabular-nums digital timer display, high-precision `performance.now()` delta timing, interactive button controls with valid/invalid states, keyboard shortcuts (`Space`, `L`, `R`), and automatic fastest/slowest lap highlighting.
