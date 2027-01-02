# simvllm

A small, separate inference engine for ouatos that follows familiar vLLM usage patterns.
It uses the existing Python environment: PyTorch, Transformers (including Safetensors
models), Hugging Face Hub and llama-cpp-python for GGUF, instead of pulling in a second
ML stack or building native extensions. The wheel declares Accelerate and bitsandbytes as dependencies.
The relevant backend must already be installed; it is imported only when a model loads.

## Build and install

From the repository root:

```sh
python3 simvllm/build_wheel.py
python3 -m pip install assets/resources/simvllm-1.4.0-py3-none-any.whl
```

Alternatively, pip can build this pure Python package directly from the project directory.
The ouatos rootfs builder rebuilds this wheel automatically in its install-wheels step, then installs it with the other wheels from assets/resources. Do not install
simvllm alongside the actual vLLM distribution in the same environment: both expose the
vllm module and console script.

The project uses the repository root LICENSE (MIT); no separate license file is needed for the wheel builder. Edit VERSION_TEXT in src/simvllm/__init__.py to change the complete version banner.

## Serve

```sh
vllm --version
vllm serve /path/to/model --dtype bfloat16 --max-model-len 2048
vllm server /path/to/model.gguf --host 0.0.0.0 --port 8000 --api-key YOUR_KEY
vllm serve org/model --served-model-name my-model
vllm serve org/model --device cuda --quantization bitsandbytes
vllm serve org/gguf-repo --gguf-file model-Q4_K_M.gguf
```

Accelerate places Transformers weights directly on the selected device. Transformers honors
a checkpoint's saved quantization settings. Unquantized Transformers checkpoints load at
their original precision by default. To quantize one at load time, pass
`--quantization bitsandbytes` or `LLM(..., quantization="bitsandbytes")` for 4-bit inference.

Models can be existing HF model directories, Hub IDs, or local/Hub GGUF files. A directory
with exactly one GGUF and no HF config is detected automatically. HF loading uses the
installed Transformers model implementation; architecture, dtype, quantization and device
support depend on that installation. CPU is the default. GGUF defaults to a 2048-token
context; HF uses the smaller of 4096 and its declared context. Increase with
--max-model-len when appropriate. HF models use their tokenizer's chat template; GGUF
uses its embedded template or a specified --tokenizer/--chat-template. If no template
exists, a basic role-prefixed text conversation is used (not model-specific).

The HTTP listener defaults to 127.0.0.1:8000. For remote access, set --host appropriately
and use --api-key (or VLLM_API_KEY); TLS is optional via --ssl-certfile and --ssl-keyfile.
Do not expose this minimal server directly to the public Internet; put it behind a
reverse proxy with rate limits.

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="YOUR_KEY")
model = client.models.list().data[0].id
result = client.chat.completions.create(
    model=model, messages=[{"role": "user", "content": "Hello"}], max_tokens=64,
)
print(result.choices[0].message.content)
```

The OpenAI client is optional and is not a server dependency.

## Python

```python
from vllm import LLM, SamplingParams
llm = LLM(model="/path/to/model.gguf", max_model_len=2048)
params = SamplingParams(temperature=0.7, top_p=0.9, max_tokens=32)
for result in llm.generate(["Once upon a", "Hello"], params):
    print(result.outputs[0].text)
```

LLM.chat, LLM.generate, LLM.embed, SamplingParams and common output objects are available
from both simvllm and vllm. For embeddings use task="embed" (CLI --task embed or
--runner pooling). HF embeddings use mean or last-token pooling with L2 normalization;
GGUF requires a model with pooled embedding support. No model is loaded at import time.

## Compatibility scope

* GET /health, /version, /v1/models, /v1/models/{id}.
* POST /v1/completions and /v1/chat/completions: text prompts/messages, token IDs,
  multiple outputs, SSE token streaming, stop sequences, usage, sampling controls.
* POST /v1/embeddings: float/base64 vectors; /tokenize and /detokenize.
* POST /v1/responses: stateless, non-streaming text-only subset.
* vllm serve, vllm server, python -m vllm, and
  python -m vllm.entrypoints.openai.api_server --model ... .

This is not vLLM and is not a complete replacement for every endpoint, option or internal
Python interface. Inference runs one sequence at a time; there is no vLLM continuous batching,
PagedAttention, distributed/parallel execution, GPU memory reservation, LoRA serving,
multimodal generation, automatic tool calling, logprobs, audio, structured decoding,
stateful Responses API, or GGUF min_tokens support. Unsupported options are rejected
rather than quietly pretending to implement them. --enforce-eager and
--gpu-memory-utilization are accepted for CLI compatibility only; no separate
vLLM GPU engine exists. Model quality, speed and memory consumption depend on the backend.

This is a separate inference engine that follows the vLLM usage pattern; it is not vLLM itself.
vLLM™ is a trademark of The Linux Foundation.
