"""Data model for review findings.

`ReviewOutput` is the JSON the model must produce. `ReviewResult` adds the run metrics
that only the agent loop knows (steps, tokens).
"""

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Finding(BaseModel):
    file: str = Field(min_length=1)
    line: int = Field(ge=1, description="Line number in the NEW version of the file.")
    severity: Literal["high", "medium", "low"]
    type: Literal["bug", "question", "nit"]
    rule_id: str | None = None
    message: str = Field(min_length=1)
    suggestion: str | None = Field(
        default=None,
        description="Replacement code for exactly this line (bugs only).",
    )
    evidence: str | None = None

    @model_validator(mode="after")
    def _suggestion_only_for_bugs(self) -> "Finding":
        if self.suggestion is not None and self.type != "bug":
            raise ValueError("suggestion is only allowed when type is 'bug'")
        return self


class ReviewOutput(BaseModel):
    summary: str
    findings: list[Finding]


class ReviewResult(ReviewOutput):
    steps_used: int
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float | None = None  # None when the model has no known price
    duration_seconds: float = 0.0
    tool_calls: dict[str, int] = Field(default_factory=dict)  # tool name -> times called
