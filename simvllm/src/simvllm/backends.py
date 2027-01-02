"""Inference adapters. Heavy ML libraries are imported only when a model is loaded."""
from itertools import islice
from pathlib import Path
from queue import Queue
from threading import Event, Thread


def gguf_path(model, filename=None, cache_dir=None, revision=None):
    p = Path(model).expanduser()
    if p.is_file() and p.suffix.lower() == ".gguf":
        return str(p)
    if p.is_dir():
        if filename:
            file = p / filename
            if not file.is_file():
                raise ValueError(f"GGUF file not found: {file}")
            return str(file)
        candidates = sorted(p.glob("*.gguf"))
        if len(candidates) == 1 and not (p / "config.json").exists():
            return str(candidates[0])
        if len(candidates) > 1 and not (p / "config.json").exists():
            raise ValueError("multiple GGUF files; specify --gguf-file")
        return None
    if filename or (model.lower().endswith(".gguf") and model.count("/") >= 2 and not p.is_absolute()):
        if not filename:
            owner, repo, filename = model.split("/", 2)
            model = f"{owner}/{repo}"
        from huggingface_hub import hf_hub_download
        return hf_hub_download(repo_id=model, filename=filename, cache_dir=cache_dir, revision=revision)
    if p.suffix.lower() == ".gguf":
        raise FileNotFoundError(p)
    return None


def plain_chat(messages, add_generation_prompt):
    text = "\n".join(f"{m['role']}: {m['content']}" for m in messages)
    return text + ("\nassistant:" if add_generation_prompt else "")


class TransformersBackend:
    def __init__(self, model, *, tokenizer=None, dtype="auto", device="cpu", max_model_len=None,
                 trust_remote_code=False, revision=None, tokenizer_revision=None,
                 chat_template=None, task="generate", pooling="mean", n_threads=None, download_dir=None,
                 load_format="auto", quantization=None, **_):
        import torch
        from transformers import AutoModel, AutoModelForCausalLM, AutoTokenizer
        from transformers.utils import is_accelerate_available

        self.torch = torch
        if n_threads is not None:
            torch.set_num_threads(n_threads)
        self.task = task
        self.pooling = pooling
        self.device = torch.device("cuda" if device == "auto" and torch.cuda.is_available()
                                   else "cpu" if device == "auto" else device)
        if dtype not in ("auto", "float16", "bfloat16", "float32", "half", "float"):
            raise ValueError(f"unsupported dtype {dtype}")
        dtype = {"half": "float16", "float": "float32"}.get(dtype, dtype)
        torch_dtype = "auto" if dtype == "auto" else getattr(torch, dtype)
        self.tokenizer = AutoTokenizer.from_pretrained(
            tokenizer or model, trust_remote_code=trust_remote_code,
            revision=tokenizer_revision or revision, cache_dir=download_dir,
        )
        if chat_template is not None:
            self.tokenizer.chat_template = chat_template
        cls = AutoModel if task == "embed" else AutoModelForCausalLM
        options = {}
        if is_accelerate_available():
            options["device_map"] = {"": str(self.device)}
        if quantization == "bitsandbytes":
            from transformers import AutoConfig, BitsAndBytesConfig
            config = AutoConfig.from_pretrained(model, trust_remote_code=trust_remote_code,
                                                revision=revision, cache_dir=download_dir)
            options["config"] = config
            saved = getattr(config, "quantization_config", None)
            if saved is None:
                options["quantization_config"] = BitsAndBytesConfig(load_in_4bit=True)
            elif saved.get("quant_method") != "bitsandbytes":
                raise ValueError("model already uses a different quantization method")
        self.model = cls.from_pretrained(
            model, torch_dtype=torch_dtype, trust_remote_code=trust_remote_code,
            revision=revision, cache_dir=download_dir,
            use_safetensors={"safetensors": True, "pt": False}.get(load_format),
            **options,
        ).eval()
        if "device_map" not in options and self.model.device != self.device:
            self.model.to(self.device)
        config = getattr(self.model.config, "text_config", self.model.config)
        lengths = [x for x in (
            getattr(config, "max_position_embeddings", None),
            getattr(config, "n_positions", None),
            getattr(self.tokenizer, "model_max_length", None),
        ) if isinstance(x, int) and 0 < x < 10**9]
        native = min(lengths, default=4096)
        if max_model_len and max_model_len > native:
            raise ValueError(f"max_model_len exceeds model/tokenizer limit ({native})")
        self.max_model_len = max_model_len or min(native, 4096)
        generation = getattr(self.model, "generation_config", None)
        eos = getattr(generation, "eos_token_id", None)
        if eos is None:
            eos = self.tokenizer.eos_token_id
        self.eos_ids = set(eos if isinstance(eos, (list, tuple)) else [] if eos is None else [eos])
        self.vocab_size = self.model.get_input_embeddings().num_embeddings

    def encode(self, text, add_special_tokens=True):
        return self.tokenizer.encode(text, add_special_tokens=add_special_tokens)

    def decode(self, ids, skip_special_tokens=True, prompt_ids=None):
        return self.tokenizer.decode(ids, skip_special_tokens=skip_special_tokens,
                                     clean_up_tokenization_spaces=False)

    def chat(self, messages, add_generation_prompt=True):
        if not self.tokenizer.chat_template:
            return self.encode(plain_chat(messages, add_generation_prompt))
        return self.encode(self.tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=add_generation_prompt,
        ), False)

    def tokens(self, prompt, params, limit):
        import copy
        from transformers import LogitsProcessor, LogitsProcessorList, StoppingCriteria, StoppingCriteriaList

        torch, model = self.torch, self.model
        cancel = Event()
        queue = Queue()
        end = object()

        class Streamer:
            first = True

            def put(self, value):
                if self.first:
                    self.first = False
                    return
                for token in value.reshape(-1).tolist():
                    queue.put(int(token))

            def end(self):
                pass

        class Cancel(StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                return cancel.is_set()

        class Penalties(LogitsProcessor):
            def __call__(self, input_ids, scores):
                ids = input_ids[0, len(prompt):]
                if ids.numel():
                    unique, counts = torch.unique(ids, return_counts=True)
                    scores[0, unique] -= params.presence_penalty + params.frequency_penalty * counts.to(scores.dtype)
                return scores

        def worker():
            try:
                with torch.inference_mode():
                    if params.seed is not None:
                        torch.manual_seed(params.seed)
                    input_ids = torch.tensor([prompt], device=self.device, dtype=torch.long)
                    config = copy.deepcopy(model.generation_config)
                    config.max_new_tokens = limit
                    config.min_new_tokens = min(params.min_tokens, limit)
                    config.do_sample = params.temperature > 0
                    config.temperature = params.temperature if config.do_sample else 1.0
                    config.top_p = params.top_p if config.do_sample else 1.0
                    config.top_k = max(0, params.top_k) if config.do_sample else 50
                    if hasattr(config, "min_p"):
                        config.min_p = params.min_p if config.do_sample and params.min_p else None
                    config.repetition_penalty = params.repetition_penalty
                    config.num_beams, config.num_return_sequences = 1, 1
                    stop = set(params.stop_token_ids) | (set() if params.ignore_eos else self.eos_ids)
                    config.eos_token_id = sorted(stop) or None
                    if config.pad_token_id is None:
                        config.pad_token_id = next(iter(self.eos_ids), 0)
                    config.forced_eos_token_id = None
                    config.forced_bos_token_id = None
                    config.return_dict_in_generate = False
                    config.use_cache = True
                    processors = LogitsProcessorList([Penalties()] if (
                        params.presence_penalty or params.frequency_penalty) else [])
                    model.generate(input_ids=input_ids, attention_mask=torch.ones_like(input_ids),
                                   generation_config=config, streamer=Streamer(),
                                   logits_processor=processors, stopping_criteria=StoppingCriteriaList([Cancel()]))
            except BaseException as exc:
                queue.put(exc)
            finally:
                queue.put(end)

        thread = Thread(target=worker, daemon=True)
        thread.start()
        try:
            while (item := queue.get()) is not end:
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            cancel.set()
            thread.join()

    def embed(self, ids):
        torch = self.torch
        with torch.inference_mode():
            tokens = torch.tensor([ids], device=self.device, dtype=torch.long)
            hidden = self.model(input_ids=tokens, attention_mask=torch.ones_like(tokens)).last_hidden_state.float()
            vector = hidden[:, -1, :] if self.pooling == "last" else hidden.mean(dim=1)
            return torch.nn.functional.normalize(vector, dim=-1)[0].cpu().tolist()


class GGUFBackend:
    def __init__(self, path, *, max_model_len=None, n_threads=None, n_gpu_layers=0, tokenizer=None,
                 trust_remote_code=False, tokenizer_revision=None, chat_template=None, task="generate", download_dir=None,
                 **_):
        from llama_cpp import Llama, llama_cpp

        self.task = task
        self.model = Llama(model_path=path, n_ctx=max_model_len or 2048, n_threads=n_threads,
                           n_gpu_layers=n_gpu_layers, embedding=task == "embed", verbose=False)
        self.max_model_len = self.model.n_ctx()
        self.eos_ids = {self.model.token_eos()}
        self.vocab_size = self.model.n_vocab()
        # Some chat vocabularies have multiple end-of-generation tokens.
        if hasattr(llama_cpp, "llama_vocab_is_eog") and hasattr(self.model._model, "vocab"):
            self.eos_ids.update(i for i in range(self.vocab_size)
                                if llama_cpp.llama_vocab_is_eog(self.model._model.vocab, i))
        self.tokenizer = None
        self.formatter = None
        if tokenizer:
            from transformers import AutoTokenizer
            self.tokenizer = AutoTokenizer.from_pretrained(tokenizer, trust_remote_code=trust_remote_code,
                                                           revision=tokenizer_revision, cache_dir=download_dir)
            if chat_template is not None:
                self.tokenizer.chat_template = chat_template
        else:
            template = chat_template or self.model.metadata.get("tokenizer.chat_template")
            if template:
                from llama_cpp.llama_chat_format import Jinja2ChatFormatter
                self.formatter = Jinja2ChatFormatter(
                    template=template, eos_token=self.decode([self.model.token_eos()], False),
                    bos_token=self.decode([self.model.token_bos()], False),
                )

    def encode(self, text, add_special_tokens=True):
        return self.model.tokenize(text.encode(), add_bos=add_special_tokens, special=True)

    def decode(self, ids, skip_special_tokens=True, prompt_ids=None):
        return self.model.detokenize(list(ids), prev_tokens=prompt_ids,
                                     special=not skip_special_tokens).decode("utf-8", errors="replace")

    def chat(self, messages, add_generation_prompt=True):
        if self.tokenizer is not None and self.tokenizer.chat_template:
            text = self.tokenizer.apply_chat_template(messages, tokenize=False,
                                                       add_generation_prompt=add_generation_prompt)
            return self.encode(text, False)
        if self.formatter is not None:
            if not add_generation_prompt:
                raise ValueError("GGUF templates require add_generation_prompt=true")
            return self.encode(self.formatter(messages=messages).prompt, False)
        return self.encode(plain_chat(messages, add_generation_prompt))

    def tokens(self, prompt, params, limit):
        import secrets
        self.model.set_seed(params.seed if params.seed is not None else secrets.randbits(32))
        if params.min_tokens:
            raise ValueError("min_tokens is not supported by the GGUF backend")
        stream = self.model.generate(
            prompt, temp=params.temperature, top_p=params.top_p, top_k=max(0, params.top_k),
            min_p=params.min_p, repeat_penalty=params.repetition_penalty,
            presence_penalty=params.presence_penalty, frequency_penalty=params.frequency_penalty,
        )
        try:
            for token in islice(stream, limit):
                yield int(token)
        finally:
            stream.close()

    def embed(self, ids):
        text = self.decode(ids, False)
        if self.encode(text) != list(ids):
            # The native embedding API accepts text, not arbitrary token ID lists.
            text = self.decode(ids, True)
            if self.encode(text) != list(ids):
                raise ValueError("GGUF embedding tokens cannot be losslessly converted to text")
        result = self.model.embed(text, normalize=True, truncate=False)
        if not result or isinstance(result[0], list):
            raise ValueError("GGUF model must support pooled embeddings")
        return result
