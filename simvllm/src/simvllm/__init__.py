"""simvllm is a separate, lightweight inference engine, not vLLM."""
from .engine import LLM
from .types import CompletionOutput, EmbeddingOutput, EmbeddingRequestOutput, RequestOutput, SamplingParams

__version__ = "1.4.0"
__all__ = ["LLM", "SamplingParams", "CompletionOutput", "RequestOutput",
           "EmbeddingOutput", "EmbeddingRequestOutput", "__version__"]

VERSION_TEXT = """ouatos GNU/systemd/Linux 1.4.0
Copyright (c) 2026–2027 ybc-lw
This is a separate inference engine that follows the vLLM usage pattern; it is not vLLM itself.
vLLM™ is a trademark of LF Projects, LLC."""
