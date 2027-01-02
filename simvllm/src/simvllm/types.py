"""Public data types shared by the Python and HTTP interfaces."""
from dataclasses import dataclass, field
import math


@dataclass
class SamplingParams:
    n: int = 1
    temperature: float = 1.0
    top_p: float = 1.0
    top_k: int = -1
    min_p: float = 0.0
    max_tokens: int | None = 16
    min_tokens: int = 0
    stop: str | list[str] | None = None
    stop_token_ids: list[int] | None = None
    ignore_eos: bool = False
    seed: int | None = None
    repetition_penalty: float = 1.0
    presence_penalty: float = 0.0
    frequency_penalty: float = 0.0
    skip_special_tokens: bool = True
    include_stop_str_in_output: bool = False
    detokenize: bool = True

    def __post_init__(self):
        if type(self.n) is not int or not 1 <= self.n <= 128:
            raise ValueError("n must be an integer from 1 to 128")
        if self.max_tokens is not None and (type(self.max_tokens) is not int or self.max_tokens < 1):
            raise ValueError("max_tokens must be a positive integer")
        if type(self.min_tokens) is not int or self.min_tokens < 0 or (
            self.max_tokens is not None and self.min_tokens > self.max_tokens
        ):
            raise ValueError("invalid min_tokens")
        for name, lower, upper, inclusive in (
            ("temperature", 0, math.inf, True), ("top_p", 0, 1, False),
            ("min_p", 0, 1, True), ("repetition_penalty", 0, math.inf, False),
            ("presence_penalty", -2, 2, True), ("frequency_penalty", -2, 2, True),
        ):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value > upper or (
                value < lower if inclusive else value <= lower
            ):
                raise ValueError(f"invalid {name}")
        if type(self.top_k) is not int or self.top_k < -1:
            raise ValueError("top_k must be -1, 0, or positive")
        if self.seed is not None and (type(self.seed) is not int or not 0 <= self.seed < 2**32):
            raise ValueError("seed must be an unsigned 32-bit integer")
        for name in ("ignore_eos", "skip_special_tokens", "include_stop_str_in_output", "detokenize"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a boolean")
        self.stop = [self.stop] if isinstance(self.stop, str) else ([] if self.stop is None else self.stop)
        self.stop_token_ids = [] if self.stop_token_ids is None else self.stop_token_ids
        if not isinstance(self.stop, list) or any(not isinstance(x, str) or not x for x in self.stop):
            raise ValueError("stop must contain nonempty strings")
        if not isinstance(self.stop_token_ids, list) or any(type(x) is not int or x < 0 for x in self.stop_token_ids):
            raise ValueError("stop_token_ids must contain nonnegative integers")


@dataclass
class CompletionOutput:
    index: int
    text: str
    token_ids: list[int]
    cumulative_logprob: float | None = None
    logprobs: list | None = None
    finish_reason: str | None = None
    stop_reason: str | int | None = None


@dataclass
class RequestOutput:
    request_id: str
    prompt: str | None
    prompt_token_ids: list[int]
    outputs: list[CompletionOutput]
    finished: bool = True
    prompt_logprobs: list | None = None


@dataclass
class EmbeddingOutput:
    embedding: list[float]


@dataclass
class EmbeddingRequestOutput:
    request_id: str
    outputs: EmbeddingOutput
    prompt_token_ids: list[int] = field(default_factory=list)
    finished: bool = True
