import inspect
import json
from collections import Counter
from pathlib import Path

import pytest
from mcp import Client

from evals.classify import TOOL_DEFAULTS, Classification, FailureClass, classify
from evals.questions import load_questions
from evals.report import classification_table, load_results
from evals.runner import Mode, Outcome, Result
from mcp_mexico.server import build_server
from mcp_mexico.tools import fiscal

QUESTIONS = {question.id: question for question in load_questions()}
RESULTS = Path(__file__).parents[1] / "evals" / "results"

UMA_2024 = {"year": 2024, "daily": 108.57, "monthly": 3300.53, "annual": 39606.36}
ISR_2025 = {
    "year": 2025,
    "period": "monthly",
    "brackets": [
        {
            "lower_limit": 15487.72,
            "upper_limit": 31236.49,
            "fixed_fee": 1640.18,
            "rate_percent": 21.36,
        },
        {
            "lower_limit": 31236.5,
            "upper_limit": 49233.0,
            "fixed_fee": 5004.12,
            "rate_percent": 23.52,
        },
        {
            "lower_limit": 375975.62,
            "upper_limit": None,
            "fixed_fee": 117912.32,
            "rate_percent": 35.0,
        },
    ],
}
FIX = {"indicator": "fix", "date": "2025-03-14", "value": 19.8693}
Call = tuple[str, object, object]


def trace(
    question_id: str, calls: list[Call], parsed: float | None, mode: Mode = Mode.TOOLS
) -> Result:
    """A saved conversation: one assistant turn per call, its tool result, then the final reply."""
    messages: list[dict[str, object]] = [
        {"role": "system", "content": "..."},
        {"role": "user", "content": QUESTIONS[question_id].question},
    ]
    for index, (name, arguments, content) in enumerate(calls):
        raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
        call = {"id": f"c{index}", "function": {"name": name, "arguments": raw}}
        messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
        text = content if isinstance(content, str) else json.dumps(content)
        messages.append({"role": "tool", "tool_call_id": f"c{index}", "content": text})
    reply = "" if parsed is None else f"RESPUESTA: {parsed}"
    messages.append({"role": "assistant", "content": reply})
    question = QUESTIONS[question_id]
    correct = parsed is not None and question.accepts(parsed)
    return Result(
        question_id=question_id,
        model="m",
        mode=mode,
        reply=reply,
        parsed=parsed,
        outcome=Outcome.CORRECT
        if correct
        else (Outcome.NO_ANSWER if parsed is None else Outcome.WRONG),
        tool_calls=len(calls),
        messages=messages,
    )


def failure(result: Result) -> Classification:
    classification = classify(result, QUESTIONS[result.question_id])
    assert classification is not None
    return classification


def test_correct_answers_and_runs_without_tools_are_not_classified() -> None:
    right = trace("fix-2025-03-14", [("get_fix_rate", {"date": "2025-03-14"}, FIX)], 19.8693)
    plain = trace("fix-2025-03-14", [], 20.5, mode=Mode.PLAIN)

    assert classify(right, QUESTIONS["fix-2025-03-14"]) is None
    assert classify(plain, QUESTIONS["fix-2025-03-14"]) is None


@pytest.mark.parametrize("parsed", [20.5, None])
def test_no_call(parsed: float | None) -> None:
    assert failure(trace("fix-2025-03-14", [], parsed)).failure is FailureClass.NO_CALL


def test_wrong_tool() -> None:
    rate = {"indicator": "target", "date": "2025-03-14", "value": 9.5}
    result = trace("fix-2025-03-14", [("get_interest_rate", {"rate": "target"}, rate)], 9.5)

    classification = failure(result)

    assert classification.failure is FailureClass.WRONG_TOOL
    assert "get_interest_rate" in classification.detail


@pytest.mark.parametrize(
    ("question_id", "arguments", "detail"),
    [
        ("fix-2025-03-14", {"date": "2025-03-15"}, "date: expected 2025-03-14, got 2025-03-15"),
        (
            "isr-2025-monthly-fee",
            {"year": None, "period": "monthly"},
            "year: expected 2025, got None",
        ),
        ("isr-2025-monthly-fee", {"period": "monthly"}, "year: expected 2025, got nothing"),
        ("isr-2026-annual-fee", {"year": 2026}, "period: expected annual, got nothing"),
        ("fix-2025-03-14", "{not json", "arguments are not valid JSON"),
    ],
)
def test_wrong_arguments(question_id: str, arguments: dict[str, object] | str, detail: str) -> None:
    tool = QUESTIONS[question_id].tool
    result = trace(question_id, [(tool, arguments, "Error: invalid arguments")], 1.0)

    classification = failure(result)

    assert classification.failure is FailureClass.WRONG_ARGUMENTS
    assert detail in classification.detail


@pytest.mark.parametrize(
    "arguments",
    [
        {"year": "2025", "period": "monthly"},
        {"year": 2025},
        {"year": 2025.0, "period": "Monthly", "monthly": "20,000.00"},
    ],
)
def test_equivalent_arguments_are_accepted(arguments: dict[str, object]) -> None:
    result = trace("isr-2025-monthly-fee", [("get_isr_table", arguments, ISR_2025)], 117912.32)

    assert failure(result).failure is FailureClass.MISREAD


def test_a_later_right_call_counts() -> None:
    calls: list[Call] = [
        ("get_uma", {"year": 2023}, {"year": 2023, "daily": 103.74}),
        ("get_uma", {"year": 2024}, UMA_2024),
    ]

    assert failure(trace("uma-2024-monthly", calls, 108.57)).failure is FailureClass.MISREAD


@pytest.mark.parametrize(
    ("question_id", "result", "parsed", "detail"),
    [
        ("uma-2024-monthly", UMA_2024, 108.57, "another value in the tool result"),
        ("isr-2024-monthly-lower", ISR_2025, 49233.0, "another value in the tool result"),
        ("uma-2024-monthly", UMA_2024, 3300.0, "rounded or truncated"),
        ("uma-2024-monthly", UMA_2024, 3301.0, "rounded or truncated"),
        ("fix-2025-03-14", FIX, 19.8, "rounded or truncated"),
        ("uma-2024-monthly", UMA_2024, 330.053, "decimal point"),
        ("isr-2025-monthly-fee", ISR_2025, 11791.232, "decimal point"),
    ],
)
def test_misread(question_id: str, result: dict[str, object], parsed: float, detail: str) -> None:
    question = QUESTIONS[question_id]
    calls: list[Call] = [(question.tool, dict(question.arguments), result)]

    classification = failure(trace(question_id, calls, parsed))

    assert classification.failure is FailureClass.MISREAD
    assert detail in classification.detail


def test_arithmetic_names_the_operation() -> None:
    calls: list[Call] = [("get_isr_table", {"year": 2025, "period": "monthly"}, ISR_2025)]

    classification = failure(trace("isr-2025-monthly-fee", calls, 4272.0))

    assert classification.failure is FailureClass.ARITHMETIC
    assert classification.detail == "4272 = 21.36 * 20000 / 100"


@pytest.mark.parametrize(
    ("content", "parsed", "detail"),
    [
        (UMA_2024, 12345.67, "not found in the tool result"),
        (UMA_2024, None, "no figure"),
        ("Error: the UMA table is missing", 3000.0, "did not return the answer"),
    ],
)
def test_unknown(content: dict[str, object] | str, parsed: float | None, detail: str) -> None:
    calls: list[Call] = [("get_uma", {"year": 2024}, content)]
    classification = failure(trace("uma-2024-monthly", calls, parsed))

    assert classification.failure is FailureClass.UNKNOWN
    assert detail in classification.detail


def test_tool_defaults_match_the_tools() -> None:
    for tool_name, defaults in TOOL_DEFAULTS.items():
        parameters = inspect.signature(getattr(fiscal, tool_name)).parameters
        for name, value in defaults.items():
            assert parameters[name].default == value


@pytest.mark.anyio
async def test_question_arguments_are_parameters_of_their_tool() -> None:
    async with Client(build_server()) as client:
        schemas = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}

    for question in QUESTIONS.values():
        assert set(question.arguments) <= set(schemas[question.tool]["properties"]), question.id


@pytest.mark.anyio
@pytest.mark.parametrize(
    "question",
    [q for q in QUESTIONS.values() if q.tool in TOOL_DEFAULTS or q.topic == "uma"],
    ids=lambda q: q.id,
)
async def test_offline_questions_are_answered_by_their_arguments(question: object) -> None:
    from evals.questions import Question

    assert isinstance(question, Question)
    async with Client(build_server()) as client:
        result = await client.call_tool(question.tool, dict(question.arguments))

    assert result.structured_content is not None
    assert question.answer in _numbers(result.structured_content)


def _numbers(value: object) -> list[float]:
    if isinstance(value, dict):
        return [n for item in value.values() for n in _numbers(item)]
    if isinstance(value, list):
        return [n for item in value for n in _numbers(item)]
    if isinstance(value, int | float) and not isinstance(value, bool):
        return [float(value)]
    return []


@pytest.mark.parametrize("folder", [RESULTS, RESULTS / "prompt-v1"], ids=["current", "prompt-v1"])
def test_every_saved_failure_with_tools_has_a_class(folder: Path) -> None:
    results = load_results(folder)
    failures = [r for r in results if r.mode is Mode.TOOLS and r.outcome is not Outcome.CORRECT]

    classes = [classify(r, QUESTIONS[r.question_id]) for r in failures]

    assert failures
    assert all(c is not None for c in classes)


def test_saved_runs_breakdown() -> None:
    results = [*load_results(RESULTS), *load_results(RESULTS / "prompt-v1")]
    classes = Counter(
        c.failure for r in results if (c := classify(r, QUESTIONS[r.question_id])) is not None
    )

    assert classes == {FailureClass.MISREAD: 18, FailureClass.WRONG_ARGUMENTS: 3}


def test_classification_table_counts_per_model() -> None:
    calls: list[Call] = [("get_uma", {"year": 2024}, UMA_2024)]
    results = [
        trace("uma-2024-monthly", calls, 108.57),
        trace("uma-2024-monthly", [], 3300.0),
        trace("uma-2024-monthly", calls, 3300.53),
        trace("uma-2024-monthly", [], 1.0, mode=Mode.PLAIN),
    ]

    table = classification_table(results, list(QUESTIONS.values()))

    assert "| Model | Failures with tools | No call | Wrong tool | Wrong arguments |" in table
    assert "| m | 2 | 1 | 0 | 0 | 1 | 0 | 0 |" in table
    assert "| m | uma-2024-monthly | misread | reported 108.57" in table
    assert "1 failure without tools is not classified" in table
