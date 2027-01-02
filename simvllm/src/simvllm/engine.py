"""Small synchronous engine with a serialized model and incremental decoding."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .backends import GGUFBackend, TransformersBackend, gguf_path
from .types import CompletionOutput, EmbeddingOutput, EmbeddingRequestOutput, RequestOutput, SamplingParams


def _prompt_list(prompts):
    if isinstance(prompts, (str, dict)):
        return [prompts]
    if isinstance(prompts, list) and prompts:
        if all(type(x) is int for x in prompts):
            return [prompts]
        return prompts
    raise ValueError("provide a prompt or a nonempty list of prompts")


def normalize_messages(messages):
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a nonempty list")
    result = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("system", "user", "assistant", "developer"):
            raise ValueError("only system, developer, user and assistant text messages are supported")
        content = message.get("content")
        if isinstance(content, list):
            if any(not isinstance(part, dict) or part.get("type") != "text" or
                   not isinstance(part.get("text"), str) for part in content):
                raise ValueError("only text message content is supported")
            content = "".join(part["text"] for part in content)
        if not isinstance(content, str) or message.get("tool_calls"):
            raise ValueError("only text message content is supported")
        result.append({"role": message["role"], "content": content})
    return result


class LLM:
    def __init__(self, model, *, tokenizer=None, dtype="auto", device="cpu", max_model_len=None,
                 trust_remote_code=False, revision=None, tokenizer_revision=None, chat_template=None,
                 task="generate", runner=None, pooling="mean", n_threads=None, n_gpu_layers=0,
                 gguf_file=None, quantization=None, tensor_parallel_size=1, pipeline_parallel_size=1,
                 enforce_eager=False, gpu_memory_utilization=None, download_dir=None, seed=None,
                 load_format="auto", **kwargs):
        if kwargs:
            raise TypeError("unsupported engine options: " + ", ".join(sorted(kwargs)))
        if tensor_parallel_size != 1 or pipeline_parallel_size != 1:
            raise ValueError("simvllm only supports a single process/device")
        if max_model_len is not None and (type(max_model_len) is not int or max_model_len < 2):
            raise ValueError("max_model_len must be an integer of at least 2")
        if runner == "pooling":
            task = "embed"
        elif runner not in (None, "auto", "generate"):
            raise ValueError("unsupported runner")
        if task in ("auto", None):
            task = "generate"
        if task in ("embedding", "pooling"):
            task = "embed"
        if task not in ("generate", "embed") or pooling not in ("mean", "last"):
            raise ValueError("unsupported task or pooling type")
        if quantization not in (None, "gguf", "auto", "bitsandbytes"):
            raise ValueError(f"unsupported quantization: {quantization}")
        if load_format not in ("auto", "gguf", "safetensors", "pt"):
            raise ValueError("unsupported load_format")
        if n_threads is not None and (type(n_threads) is not int or n_threads < 1):
            raise ValueError("n_threads must be positive")
        if seed is not None:
            SamplingParams(seed=seed)
        self.seed = seed
        self.model = str(model)
        self.task = task
        self._lock = RLock()
        if chat_template is not None:
            try:
                p = Path(chat_template)
                if p.is_file():
                    chat_template = p.read_text(encoding="utf-8")
            except OSError:
                pass  # an inline template can exceed filesystem name limits
        path = gguf_path(self.model, gguf_file, download_dir, revision)
        if path and quantization == "bitsandbytes":
            raise ValueError("bitsandbytes requires a Transformers model")
        if (quantization == "gguf" or load_format == "gguf") and path is None:
            raise ValueError("GGUF quantization requires a GGUF model file")
        if path and load_format in ("pt", "safetensors"):
            raise ValueError("load_format conflicts with the GGUF model")
        options = dict(tokenizer=tokenizer, dtype=dtype, device=device, max_model_len=max_model_len,
                       trust_remote_code=trust_remote_code, revision=revision, tokenizer_revision=tokenizer_revision,
                       chat_template=chat_template, task=task, pooling=pooling, n_threads=n_threads,
                       n_gpu_layers=n_gpu_layers, download_dir=download_dir, load_format=load_format)
        self.backend = GGUFBackend(path, **options) if path else TransformersBackend(
            self.model, quantization=quantization, **options)
        self.max_model_len = self.backend.max_model_len

    def get_tokenizer(self):
        return self.backend.tokenizer or self.backend.model

    def tokenize(self, text, add_special_tokens=True):
        if not isinstance(text, str):
            raise ValueError("prompt must be a string")
        with self._lock:
            return self.backend.encode(text, add_special_tokens)

    def detokenize(self, ids, skip_special_tokens=True):
        self._validate_ids(ids, allow_empty=True)
        with self._lock:
            return self.backend.decode(ids, skip_special_tokens)

    def _validate_ids(self, ids, allow_empty=False):
        if not isinstance(ids, list) or (not ids and not allow_empty) or any(
            type(x) is not int or not 0 <= x < self.backend.vocab_size for x in ids
        ):
            raise ValueError("invalid token ID sequence")

    def prepare(self, prompt, add_special_tokens=True):
        if isinstance(prompt, dict):
            if "prompt_token_ids" in prompt:
                prompt = prompt["prompt_token_ids"]
            else:
                prompt = prompt.get("prompt")
        if isinstance(prompt, str):
            ids = self.tokenize(prompt, add_special_tokens)
            text = prompt
        else:
            ids = prompt
            text = None
        self._validate_ids(ids)
        if len(ids) > self.max_model_len:
            raise ValueError(f"prompt exceeds context length {self.max_model_len}")
        return text, list(ids)

    def prepare_chat(self, messages, add_generation_prompt=True):
        with self._lock:
            ids = self.backend.chat(normalize_messages(messages), add_generation_prompt)
        return self.prepare(ids)

    def generation_limit(self, ids, params):
        if self.task != "generate":
            raise ValueError("model was loaded for embeddings, not generation")
        remaining = self.max_model_len - len(ids)
        if remaining < 1:
            raise ValueError("prompt leaves no room for generation")
        if params.max_tokens is not None and params.max_tokens > remaining:
            raise ValueError(f"requested {params.max_tokens} new tokens, but only {remaining} fit in the context")
        limit = remaining if params.max_tokens is None else params.max_tokens
        if params.min_tokens > limit:
            raise ValueError("min_tokens exceeds available context length")
        if any(x >= self.backend.vocab_size for x in params.stop_token_ids):
            raise ValueError("invalid stop token ID")
        return limit

    def stream(self, ids, params, index=0):
        """Yield cumulative CompletionOutput snapshots; final snapshot has finish_reason."""
        limit = self.generation_limit(ids, params)
        if params.seed is None and getattr(self, "seed", None) is not None:
            params = replace(params, seed=self.seed)
        if params.seed is not None and index:
            params = replace(params, seed=(params.seed + index) % (2**32))
        stop_ids = set(params.stop_token_ids)
        if not params.ignore_eos:
            stop_ids.update(self.backend.eos_ids)
        generated, visible = [], ""
        full = ""
        reason, stop_reason = "length", None
        with self._lock, closing(self.backend.tokens(ids, params, limit)) as source:
            for token in source:
                generated.append(token)
                if token in stop_ids and len(generated) >= params.min_tokens:
                    reason, stop_reason = "stop", token if token in params.stop_token_ids else None
                    break
                full = self.backend.decode(generated, params.skip_special_tokens, ids) if (
                    params.detokenize or params.stop) else ""
                matches = [(full.find(s, len(visible)), s) for s in params.stop
                           if full.find(s, len(visible)) >= 0]
                if matches and len(generated) >= params.min_tokens:
                    position, stop_reason = min(matches, key=lambda pair: pair[0])
                    full = full[:position + (len(stop_reason) if params.include_stop_str_in_output else 0)]
                    reason = "stop"
                    break
                # Never send a possibly incomplete UTF-8 character or stop string to the client.
                safe = full.rstrip("\ufffd")
                keep = max((i for s in params.stop for i in range(1, len(s)) if safe.endswith(s[:i])), default=0)
                safe = safe[:-keep] if keep else safe
                if params.detokenize and safe.startswith(visible) and safe != visible:
                    visible = safe
                    yield CompletionOutput(index, visible, list(generated))
        yield CompletionOutput(index, full if params.detokenize else "", list(generated),
                               finish_reason=reason, stop_reason=stop_reason)

    def generate(self, prompts, sampling_params=None, *, use_tqdm=True):
        prompts = _prompt_list(prompts)
        if isinstance(sampling_params, list) and len(sampling_params) != len(prompts):
            raise ValueError("one SamplingParams is required per prompt")
        results = []
        for i, prompt in enumerate(prompts):
            params = sampling_params[i] if isinstance(sampling_params, list) else sampling_params
            params = params if params is not None else SamplingParams()
            text, ids = self.prepare(prompt)
            outputs = []
            for j in range(params.n):
                for output in self.stream(ids, params, j):
                    pass
                outputs.append(output)
            results.append(RequestOutput(uuid4().hex, text, ids, outputs))
        return results

    def chat(self, messages, sampling_params=None, *, use_tqdm=True, add_generation_prompt=True):
        groups = [messages] if isinstance(messages, list) and messages and isinstance(messages[0], dict) else messages
        if not isinstance(groups, list) or not groups:
            raise ValueError("provide a conversation or list of conversations")
        prompts = [{"prompt_token_ids": self.prepare_chat(group, add_generation_prompt)[1]} for group in groups]
        return self.generate(prompts, sampling_params, use_tqdm=use_tqdm)

    def embed(self, prompts, *, use_tqdm=True):
        if self.task != "embed":
            raise ValueError("load the model with task='embed' or --runner pooling")
        results = []
        for prompt in _prompt_list(prompts):
            _, ids = self.prepare(prompt)
            with self._lock:
                vector = self.backend.embed(ids)
            results.append(EmbeddingRequestOutput(uuid4().hex, EmbeddingOutput(vector), ids))
        return results
