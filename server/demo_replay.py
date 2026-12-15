"""Pre-recorded read-only 6-stage demo run payload for JUNO_DEMO_MODE=1."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict

DEMO_PROMPT = (
    "Build a Python password strength checker module password_checker.py with "
    "check_strength(password) returning score (0-4), label (weak/fair/good/strong), "
    "and feedback list, plus unit tests."
)

DEMO_FILES: Dict[str, str] = {
    ".factory/01_requirements.md": """# Requirements Specification

## Functional Requirements
- **FR-1**: Provide `check_strength(password: str) -> dict` returning keys `score` (int 0..4), `label` (`weak` | `fair` | `good` | `strong`), and `feedback` (list of actionable strings).
- **FR-2**: Validate input type strictly; raise `TypeError` if `password` is not a `str`.
- **FR-3**: Score password strength across length (>= 8 and >= 12), uppercase/lowercase mix, digits, and special characters, rejecting whitespace-only or empty passwords with `score=0` and clear feedback.
- **FR-4**: Include comprehensive unit tests in `test_password_checker.py` covering weak, fair, good, strong, empty/whitespace, and invalid-type cases.
""",
    ".factory/02_architecture.md": """# System Architecture & File Layout

## Module Layout
- `password_checker.py` — Pure-Python password strength scoring module with zero external dependencies.
- `test_password_checker.py` — `unittest.TestCase` suite verifying all `FR-1`..`FR-4` contracts.

## Public API Contract
```python
def check_strength(password: str) -> dict[str, object]:
    \"\"\"Return {'score': int, 'label': str, 'feedback': list[str]}.\"\"\"
```

## Score-to-Label Mapping
- `0` or `1`: `"weak"`
- `2`: `"fair"`
- `3`: `"good"`
- `4`: `"strong"`
""",
    ".factory/03_tasks.md": """# Implementation Tasks

- [x] **T1 (FR-1, FR-2)**: Implement `check_strength(password)` input validation and return schema (`score`, `label`, `feedback`).
- [x] **T2 (FR-3)**: Score length, character diversity, and empty/whitespace handling with actionable feedback messages.
- [x] **T3 (FR-4)**: Author `test_password_checker.py` covering every score tier, boundary length, and `TypeError` case.
""",
    ".factory/04_qa_report.md": """# QA Failure & Repair Report

## Initial `unittest` Run
`FAIL: test_whitespace_only_password (test_password_checker.TestPasswordChecker)`
- **Observed:** `check_strength("        ")` returned `score=1` because length >= 8 was awarded before checking whitespace-only input.
- **Fix Applied (Production Code Only):** Updated `password_checker.py` to treat empty or whitespace-only strings as `score=0`, `label="weak"`, with feedback `"Password cannot be empty or whitespace-only."`
- **Test Integrity:** `test_password_checker.py` was not modified; AST hashes verified unchanged.
""",
    ".factory/05_traceability.md": """# Requirement Traceability Matrix

| FR ID | Requirement Summary | In Tasks | In Tests | Status |
| :--- | :--- | :---: | :---: | :---: |
| FR-1 | Return `score` (0-4), `label`, and `feedback` dict | Yes | Yes | COVERED |
| FR-2 | Raise `TypeError` for non-string input | Yes | Yes | COVERED |
| FR-3 | Evaluate length, character classes, and empty/whitespace input | Yes | Yes | COVERED |
| FR-4 | Unit test suite in `test_password_checker.py` | Yes | Yes | COVERED |
""",
    ".factory/06_review.md": """# Code Review Report

## Blocking Findings
None.

## Observations
- `password_checker.py` validates input types explicitly and avoids mutating global state.
- `test_password_checker.py` covers all four label tiers, length boundaries, whitespace-only input, and `TypeError`.
- AST-hash verification confirmed zero test edits during Stage 4 repair.

## Verdict
APPROVE
""",
    "password_checker.py": '''"""Password strength evaluation utility."""

from __future__ import annotations

import string
from typing import Dict, List, Union

_LABELS = {
    0: "weak",
    1: "weak",
    2: "fair",
    3: "good",
    4: "strong",
}


def check_strength(password: str) -> Dict[str, Union[int, str, List[str]]]:
    """Evaluate password strength on a 0-4 scale and return score, label, and feedback."""
    if not isinstance(password, str):
        raise TypeError("password must be a string")

    if not password or not password.strip():
        return {
            "score": 0,
            "label": "weak",
            "feedback": ["Password cannot be empty or whitespace-only."],
        }

    feedback: List[str] = []
    score = 0

    if len(password) >= 8:
        score += 1
    else:
        feedback.append("Use at least 8 characters.")

    if any(ch.islower() for ch in password) and any(ch.isupper() for ch in password):
        score += 1
    else:
        feedback.append("Mix uppercase and lowercase letters.")

    if any(ch.isdigit() for ch in password):
        score += 1
    else:
        feedback.append("Include at least one digit.")

    specials = set(string.punctuation)
    if any(ch in specials for ch in password) and len(password) >= 12:
        score += 1
    elif not any(ch in specials for ch in password):
        feedback.append("Add a special character (e.g., !@#$%).")
    elif len(password) < 12:
        feedback.append("Use 12+ characters for maximum strength.")

    return {
        "score": score,
        "label": _LABELS[score],
        "feedback": feedback,
    }
''',
    "test_password_checker.py": '''"""Unit tests for password_checker.py."""

import unittest

from password_checker import check_strength


class TestPasswordChecker(unittest.TestCase):
    def test_empty_and_whitespace_only_password(self):
        for sample in ("", "   ", "\\t\\n"):
            res = check_strength(sample)
            self.assertEqual(res["score"], 0)
            self.assertEqual(res["label"], "weak")
            self.assertTrue(res["feedback"])

    def test_non_string_raises_type_error(self):
        for bad in (None, 12345, ["abc"]):
            with self.assertRaises(TypeError):
                check_strength(bad)  # type: ignore[arg-type]

    def test_weak_fair_good_strong_tiers(self):
        weak = check_strength("abc")
        self.assertEqual(weak["label"], "weak")

        fair = check_strength("abcdefgh1")
        self.assertEqual(fair["score"], 2)
        self.assertEqual(fair["label"], "fair")

        good = check_strength("Abcdefgh1")
        self.assertEqual(good["score"], 3)
        self.assertEqual(good["label"], "good")

        strong = check_strength("Abcdefgh123!")
        self.assertEqual(strong["score"], 4)
        self.assertEqual(strong["label"], "strong")
        self.assertEqual(strong["feedback"], [])


if __name__ == "__main__":
    unittest.main()
''',
    "README.md": """# Password Strength Checker

Pure-Python module `password_checker.py` built and verified by Juno AI's 6-stage pipeline.

## Usage

```python
from password_checker import check_strength

result = check_strength("Abcdefgh123!")
# {"score": 4, "label": "strong", "feedback": []}
```

## Run Tests

```bash
python -m unittest discover -v
```
""",
}

DEMO_DIFF = """diff --git a/password_checker.py b/password_checker.py
index 3a91c12..8f4e210 100644
--- a/password_checker.py
+++ b/password_checker.py
@@ -18,6 +18,12 @@ def check_strength(password: str) -> Dict[str, Union[int, str, List[str]]]:
     if not isinstance(password, str):
         raise TypeError("password must be a string")

+    if not password or not password.strip():
+        return {
+            "score": 0,
+            "label": "weak",
+            "feedback": ["Password cannot be empty or whitespace-only."],
+        }
+
     feedback: List[str] = []
     score = 0
"""


def get_demo_replay_payload() -> Dict[str, Any]:
    """Return a deep copy of the verified pre-recorded 6-stage run for read-only demo replay."""
    events = [
        {"event_index": 0, "type": "pipeline_start", "request": DEMO_PROMPT, "total_stages": 6, "iterate": False},
        {
            "event_index": 1,
            "type": "stage_start",
            "stage_index": 1,
            "stage_key": "analyst",
            "stage_title": "Stage 1: Requirements Analysis",
            "progress_text": "Writing requirements\u2026",
        },
        {
            "event_index": 2,
            "type": "tool_call",
            "stage_key": "analyst",
            "role": "Product Analyst",
            "tool": "write_file",
            "args": {"file_path": ".factory/01_requirements.md"},
        },
        {
            "event_index": 3,
            "type": "tool_result",
            "stage_key": "analyst",
            "role": "Product Analyst",
            "tool": "write_file",
            "file_path": ".factory/01_requirements.md",
            "output": "Successfully wrote .factory/01_requirements.md",
        },
        {
            "event_index": 4,
            "type": "stage_end",
            "stage_index": 1,
            "stage_key": "analyst",
            "stage_title": "Stage 1: Requirements Analysis",
            "success": True,
            "steps_used": 3,
            "total_tokens": 3588,
            "elapsed_sec": 6.13,
            "artifacts_touched": [".factory/01_requirements.md"],
            "summary": "Wrote FR-1..FR-4 to .factory/01_requirements.md.",
        },
        {
            "event_index": 5,
            "type": "stage_start",
            "stage_index": 2,
            "stage_key": "architect",
            "stage_title": "Stage 2: System Architecture & Design",
            "progress_text": "Designing file layout\u2026",
        },
        {
            "event_index": 6,
            "type": "tool_call",
            "stage_key": "architect",
            "role": "System Architect",
            "tool": "write_file",
            "args": {"file_path": ".factory/02_architecture.md"},
        },
        {
            "event_index": 7,
            "type": "tool_result",
            "stage_key": "architect",
            "role": "System Architect",
            "tool": "write_file",
            "file_path": ".factory/02_architecture.md",
            "output": "Successfully wrote .factory/02_architecture.md",
        },
        {
            "event_index": 8,
            "type": "tool_call",
            "stage_key": "architect",
            "role": "System Architect",
            "tool": "write_file",
            "args": {"file_path": ".factory/03_tasks.md"},
        },
        {
            "event_index": 9,
            "type": "tool_result",
            "stage_key": "architect",
            "role": "System Architect",
            "tool": "write_file",
            "file_path": ".factory/03_tasks.md",
            "output": "Successfully wrote .factory/03_tasks.md",
        },
        {
            "event_index": 10,
            "type": "stage_end",
            "stage_index": 2,
            "stage_key": "architect",
            "stage_title": "Stage 2: System Architecture & Design",
            "success": True,
            "steps_used": 4,
            "total_tokens": 8813,
            "elapsed_sec": 7.48,
            "artifacts_touched": [".factory/02_architecture.md", ".factory/03_tasks.md"],
            "summary": "Designed password_checker.py and test_password_checker.py.",
        },
        {
            "event_index": 11,
            "type": "stage_start",
            "stage_index": 3,
            "stage_key": "developer",
            "stage_title": "Stage 3: Core Implementation",
            "progress_text": "Writing code and tests\u2026",
        },
        {
            "event_index": 12,
            "type": "tool_call",
            "stage_key": "developer",
            "role": "Senior Developer",
            "tool": "write_file",
            "args": {"file_path": "password_checker.py"},
        },
        {
            "event_index": 13,
            "type": "tool_result",
            "stage_key": "developer",
            "role": "Senior Developer",
            "tool": "write_file",
            "file_path": "password_checker.py",
            "output": "Successfully wrote password_checker.py",
        },
        {
            "event_index": 14,
            "type": "tool_call",
            "stage_key": "developer",
            "role": "Senior Developer",
            "tool": "write_file",
            "args": {"file_path": "test_password_checker.py"},
        },
        {
            "event_index": 15,
            "type": "tool_result",
            "stage_key": "developer",
            "role": "Senior Developer",
            "tool": "write_file",
            "file_path": "test_password_checker.py",
            "output": "Successfully wrote test_password_checker.py",
        },
        {
            "event_index": 16,
            "type": "stage_end",
            "stage_index": 3,
            "stage_key": "developer",
            "stage_title": "Stage 3: Core Implementation",
            "success": True,
            "steps_used": 8,
            "total_tokens": 30681,
            "elapsed_sec": 14.24,
            "artifacts_touched": ["password_checker.py", "test_password_checker.py"],
            "summary": "Implemented password_checker.py and test_password_checker.py.",
        },
        {
            "event_index": 17,
            "type": "stage_start",
            "stage_index": 4,
            "stage_key": "qa_debugger",
            "stage_title": "Stage 4: QA Testing & Self-Healing",
            "progress_text": "Running unit tests\u2026",
        },
        {
            "event_index": 18,
            "type": "tool_call",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "run_command",
            "args": {"command": "python -m unittest discover -v"},
        },
        {
            "event_index": 19,
            "type": "tool_result",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "run_command",
            "result": "Exit Code: 1\nFAIL: test_empty_and_whitespace_only_password",
        },
        {
            "event_index": 20,
            "type": "qa_feedback_loop_start",
            "stage_key": "qa_debugger",
            "detail": "Tests failed \u2014 fixing code without touching tests\u2026",
        },
        {
            "event_index": 21,
            "type": "tool_call",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "write_file",
            "args": {"file_path": ".factory/04_qa_report.md"},
        },
        {
            "event_index": 22,
            "type": "tool_result",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "write_file",
            "file_path": ".factory/04_qa_report.md",
            "output": "Successfully wrote .factory/04_qa_report.md",
        },
        {
            "event_index": 23,
            "type": "tool_call",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "edit_file",
            "args": {"file_path": "password_checker.py"},
        },
        {
            "event_index": 24,
            "type": "tool_result",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "edit_file",
            "file_path": "password_checker.py",
            "output": "Successfully edited password_checker.py",
        },
        {
            "event_index": 25,
            "type": "qa_feedback_loop_end",
            "stage_key": "qa_debugger",
            "developer_success": True,
        },
        {
            "event_index": 26,
            "type": "tool_call",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "run_command",
            "args": {"command": "python -m unittest discover -v"},
        },
        {
            "event_index": 27,
            "type": "tool_result",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "run_command",
            "result": "Exit Code: 0\nRan 3 tests in 0.002s\n\nOK",
        },
        {
            "event_index": 28,
            "type": "tool_result",
            "stage_key": "qa_debugger",
            "role": "QA & Debugger",
            "tool": "write_file",
            "file_path": ".factory/05_traceability.md",
            "output": "Successfully wrote .factory/05_traceability.md",
        },
        {
            "event_index": 29,
            "type": "stage_end",
            "stage_index": 4,
            "stage_key": "qa_debugger",
            "stage_title": "Stage 4: QA Testing & Self-Healing",
            "success": True,
            "steps_used": 5,
            "total_tokens": 31509,
            "elapsed_sec": 21.15,
            "artifacts_touched": ["password_checker.py", ".factory/04_qa_report.md", ".factory/05_traceability.md"],
            "summary": "Tests fixed in production code; test_password_checker.py AST hashes unchanged.",
        },
        {
            "event_index": 30,
            "type": "stage_start",
            "stage_index": 5,
            "stage_key": "writer",
            "stage_title": "Stage 5: Technical Documentation",
            "progress_text": "Writing README\u2026",
        },
        {
            "event_index": 31,
            "type": "tool_call",
            "stage_key": "writer",
            "role": "Technical Writer",
            "tool": "write_file",
            "args": {"file_path": "README.md"},
        },
        {
            "event_index": 32,
            "type": "tool_result",
            "stage_key": "writer",
            "role": "Technical Writer",
            "tool": "write_file",
            "file_path": "README.md",
            "output": "Successfully wrote README.md",
        },
        {
            "event_index": 33,
            "type": "stage_end",
            "stage_index": 5,
            "stage_key": "writer",
            "stage_title": "Stage 5: Technical Documentation",
            "success": True,
            "steps_used": 5,
            "total_tokens": 23986,
            "elapsed_sec": 13.52,
            "artifacts_touched": ["README.md"],
            "summary": "Generated README.md.",
        },
        {
            "event_index": 34,
            "type": "stage_start",
            "stage_index": 6,
            "stage_key": "reviewer",
            "stage_title": "Stage 6: Code Review",
            "progress_text": "Reviewing code\u2026",
        },
        {
            "event_index": 35,
            "type": "tool_call",
            "stage_key": "reviewer",
            "role": "Code Reviewer",
            "tool": "write_file",
            "args": {"file_path": ".factory/06_review.md"},
        },
        {
            "event_index": 36,
            "type": "tool_result",
            "stage_key": "reviewer",
            "role": "Code Reviewer",
            "tool": "write_file",
            "file_path": ".factory/06_review.md",
            "output": "Successfully wrote .factory/06_review.md",
        },
        {
            "event_index": 37,
            "type": "stage_end",
            "stage_index": 6,
            "stage_key": "reviewer",
            "stage_title": "Stage 6: Code Review",
            "success": True,
            "steps_used": 4,
            "total_tokens": 12936,
            "elapsed_sec": 4.22,
            "artifacts_touched": [".factory/06_review.md"],
            "summary": "Review verdict: APPROVE (no blocking findings).",
        },
        {
            "event_index": 38,
            "type": "pipeline_done",
            "success": True,
            "total_steps": 29,
            "total_tokens": 111513,
            "total_elapsed_sec": 66.99,
        },
        {"event_index": 39, "type": "stream_close"},
    ]
    return {
        "demo_mode": True,
        "prompt": DEMO_PROMPT,
        "stages": [
            {"stage_index": 1, "key": "analyst", "status": "Writing requirements\u2026"},
            {"stage_index": 2, "key": "architect", "status": "Designing file layout\u2026"},
            {"stage_index": 3, "key": "developer", "status": "Writing code and tests\u2026"},
            {"stage_index": 4, "key": "qa_debugger", "status": "Running unit tests\u2026"},
            {"stage_index": 5, "key": "writer", "status": "Writing README\u2026"},
            {"stage_index": 6, "key": "reviewer", "status": "Reviewing code\u2026"},
        ],
        "files": deepcopy(DEMO_FILES),
        "diff": DEMO_DIFF,
        "events": events,
    }
