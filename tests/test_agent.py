import json
import logging
import sys
from pathlib import Path

import pytest

from reviewbot.agent import FINAL_STEP_NOTICE, AgentError, parse_review_output, run_agent
from reviewbot.config import Config
from reviewbot.tools import ToolContext
from tests.fakes import FakeClient, text_response, tool_response

FINAL_JSON = json.dumps(
    {
        "summary": "One N+1 query.",
        "findings": [
            {
                "file": "app/orders.py",
                "line": 2,
                "severity": "medium",
                "type": "bug",
                "rule_id": None,
                "message": "Query inside a loop.",
                "suggestion": None,
                "evidence": "Loop at line 2.",
            }
        ],
    }
)


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "orders.py").write_text("for o in orders:\n    db.query(o)\n")
    return ToolContext.create(tmp_path, Config())


def _run(client: FakeClient, ctx: ToolContext, max_steps: int = 15):
    config = Config(max_steps=max_steps)
    return run_agent(client, config, ctx, "system prompt", "review this")


# --- happy paths -------------------------------------------------------------------


def test_no_tools_returns_validated_result(ctx: ToolContext) -> None:
    client = FakeClient([text_response(FINAL_JSON, input_tokens=120, output_tokens=30)])

    result = _run(client, ctx)

    assert result.summary == "One N+1 query."
    assert result.findings[0].line == 2
    assert result.steps_used == 1
    assert (result.input_tokens, result.output_tokens) == (120, 30)
    assert "tool_choice" not in client.calls[0]
    assert client.calls[0]["system"] == "system prompt"


def test_tool_call_result_is_sent_back(ctx: ToolContext) -> None:
    client = FakeClient(
        [
            tool_response(("tu_1", "read_file", {"path": "app/orders.py"})),
            text_response(FINAL_JSON),
        ]
    )

    result = _run(client, ctx)

    assert result.steps_used == 2
    second_request = client.calls[1]["messages"]
    assert [m["role"] for m in second_request] == ["user", "assistant", "user"]
    (tool_result,) = second_request[2]["content"]
    assert tool_result["type"] == "tool_result"
    assert tool_result["tool_use_id"] == "tu_1"
    assert tool_result["is_error"] is False
    assert "db.query(o)" in tool_result["content"]


def test_parallel_tool_calls_return_in_one_message(ctx: ToolContext) -> None:
    client = FakeClient(
        [
            tool_response(
                ("tu_1", "read_file", {"path": "app/orders.py"}),
                ("tu_2", "read_file", {"path": "../escape.txt"}),
            ),
            text_response(FINAL_JSON),
        ]
    )

    _run(client, ctx)

    results = client.calls[1]["messages"][2]["content"]
    assert [r["tool_use_id"] for r in results] == ["tu_1", "tu_2"]
    assert results[0]["is_error"] is False
    assert results[1]["is_error"] is True  # sandbox violation reported, loop continues


def test_counts_tool_calls_by_name(ctx: ToolContext) -> None:
    client = FakeClient(
        [
            tool_response(
                ("tu_1", "read_file", {"path": "app/orders.py"}),
                ("tu_2", "list_dir", {}),
            ),
            tool_response(("tu_3", "read_file", {"path": "missing.py"})),
            text_response(FINAL_JSON),
        ]
    )

    result = _run(client, ctx)

    assert result.tool_calls == {"read_file": 2, "list_dir": 1}  # failed calls count too


def test_run_tests_beyond_the_budget_is_refused(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "orders.py").write_text("x = 1\n")
    # A stand-in "test command" that accepts any arguments and succeeds.
    config = Config(test_command=f"{sys.executable} -c pass", max_test_runs=1)
    ctx = ToolContext.create(tmp_path, config)
    client = FakeClient(
        [
            tool_response(("tu_1", "run_tests", {"target": "app/orders.py"})),
            tool_response(("tu_2", "run_tests", {"target": "app/orders.py"})),
            text_response(FINAL_JSON),
        ]
    )

    result = run_agent(client, config, ctx, "system prompt", "review this")

    first = client.calls[1]["messages"][2]["content"][0]
    second = client.calls[2]["messages"][4]["content"][0]
    assert first["is_error"] is False and "exit code: 0" in first["content"]
    assert second["is_error"] is True and "limit of 1 test runs" in second["content"]
    assert result.tool_calls == {"run_tests": 2}


def test_tokens_accumulate_across_steps(ctx: ToolContext) -> None:
    client = FakeClient(
        [
            tool_response(("tu_1", "list_dir", {}), input_tokens=100, output_tokens=5),
            tool_response(("tu_2", "list_dir", {}), input_tokens=10, cache_read=200),
            text_response(FINAL_JSON, input_tokens=20, output_tokens=40),
        ]
    )

    result = _run(client, ctx)

    assert result.steps_used == 3
    assert result.input_tokens == 100 + 10 + 200 + 20
    assert result.output_tokens == 5 + 10 + 40


def test_logs_each_tool_call(ctx: ToolContext, caplog: pytest.LogCaptureFixture) -> None:
    client = FakeClient(
        [tool_response(("tu_1", "read_file", {"path": "app/orders.py"})), text_response(FINAL_JSON)]
    )

    with caplog.at_level(logging.INFO, logger="reviewbot.agent"):
        _run(client, ctx)

    tool_logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("tool=")]
    assert len(tool_logs) == 1
    assert "tool=read_file" in tool_logs[0]
    assert '"path": "app/orders.py"' in tool_logs[0]
    assert "duration_ms=" in tool_logs[0]


# --- step limit --------------------------------------------------------------------


def test_step_limit_forces_final_answer(ctx: ToolContext) -> None:
    client = FakeClient(
        [
            tool_response(("tu_1", "list_dir", {})),
            tool_response(("tu_2", "list_dir", {})),
            text_response(FINAL_JSON),
        ]
    )

    result = _run(client, ctx, max_steps=3)

    assert result.steps_used == 3
    assert "tool_choice" not in client.calls[0]
    assert "tool_choice" not in client.calls[1]
    assert client.calls[2]["tool_choice"] == {"type": "none"}
    last_user = client.calls[2]["messages"][-1]
    assert last_user["role"] == "user"
    assert last_user["content"][0]["type"] == "tool_result"
    assert last_user["content"][-1] == {"type": "text", "text": FINAL_STEP_NOTICE}


def test_step_limit_of_one_disables_tools_immediately(ctx: ToolContext) -> None:
    client = FakeClient([text_response(FINAL_JSON)])

    _run(client, ctx, max_steps=1)

    assert client.calls[0]["tool_choice"] == {"type": "none"}
    assert client.calls[0]["messages"][0]["content"][-1]["text"] == FINAL_STEP_NOTICE


def test_tool_use_after_step_limit_raises(ctx: ToolContext) -> None:
    client = FakeClient([tool_response(("tu_1", "list_dir", {}))])

    with pytest.raises(AgentError, match="after the step limit"):
        _run(client, ctx, max_steps=1)


# --- validation retry --------------------------------------------------------------


def test_invalid_json_is_retried_once_with_error(ctx: ToolContext) -> None:
    client = FakeClient([text_response("Looks good to me!"), text_response(FINAL_JSON)])

    result = _run(client, ctx)

    assert result.steps_used == 2
    retry_request = client.calls[1]
    assert retry_request["tool_choice"] == {"type": "none"}
    retry_text = retry_request["messages"][-1]["content"][0]["text"]
    assert "Validation error" in retry_text
    assert "Invalid JSON" in retry_text


def test_schema_violation_is_retried(ctx: ToolContext) -> None:
    bad = json.dumps({"summary": "x", "findings": [{"file": "a.py", "line": 0}]})
    client = FakeClient([text_response(bad), text_response(FINAL_JSON)])

    result = _run(client, ctx)

    assert result.findings[0].file == "app/orders.py"
    assert "line" in client.calls[1]["messages"][-1]["content"][0]["text"]


def test_invalid_twice_raises(ctx: ToolContext) -> None:
    client = FakeClient([text_response("nope"), text_response("still nope")])

    with pytest.raises(AgentError, match="still invalid"):
        _run(client, ctx)


# --- stop reasons ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stop_reason", "match"), [("refusal", "declined"), ("max_tokens", "max_tokens")]
)
def test_bad_stop_reasons_raise(ctx: ToolContext, stop_reason: str, match: str) -> None:
    response = text_response("{")
    response.stop_reason = stop_reason
    client = FakeClient([response])

    with pytest.raises(AgentError, match=match):
        _run(client, ctx)


# --- parsing -----------------------------------------------------------------------


def test_parse_accepts_code_fence() -> None:
    output = parse_review_output(f"```json\n{FINAL_JSON}\n```")

    assert output.summary == "One N+1 query."
