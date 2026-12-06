"""Why a model that could call the right tool still failed: explicit rules, no LLM.

Rules run in order on each failed answer from the tools arm, and the first one that holds wins:

1. `no_call`: the model called no tool.
2. `wrong_tool`: it never called the tool the question needs.
3. `wrong_arguments`: no call to that tool had the expected arguments.
4. `misread`: the right call returned the answer, but the reported figure is the answer rounded or
   truncated, the answer or another value of the result with the decimal point moved, or another
   value of the result (another field or row).
5. `arithmetic`: the figure is one operation (+, -, *, /, or * then / 100) on two numbers from the
   tool result or the question.
6. `unknown`: anything else, including a right call that returned an error or no figure at all.
"""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from itertools import product
from typing import Any

from evals.questions import Question
from evals.runner import NUMBER, Mode, Outcome, Result

TOOL_DEFAULTS: dict[str, dict[str, str | int]] = {"get_isr_table": {"period": "monthly"}}
"""Arguments a tool fills in when the model leaves them out (checked against the tools in tests)."""
DECIMAL_SHIFTS = (-3, -2, -1, 1, 2, 3)
DECIMAL_SHIFT_TOLERANCE = 1e-4
"""Relative tolerance for a moved decimal point, which may also drop trailing digits."""


class FailureClass(StrEnum):
    NO_CALL = "no_call"
    WRONG_TOOL = "wrong_tool"
    WRONG_ARGUMENTS = "wrong_arguments"
    MISREAD = "misread"
    ARITHMETIC = "arithmetic"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Classification:
    failure: FailureClass
    detail: str


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any] | None
    """None when the model sent arguments that are not a JSON object."""
    content: str


def classify(result: Result, question: Question) -> Classification | None:
    """The failure class of a wrong or missing answer with tools; None for anything else."""
    if result.mode is not Mode.TOOLS or result.outcome is Outcome.CORRECT:
        return None
    calls = list(tool_calls(result))
    if not calls:
        return Classification(FailureClass.NO_CALL, "answered without calling a tool")
    right_tool = [call for call in calls if call.name == question.tool]
    if not right_tool:
        called = ", ".join(sorted({call.name for call in calls}))
        return Classification(FailureClass.WRONG_TOOL, f"called {called}, needed {question.tool}")
    right_call = [call for call in right_tool if not _argument_errors(call, question)]
    if not right_call:
        return Classification(
            FailureClass.WRONG_ARGUMENTS, "; ".join(_argument_errors(right_tool[0], question))
        )
    return _after_right_call(result, question, [n for call in right_call for n in _numbers(call)])


def tool_calls(result: Result) -> Iterator[ToolCall]:
    """Every call the model made, paired with the content the server sent back."""
    contents = {
        message.get("tool_call_id"): str(message.get("content") or "")
        for message in result.messages
        if message.get("role") == "tool"
    }
    for message in result.messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            yield ToolCall(
                name=str(function.get("name", "")),
                arguments=_arguments(function.get("arguments")),
                content=contents.get(call.get("id"), ""),
            )


def _arguments(raw: object) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw or "{}"))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _argument_errors(call: ToolCall, question: Question) -> list[str]:
    if call.arguments is None:
        return ["arguments are not valid JSON"]
    defaults = TOOL_DEFAULTS.get(question.tool, {})
    errors = []
    for name, expected in question.arguments.items():
        if name not in call.arguments:
            if defaults.get(name) != expected:
                errors.append(f"{name}: expected {expected}, got nothing")
        elif _normalize(call.arguments[name]) != _normalize(expected):
            errors.append(f"{name}: expected {expected}, got {call.arguments[name]}")
    return errors


def _normalize(value: object) -> object:
    """2025, "2025" and 2025.0 are the same argument; text is compared without case."""
    text = str(value).strip().lower()
    try:
        number = float(text)
    except ValueError:
        return text
    return int(number) if number.is_integer() else number


def _after_right_call(result: Result, question: Question, data: list[float]) -> Classification:
    if not any(question.accepts(value) for value in data):
        return Classification(FailureClass.UNKNOWN, "the right call did not return the answer")
    if result.parsed is None:
        return Classification(FailureClass.UNKNOWN, "the right call returned it; no figure given")
    reported = result.parsed
    misread = _misread(reported, question, data)
    if misread:
        return Classification(FailureClass.MISREAD, f"reported {_show(reported)}: {misread}")
    operation = _operation(reported, question, data)
    if operation:
        return Classification(FailureClass.ARITHMETIC, operation)
    return Classification(
        FailureClass.UNKNOWN, f"reported {_show(reported)}, not found in the tool result"
    )


def _misread(reported: float, question: Question, data: list[float]) -> str | None:
    if _rounded(reported, question.answer):
        return f"the answer {_show(question.answer)} rounded or truncated"
    for value in [question.answer, *data]:
        for shift in DECIMAL_SHIFTS:
            moved = reported * 10**shift
            if value and abs(moved - value) <= DECIMAL_SHIFT_TOLERANCE * abs(value):
                return f"{_show(value)} with the decimal point moved"
    if any(abs(reported - value) <= question.tolerance for value in data):
        return "another value in the tool result"
    return None


def _rounded(reported: float, answer: float) -> bool:
    for digits in range(4):
        scale = 10**digits
        candidates = (round(answer, digits), int(answer * scale) / scale)
        if any(abs(reported - c) < 1e-9 for c in candidates) and abs(reported - answer) > 1e-9:
            return True
    return False


def _operation(reported: float, question: Question, data: list[float]) -> str | None:
    pool = sorted({*data, *(_to_float(n) for n in NUMBER.findall(question.question))})
    for a, b in product(pool, repeat=2):
        for value, text in _operations(a, b):
            if abs(value - reported) <= question.tolerance:
                return f"{_show(reported)} = {text}"
    return None


def _operations(a: float, b: float) -> Iterator[tuple[float, str]]:
    yield a + b, f"{_show(a)} + {_show(b)}"
    yield a - b, f"{_show(a)} - {_show(b)}"
    yield a * b, f"{_show(a)} * {_show(b)}"
    yield a * b / 100, f"{_show(a)} * {_show(b)} / 100"
    if b:
        yield a / b, f"{_show(a)} / {_show(b)}"


def _numbers(call: ToolCall) -> list[float]:
    """Numbers in a tool result: JSON number values, or any number in a text result."""
    try:
        return list(_json_numbers(json.loads(call.content)))
    except json.JSONDecodeError:
        return [_to_float(n) for n in NUMBER.findall(call.content)]


def _json_numbers(value: object) -> Iterator[float]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _json_numbers(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_numbers(item)
    elif isinstance(value, int | float) and not isinstance(value, bool):
        yield float(value)


def _to_float(text: str) -> float:
    return float(text.replace(",", ""))


def _show(value: float) -> str:
    return f"{value:.10g}"
