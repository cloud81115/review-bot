"""Configuration from environment variables, plus hard limits for the agent and tools."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

DEFAULT_MODEL = "claude-sonnet-5-5"


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens. Cache writes are billed at 1.25x input (5-minute TTL)."""

    input: float
    output: float
    cache_read: float

    @property
    def cache_write(self) -> float:
        return self.input * 1.25


# Used only to estimate the cost of a run in the logs. Check the pricing page when
# adding a model; unknown models simply log no cost.
PRICES: dict[str, ModelPrice] = {
    "claude-opus-5-5": ModelPrice(input=4.00, output=20.00, cache_read=0.20),
    "claude-sonnet-5-5": ModelPrice(input=2.00, output=10.00, cache_read=0.10),
    "claude-haiku-5-5": ModelPrice(input=0.10, output=0.50, cache_read=0.01),
}


@dataclass(frozen=True)
class Config:
    # None means "let the SDK resolve credentials" (env var or a stored login profile).
    anthropic_api_key: str | None = field(default=None, repr=False)
    model: str = DEFAULT_MODEL
    max_steps: int = 15
    max_output_tokens: int = 16_000
    tool_timeout_seconds: float = 10.0
    show_nits: bool = False

    # run_tests executes the PR's code, so it is opt-in: None disables the tool.
    # Example: "uv run --frozen pytest" or "python -m pytest".
    test_command: str | None = None
    test_timeout_seconds: float = 120.0
    max_test_runs: int = 3  # run_tests calls per review; tests are the slowest tool

    # Output caps that keep tool results from flooding the context window.
    read_file_max_lines: int = 300
    read_file_max_chars: int = 30_000
    read_file_max_bytes: int = 1_000_000
    search_max_results: int = 50
    list_dir_max_entries: int = 200
    test_output_max_chars: int = 10_000
    test_code_max_chars: int = 20_000


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")
    return value


def _positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if raw == "":
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


def load_config(env: Mapping[str, str] = os.environ) -> Config:
    return Config(
        anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
        model=env.get("REVIEWBOT_MODEL") or DEFAULT_MODEL,
        max_steps=_positive_int(env, "REVIEWBOT_MAX_STEPS", 15),
        max_output_tokens=_positive_int(env, "REVIEWBOT_MAX_OUTPUT_TOKENS", 16_000),
        tool_timeout_seconds=_positive_float(env, "REVIEWBOT_TOOL_TIMEOUT_SECONDS", 10.0),
        show_nits=_bool(env, "REVIEWBOT_SHOW_NITS", False),
        test_command=(env.get("REVIEWBOT_TEST_COMMAND") or "").strip() or None,
        test_timeout_seconds=_positive_float(env, "REVIEWBOT_TEST_TIMEOUT_SECONDS", 120.0),
        max_test_runs=_positive_int(env, "REVIEWBOT_MAX_TEST_RUNS", 3),
    )
