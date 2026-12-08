"""Test doubles for the Anthropic client."""

import copy
from types import SimpleNamespace
from typing import Any


def _usage(input_tokens: int = 100, output_tokens: int = 10, cache_read: int = 0) -> Any:
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=cache_read,
    )


def text_response(text: str, **usage: int) -> Any:
    return SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=text)],
        usage=_usage(**usage),
    )


def tool_response(*calls: tuple[str, str, dict], **usage: int) -> Any:
    blocks = [SimpleNamespace(type="text", text="Let me look.")]
    blocks += [
        SimpleNamespace(type="tool_use", id=call_id, name=name, input=args)
        for call_id, name, args in calls
    ]
    return SimpleNamespace(stop_reason="tool_use", content=blocks, usage=_usage(**usage))


class FakeClient:
    """Returns scripted responses and records a snapshot of every request."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(copy.deepcopy(kwargs))
        if not self._responses:
            raise AssertionError("unexpected extra API call")
        return self._responses.pop(0)
