"""Hand-written tool-use loop for the review agent.

Flow: send the system prompt and the PR, execute any tool calls the model makes, send
the results back, and repeat until the model answers with the final JSON. On the last
allowed step the model is told to finish and tools are disabled. The final JSON is
validated with pydantic; on failure the model gets one retry with the error message.
"""

import json
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from reviewbot.config import PRICES, Config
from reviewbot.schema import ReviewOutput, ReviewResult
from reviewbot.tools import ToolContext, ToolResult, execute_tool, tool_definitions

log = logging.getLogger(__name__)

FINAL_STEP_NOTICE = (
    "You have reached the tool-call limit. Do not call any more tools. Reply now with "
    "only the final JSON object, based on what you have found so far."
)
RETRY_NOTICE = (
    "Your reply was not valid JSON for the required schema. Validation error:\n{error}\n\n"
    "Reply again with only the corrected JSON object, no prose and no code fences."
)
TEST_BUDGET_NOTICE = (
    "run_tests was not run: the limit of {limit} test runs for this review is used up. "
    "Report any remaining suspicions with your reasoning as evidence, and say they were "
    "not verified by a test."
)
_ACCEPTED_STOP_REASONS = {"end_turn", "tool_use", "stop_sequence"}
_CODE_FENCE = re.compile(r"^```(?:json)?\s*\n(.*)\n```$", re.DOTALL)


class AgentError(Exception):
    """The run could not produce a valid review."""


@dataclass
class TokenUsage:
    input_tokens: int = 0  # uncached input
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0

    def add(self, usage: Any) -> None:
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self.cache_write_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0
        self.cache_read_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens

    def estimated_cost_usd(self, model: str) -> float | None:
        price = PRICES.get(model)
        if price is None:
            return None
        return (
            self.input_tokens * price.input
            + self.cache_write_tokens * price.cache_write
            + self.cache_read_tokens * price.cache_read
            + self.output_tokens * price.output
        ) / 1_000_000


def run_agent(
    client: Any,
    config: Config,
    ctx: ToolContext,
    system_prompt: str,
    user_message: str,
) -> ReviewResult:
    """Run the review loop. `client` is an `anthropic.Anthropic` (or a test double)."""
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": [{"type": "text", "text": user_message}]}
    ]
    usage = TokenUsage()
    tool_calls: Counter[str] = Counter()
    step = 0
    started = time.monotonic()

    while True:
        step += 1
        final_step = step >= config.max_steps
        if final_step:
            messages[-1]["content"].append({"type": "text", "text": FINAL_STEP_NOTICE})
        response = _call_model(
            client, config, system_prompt, messages, usage, step, allow_tools=not final_step
        )
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            break
        if final_step:  # tools were disabled; should not happen, but never loop forever
            raise AgentError("model requested tools after the step limit")
        messages.append({"role": "user", "content": _run_tools(ctx, response.content, tool_calls)})

    try:
        output = parse_review_output(_text_of(response))
    except ValidationError as exc:
        log.warning("final answer failed validation, retrying once: %s", _short(exc))
        step += 1
        messages.append(
            {"role": "user", "content": [{"type": "text", "text": RETRY_NOTICE.format(error=exc)}]}
        )
        response = _call_model(
            client, config, system_prompt, messages, usage, step, allow_tools=False
        )
        try:
            output = parse_review_output(_text_of(response))
        except ValidationError as retry_exc:
            raise AgentError(f"final answer is still invalid after retry: {retry_exc}") from None

    cost = usage.estimated_cost_usd(config.model)
    duration = time.monotonic() - started
    log.info(
        "run finished steps=%d duration_s=%.1f input_tokens=%d (uncached=%d cache_write=%d "
        "cache_read=%d) output_tokens=%d est_cost_usd=%s findings=%d tool_calls=%s",
        step,
        duration,
        usage.total_input_tokens,
        usage.input_tokens,
        usage.cache_write_tokens,
        usage.cache_read_tokens,
        usage.output_tokens,
        f"{cost:.4f}" if cost is not None else "unknown",
        len(output.findings),
        dict(tool_calls),
    )
    return ReviewResult(
        **output.model_dump(),
        steps_used=step,
        input_tokens=usage.total_input_tokens,
        output_tokens=usage.output_tokens,
        estimated_cost_usd=cost,
        duration_seconds=round(duration, 1),
        tool_calls=dict(tool_calls),
    )


def _call_model(
    client: Any,
    config: Config,
    system_prompt: str,
    messages: list[dict[str, Any]],
    usage: TokenUsage,
    step: int,
    allow_tools: bool,
) -> Any:
    kwargs: dict[str, Any] = {
        "model": config.model,
        "max_tokens": config.max_output_tokens,
        "system": system_prompt,
        "tools": tool_definitions(config),
        "messages": messages,
        # Each step resends the whole conversation; caching makes the repeat cheap.
        "cache_control": {"type": "ephemeral"},
    }
    if not allow_tools:
        kwargs["tool_choice"] = {"type": "none"}

    started = time.monotonic()
    response = client.messages.create(**kwargs)
    elapsed_ms = (time.monotonic() - started) * 1000
    usage.add(response.usage)
    log.info(
        "step=%d stop_reason=%s input_tokens=%d cache_write=%d cache_read=%d "
        "output_tokens=%d duration_ms=%.0f",
        step,
        response.stop_reason,
        response.usage.input_tokens,
        getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
        getattr(response.usage, "cache_read_input_tokens", 0) or 0,
        response.usage.output_tokens,
        elapsed_ms,
    )

    if response.stop_reason == "refusal":
        raise AgentError("the model declined to review this change (stop_reason=refusal)")
    if response.stop_reason == "max_tokens":
        raise AgentError(
            f"response hit max_tokens={config.max_output_tokens}; "
            "raise REVIEWBOT_MAX_OUTPUT_TOKENS"
        )
    if response.stop_reason not in _ACCEPTED_STOP_REASONS:
        raise AgentError(f"unexpected stop_reason: {response.stop_reason}")
    return response


def _run_tools(
    ctx: ToolContext, content: list[Any], tool_calls: Counter[str]
) -> list[dict[str, Any]]:
    """Execute every tool call of one turn; all results go back in a single message."""
    results = []
    for block in content:
        if block.type != "tool_use":
            continue
        tool_calls[block.name] += 1
        started = time.monotonic()
        if block.name == "run_tests" and tool_calls["run_tests"] > ctx.config.max_test_runs:
            result = ToolResult(TEST_BUDGET_NOTICE.format(limit=ctx.config.max_test_runs), True)
        else:
            result = execute_tool(ctx, block.name, block.input)
        elapsed_ms = (time.monotonic() - started) * 1000
        log.info(
            "tool=%s args=%s duration_ms=%.0f is_error=%s output_chars=%d",
            block.name,
            _short(json.dumps(block.input, ensure_ascii=False)),
            elapsed_ms,
            result.is_error,
            len(result.content),
        )
        results.append(
            {
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": result.content,
                "is_error": result.is_error,
            }
        )
    return results


def _text_of(response: Any) -> str:
    return "".join(block.text for block in response.content if block.type == "text")


def parse_review_output(text: str) -> ReviewOutput:
    """Validate the model's final answer. Tolerates a surrounding ```json fence."""
    text = text.strip()
    fenced = _CODE_FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    return ReviewOutput.model_validate_json(text)


def _short(value: object, limit: int = 300) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "..."
