import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from google import genai
from google.genai import types

import tools

tools.load_app_env()

_DEFAULT_MODEL_CHAIN = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
)
_env_model = os.environ.get("GEMINI_MODEL", "").strip()
MODEL_CHAIN = (
    list(dict.fromkeys([_env_model, *_DEFAULT_MODEL_CHAIN]))
    if _env_model
    else list(_DEFAULT_MODEL_CHAIN)
)

# Verified USD rates per 1M tokens: (input_usd_per_1m, output_usd_per_1m)
MODEL_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.50, 2.50),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-3.1-pro-preview": (1.25, 10.00),
}
_DEFAULT_PRICING_PER_1M: Tuple[float, float] = (0.50, 2.50)


def estimate_cost_usd(
    model: Optional[str],
    input_tokens: int,
    output_tokens: int,
) -> float:
    """Estimate USD inference cost from model name and input/output token counts."""
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    if in_tok == 0 and out_tok == 0:
        return 0.0
    model_key = (model or "").strip().lower()
    rates = MODEL_PRICING_PER_1M.get(model_key)
    if rates is None:
        if "flash-lite" in model_key or "lite" in model_key:
            rates = (0.10, 0.40)
        elif "3.8" in model_key:
            rates = (0.75, 3.75)
        elif "pro" in model_key:
            rates = (1.25, 10.00)
        else:
            rates = _DEFAULT_PRICING_PER_1M
    in_rate, out_rate = rates
    return round((in_tok / 1_000_000.0) * in_rate + (out_tok / 1_000_000.0) * out_rate, 6)


def extract_usage_tokens(usage: Any) -> Tuple[int, int, int]:
    """Extract `(input_tokens, output_tokens, total_tokens)` from Gemini `usage_metadata`."""
    if not usage:
        return 0, 0, 0
    in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
    tot_tok = int(getattr(usage, "total_token_count", 0) or 0)
    if tot_tok > 0 and in_tok == 0 and out_tok == 0:
        in_tok = tot_tok
    if tot_tok == 0:
        tot_tok = in_tok + out_tok
    return in_tok, out_tok, tot_tok


def build_session_trace(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate per-agent trace entries into `{agents, totals}`."""
    normalized: List[Dict[str, Any]] = []
    tot_steps = 0
    tot_in = 0
    tot_out = 0
    tot_tokens = 0
    tot_cost = 0.0
    tot_duration = 0.0

    for item in entries:
        in_tok = int(item.get("input_tokens") or 0)
        out_tok = int(item.get("output_tokens") or 0)
        all_tok = int(item.get("total_tokens") or (in_tok + out_tok))
        model_name = str(item.get("model") or "none")
        cost = item.get("estimated_cost_usd")
        if cost is None:
            cost = estimate_cost_usd(model_name, in_tok, out_tok)
        cost_f = round(float(cost), 6)
        steps = int(item.get("steps") or 0)
        dur = round(float(item.get("duration_s") or 0.0), 2)

        normalized.append(
            {
                "agent_role": str(item.get("agent_role") or "Agent"),
                "model": model_name,
                "steps": steps,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": all_tok,
                "estimated_cost_usd": cost_f,
                "duration_s": dur,
            }
        )
        tot_steps += steps
        tot_in += in_tok
        tot_out += out_tok
        tot_tokens += all_tok
        tot_cost += cost_f
        tot_duration += dur

    return {
        "agents": normalized,
        "totals": {
            "steps": tot_steps,
            "input_tokens": tot_in,
            "output_tokens": tot_out,
            "total_tokens": tot_tokens,
            "estimated_cost_usd": round(tot_cost, 6),
            "duration_s": round(tot_duration, 2),
        },
    }

# Map tool names to actual Python functions in tools.py
TOOL_REGISTRY: Dict[str, Callable[..., Any]] = {
    "list_files": tools.list_files,
    "read_file": tools.read_file,
    "write_file": tools.write_file,
    "edit_file": tools.edit_file,
    "grep_search": tools.grep_search,
    "todo_write": tools.todo_write,
    "run_command": tools.run_command,
}


@dataclass
class AgentRunResult:
    role: str
    success: bool
    summary: str
    steps_used: int = 0
    total_tokens: int = 0
    elapsed_sec: float = 0.0
    artifacts_touched: List[str] = field(default_factory=list)
    error: Optional[str] = None
    model_used: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0

    def to_trace_dict(self) -> Dict[str, Any]:
        in_tok = self.input_tokens or (self.total_tokens if self.output_tokens == 0 else 0)
        return {
            "agent_role": self.role,
            "model": self.model_used or "none",
            "steps": self.steps_used,
            "input_tokens": in_tok,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens or (in_tok + self.output_tokens),
            "estimated_cost_usd": self.estimated_cost_usd
            if self.estimated_cost_usd
            else estimate_cost_usd(self.model_used, in_tok, self.output_tokens),
            "duration_s": round(float(self.elapsed_sec or 0.0), 2),
        }


def _unittest_passed(output: str) -> bool:
    """Return True only when unittest exited with 0 on line 1, ran >= 1 test, and had no skips/xfails."""
    if not output:
        return False
    first_line = output.splitlines()[0].strip()
    if not first_line.startswith("Exit Code: 0") or first_line != "Exit Code: 0":
        return False
    lower = output.lower()
    if "ran 0 tests" in lower or "no tests ran" in lower:
        return False
    if re.search(r"^\s*(?:ok|failed)\s*\([^)]*(?:skipped=|expected\s+failures=)", lower, re.MULTILINE):
        return False
    m = re.search(r"^Ran (\d+) tests? in ", output, re.MULTILINE)
    if not m or int(m.group(1)) < 1:
        return False
    if not re.search(r"^OK\s*$", output, re.MULTILINE):
        return False
    return True


def _truncate_output(text: str, max_chars: int = 3500) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return (
        text[:half]
        + f"\n\n... [TRUNCATED {len(text) - max_chars} CHARS FOR CONTEXT SAFETY] ...\n\n"
        + text[-half:]
    )


def _has_function_call(content: types.Content) -> bool:
    return any(getattr(p, "function_call", None) is not None for p in (content.parts or []))


def _has_function_response(content: types.Content) -> bool:
    return any(getattr(p, "function_response", None) is not None for p in (content.parts or []))


def _trim_history(contents: List[types.Content], max_messages: int = 24) -> List[types.Content]:
    """Preserve initial prompt/context and trim older turns only on complete (model_fc, user_fr) pairs."""
    if len(contents) <= max_messages:
        return list(contents)

    head: List[types.Content] = list(contents[:1])
    idx = 1
    while idx < len(contents) and len(head) < max_messages - 2:
        msg = contents[idx]
        if msg.role == "model" and _has_function_call(msg):
            break
        if msg.role == "user" and _has_function_response(msg):
            break
        if msg.role in ("system", "user") and any(getattr(p, "text", None) for p in (msg.parts or [])):
            head.append(msg)
            idx += 1
        else:
            break

    turns: List[List[types.Content]] = []
    while idx < len(contents):
        msg = contents[idx]
        if (
            msg.role == "model"
            and _has_function_call(msg)
            and idx + 1 < len(contents)
            and contents[idx + 1].role == "user"
            and _has_function_response(contents[idx + 1])
        ):
            turns.append([msg, contents[idx + 1]])
            idx += 2
        elif msg.role == "user" and _has_function_response(msg):
            idx += 1
        else:
            turns.append([msg])
            idx += 1

    budget = max_messages - len(head)
    selected_rev: List[List[types.Content]] = []
    used = 0
    for turn in reversed(turns):
        if used + len(turn) > budget:
            break
        selected_rev.append(turn)
        used += len(turn)

    tail = [m for turn in reversed(selected_rev) for m in turn]
    while tail and tail[0].role == "user" and _has_function_response(tail[0]):
        tail.pop(0)
    return head + tail


def _classify_gemini_error(exc: Exception) -> Tuple[bool, bool, bool, bool, bool]:
    """Classify Gemini API errors as (not_found, timeout, unavailable, rate_limit, transient_http)."""
    msg = str(exc)
    lower_msg = msg.lower()
    http_status = (
        getattr(exc, "code", None)
        or getattr(exc, "status_code", None)
        or getattr(getattr(exc, "response", None), "status_code", None)
    )
    err_status = str(getattr(exc, "status", "") or "").upper()

    is_model_not_found = (
        http_status == 404
        or bool(re.search(r"(?:^|\s|\[)404(?:\s|:|\.|\]|$)", msg))
        or ("models/" in lower_msg and "not found" in lower_msg)
    )
    is_timeout = (
        isinstance(exc, TimeoutError)
        or type(exc).__name__
        in ("ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout", "TimeoutException", "TimeoutError")
        or "timed out" in lower_msg
        or "readtimeout" in lower_msg
    )
    is_unavailable = (
        http_status == 503
        or "503" in msg
        or err_status == "UNAVAILABLE"
        or "unavailable" in lower_msg
        or "high demand" in lower_msg
    )
    is_rate_limit = (
        http_status == 429
        or bool(re.search(r"(?:^|\s|\[)429(?:\s|:|\.|\]|$)", msg))
        or err_status == "RESOURCE_EXHAUSTED"
        or "resource_exhausted" in lower_msg
        or "too many requests" in lower_msg
    )
    is_transient_http = (
        http_status in (500, 502, 504)
        or any(code in msg for code in ("500", "502", "504"))
    )
    return is_model_not_found, is_timeout, is_unavailable, is_rate_limit, is_transient_http


def _compute_retry_delay(attempt: int, *, is_rate_limit: bool, is_unavailable: bool) -> float:
    """Compute retry sleep delay: exponential backoff + jitter for 429, 2s for 503, bounded linear otherwise."""
    if is_rate_limit:
        base = min(8.0, 1.0 * (2 ** attempt))
        return base + random.uniform(0.0, 0.25 * base)
    if is_unavailable:
        return 2.0
    return min(2.0, 1.0 * (attempt + 1))


def call_gemini_with_retry(
    client: genai.Client,
    *,
    system_instruction: str,
    contents: List[types.Content],
    tool_config: Optional[List[types.Tool]] = None,
    role: str = "Agent",
    on_model_attempt: Optional[Callable[[str], None]] = None,
    rate_limit_max_attempts: int = 4,
    transient_max_attempts: int = 2,
) -> Tuple[types.GenerateContentResponse, str]:
    """Call Gemini across MODEL_CHAIN with exponential backoff + jitter on 429 RESOURCE_EXHAUSTED."""
    last_err: Optional[Exception] = None
    for model_name in MODEL_CHAIN:
        attempt = 0
        while True:
            try:
                if on_model_attempt is not None:
                    on_model_attempt(model_name)
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=tool_config if tool_config else None,
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(
                            disable=True
                        ),
                        temperature=0.2,
                        http_options=types.HttpOptions(
                            retry_options=types.HttpRetryOptions(attempts=1)
                        ),
                    ),
                )
                return response, model_name
            except Exception as exc:
                last_err = exc
                is_not_found, is_timeout, is_unavailable, is_rate_limit, is_transient_http = (
                    _classify_gemini_error(exc)
                )
                if is_not_found:
                    break
                if not (is_rate_limit or is_unavailable or is_timeout or is_transient_http):
                    raise
                max_attempts = rate_limit_max_attempts if is_rate_limit else transient_max_attempts
                if attempt < max_attempts - 1:
                    delay = _compute_retry_delay(
                        attempt,
                        is_rate_limit=is_rate_limit,
                        is_unavailable=is_unavailable,
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue
                break
    raise RuntimeError(f"[{role}] All models failed: {last_err}")


class SpecializedAgent:
    """Bounded ReAct agent restricted to a role-specific subset of sandboxed tools."""

    _trim_history = staticmethod(_trim_history)

    def __init__(
        self,
        role: str,
        system_prompt: str,
        allowed_tools: List[str],
        max_steps: int = 12,
    ):
        self.role = role
        self.system_prompt = system_prompt
        self.allowed_tools = [t for t in allowed_tools if t in TOOL_REGISTRY]
        self.max_steps = max_steps

    def _build_tool_declarations(self, client: genai.Client) -> List[types.Tool]:
        if not self.allowed_tools:
            return []
        fns = [TOOL_REGISTRY[name] for name in self.allowed_tools]
        return [types.Tool(function_declarations=[types.FunctionDeclaration.from_callable(client=client, callable=fn) for fn in fns])]

    def _call_gemini(
        self,
        client: genai.Client,
        contents: List[types.Content],
        tool_config: List[types.Tool],
    ) -> types.GenerateContentResponse:
        response, _model_name = call_gemini_with_retry(
            client,
            system_instruction=self.system_prompt,
            contents=contents,
            tool_config=tool_config,
            role=self.role,
            on_model_attempt=lambda m: setattr(self, "_last_model_used", m),
        )
        return response

    def run(
        self,
        task_prompt: str,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        confirm_fn: Optional[Callable[[str], bool]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> AgentRunResult:
        api_key = tools.get_gemini_api_key()
        if not api_key:
            return AgentRunResult(
                role=self.role,
                success=False,
                summary="GEMINI_API_KEY is missing.",
                error="Missing GEMINI_API_KEY in environment or .env",
            )

        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=90000, retry_options=types.HttpRetryOptions(attempts=1)))
        tool_decls = self._build_tool_declarations(client)
        contents: List[types.Content] = [
            types.Content(role="user", parts=[types.Part.from_text(text=task_prompt)])
        ]

        start_time = time.time()
        total_tokens = 0
        input_tokens = 0
        output_tokens = 0
        total_cost_usd = 0.0
        artifacts_touched: List[str] = []
        recent_signatures: List[str] = []
        models_seen: List[str] = []
        self._last_model_used: Optional[str] = None

        def emit(payload: Dict[str, Any]) -> None:
            if on_event:
                on_event({"role": self.role, **payload})

        def _build_result(
            *,
            success: bool,
            summary: str,
            steps: int,
            error: Optional[str] = None,
        ) -> AgentRunResult:
            return AgentRunResult(
                role=self.role,
                success=success,
                summary=summary,
                steps_used=steps,
                total_tokens=total_tokens,
                elapsed_sec=round(time.time() - start_time, 2),
                artifacts_touched=sorted(set(artifacts_touched)),
                error=error,
                model_used=", ".join(dict.fromkeys(models_seen)) or None,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost_usd=round(total_cost_usd, 6),
            )

        def _cancelled_result(steps: int) -> AgentRunResult:
            return _build_result(
                success=False,
                summary=f"{self.role} cancelled by user.",
                steps=steps,
                error="cancelled",
            )

        emit({"type": "agent_start", "message": f"{self.role} started."})

        for step in range(1, self.max_steps + 1):
            if cancel_event is not None and cancel_event.is_set():
                return _cancelled_result(step - 1)
            contents = self._trim_history(contents)
            try:
                response = self._call_gemini(client, contents, tool_decls)
                if getattr(self, "_last_model_used", None):
                    models_seen.append(self._last_model_used)
            except Exception as exc:
                return _build_result(
                    success=False,
                    summary=f"{self.role} failed during model inference: {exc}",
                    steps=step,
                    error=str(exc),
                )

            in_tok, out_tok, tot_tok = extract_usage_tokens(getattr(response, "usage_metadata", None))
            input_tokens += in_tok
            output_tokens += out_tok
            total_tokens += tot_tok
            step_model = getattr(self, "_last_model_used", None) or (models_seen[-1] if models_seen else None)
            total_cost_usd += estimate_cost_usd(step_model, in_tok, out_tok)

            candidate = response.candidates[0] if response.candidates else None
            model_content = candidate.content if candidate else None
            if not model_content or not model_content.parts:
                break

            contents.append(model_content)
            fn_calls = [p.function_call for p in model_content.parts if getattr(p, "function_call", None)]

            if not fn_calls:
                final_text = "\n".join(
                    p.text for p in model_content.parts if getattr(p, "text", None)
                ).strip()
                emit({"type": "agent_done", "step": step, "summary": final_text})
                return _build_result(
                    success=True,
                    summary=final_text or f"{self.role} completed.",
                    steps=step,
                )

            response_parts: List[types.Part] = []
            for fc in fn_calls:
                if cancel_event is not None and cancel_event.is_set():
                    return _cancelled_result(step)
                fn_name = fc.name
                fn_args = dict(fc.args) if fc.args else {}
                sig = f"{fn_name}:{json.dumps(fn_args, sort_keys=True)}"
                recent_signatures.append(sig)

                emit({"type": "tool_call", "step": step, "tool": fn_name, "args": fn_args})

                if fn_name not in self.allowed_tools:
                    result_str = f"Error: Role '{self.role}' is not permitted to call '{fn_name}'."
                elif recent_signatures.count(sig) >= 3:
                    result_str = (
                        f"Error: Repeated identical call '{fn_name}' blocked to prevent loop. "
                        "Try a different approach or finalize your output."
                    )
                else:
                    try:
                        if fn_name == "run_command" and confirm_fn is not None:
                            cmd = fn_args.get("command", "")
                            if not confirm_fn(cmd):
                                result_str = "Command cancelled by user."
                            else:
                                tools.set_current_cancel_event(cancel_event)
                                try:
                                    result_str = tools.run_command(cmd, auto_approve=True)
                                finally:
                                    tools.set_current_cancel_event(None)
                        else:
                            tools.set_current_role(self.role)
                            tools.set_current_cancel_event(cancel_event)
                            try:
                                result_str = str(TOOL_REGISTRY[fn_name](**fn_args))
                            finally:
                                tools.set_current_cancel_event(None)
                                tools.set_current_role(None)
                    except PermissionError as exc:
                        result_str = str(exc)
                    except Exception as exc:
                        result_str = f"Tool execution error in {fn_name}: {exc}"

                if cancel_event is not None and cancel_event.is_set():
                    return _cancelled_result(step)

                if fn_name in ("write_file", "edit_file") and "file_path" in fn_args:
                    artifacts_touched.append(str(fn_args["file_path"]))
                    if self.role == "QA & Debugger" and str(fn_args["file_path"]).endswith(".py"):
                        tools.set_current_cancel_event(cancel_event)
                        try:
                            auto_test = tools.run_command("python -m unittest discover -v", auto_approve=True)
                        finally:
                            tools.set_current_cancel_event(None)
                        if cancel_event is not None and cancel_event.is_set():
                            return _cancelled_result(step)
                        if _unittest_passed(auto_test):
                            result_str += f"\n\n[Auto-Test Verification]\n{auto_test}"
                            trimmed_obs = _truncate_output(result_str)
                            emit({
                                "type": "tool_result",
                                "step": step,
                                "tool": fn_name,
                                "output": trimmed_obs[:500],
                            })
                            return _build_result(
                                success=True,
                                summary=f"All unit tests passed after editing {fn_args['file_path']}.\n{auto_test}",
                                steps=step,
                            )
                        result_str += f"\n\n[Auto-Test Verification]\n{auto_test}"
                        if "ran 0 tests" in auto_test.lower() or "no tests ran" in auto_test.lower():
                            result_str += (
                                "\n[AUTO-TEST] 0 tests discovered! Ensure tests are inside a file "
                                "named test_*.py subclassing unittest.TestCase with def test_* methods."
                            )
                if (
                    self.role == "QA & Debugger"
                    and fn_name == "run_command"
                    and _unittest_passed(result_str)
                ):
                    trimmed_obs = _truncate_output(result_str)
                    emit({
                        "type": "tool_result",
                        "step": step,
                        "tool": fn_name,
                        "output": trimmed_obs[:500],
                    })
                    return _build_result(
                        success=True,
                        summary=f"All unit tests passed.\n{result_str}",
                        steps=step,
                    )

                trimmed_obs = _truncate_output(result_str)
                emit({
                    "type": "tool_result",
                    "step": step,
                    "tool": fn_name,
                    "output": trimmed_obs[:500],
                })

                response_parts.append(
                    types.Part.from_function_response(
                        name=fn_name,
                        response={"result": trimmed_obs},
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))

        return _build_result(
            success=False,
            summary=f"{self.role} reached max_steps ({self.max_steps}) without finishing.",
            steps=self.max_steps,
            error="max_steps_exceeded",
        )
