import pytest

from reviewbot.config import DEFAULT_MODEL, Config, load_config


def test_defaults() -> None:
    config = load_config({})

    assert config.model == DEFAULT_MODEL
    assert config.max_steps == 15
    assert config.anthropic_api_key is None


def test_reads_env() -> None:
    config = load_config(
        {
            "ANTHROPIC_API_KEY": "sk-test",
            "REVIEWBOT_MODEL": "claude-haiku-5-5",
            "REVIEWBOT_MAX_STEPS": "5",
            "REVIEWBOT_MAX_OUTPUT_TOKENS": "2000",
            "REVIEWBOT_TOOL_TIMEOUT_SECONDS": "2.5",
            "REVIEWBOT_MAX_TEST_RUNS": "1",
        }
    )

    assert config.anthropic_api_key == "sk-test"
    assert config.model == "claude-haiku-5-5"
    assert config.max_steps == 5
    assert config.max_test_runs == 1
    assert config.max_output_tokens == 2000
    assert config.tool_timeout_seconds == 2.5


@pytest.mark.parametrize("value", ["abc", "0", "-3"])
def test_rejects_invalid_ints(value: str) -> None:
    with pytest.raises(ValueError, match="REVIEWBOT_MAX_STEPS"):
        load_config({"REVIEWBOT_MAX_STEPS": value})


def test_api_key_not_in_repr() -> None:
    assert "sk-secret" not in repr(Config(anthropic_api_key="sk-secret"))


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("1", True), ("false", False), ("", False)])
def test_show_nits(raw: str, expected: bool) -> None:
    assert load_config({"REVIEWBOT_SHOW_NITS": raw}).show_nits is expected


def test_show_nits_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="REVIEWBOT_SHOW_NITS"):
        load_config({"REVIEWBOT_SHOW_NITS": "maybe"})
