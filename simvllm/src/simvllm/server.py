"""OpenAI-compatible text inference over HTTP, without a web framework."""
import base64
from contextlib import closing
from dataclasses import fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import socket
import struct
import time
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from . import __version__
from .engine import _prompt_list
from .types import SamplingParams

LOG = logging.getLogger("simvllm")
MAX_BODY = 4 * 1024 * 1024
SAMPLING_FIELDS = {field.name for field in fields(SamplingParams)}


class APIError(ValueError):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def bool_arg(data, name, default=False):
    value = data.get(name, default)
    if type(value) is not bool:
        raise APIError(f"{name} must be a boolean")
    return value


def validate_fields(data, allowed):
    unknown = set(data) - set(allowed)
    if unknown:
        raise APIError("unsupported field(s): " + ", ".join(sorted(unknown)))


def sampling(data, default_max=None):
    options = {k: v for k, v in data.items() if k in SAMPLING_FIELDS and v is not None}
    if "max_completion_tokens" in data and data["max_completion_tokens"] is not None:
        options["max_tokens"] = data["max_completion_tokens"]
    if "max_tokens" not in options:
        options["max_tokens"] = default_max
    if data.get("logprobs") not in (None, False) or data.get("top_logprobs") not in (None, 0):
        raise APIError("logprobs are not supported")
    if data.get("best_of") not in (None, options.get("n", 1)):
        raise APIError("best_of must equal n")
    if data.get("response_format") not in (None, {"type": "text"}):
        raise APIError("only text response_format is supported")
    if data.get("tools") or data.get("tool_choice") not in (None, "none") or data.get("functions"):
        raise APIError("tool calls are not supported")
    if data.get("suffix") or data.get("logit_bias"):
        raise APIError("suffix and logit_bias are not supported")
    return SamplingParams(**options)


def usage(prompt, completion=0):
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


class InferenceServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, engine, model_names=None, api_keys=None):
        self.engine = engine
        self.model_names = list(model_names or [engine.model])
        self.api_keys = [key.encode("utf-8") for key in (api_keys or []) if key]
        self.created = int(time.time())
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"simvllm/{__version__}"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(120)

    def log_message(self, format, *args):
        LOG.info("%s - %s", self.client_address[0], format % args)

    def _json(self, result, status=200):
        body = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def _error(self, error, status=400, code=None):
        kind = {400: "BadRequestError", 401: "AuthenticationError", 404: "NotFoundError",
                413: "BadRequestError", 500: "InternalServerError"}.get(status, "BadRequestError")
        self._json({"error": {"message": str(error), "type": kind, "param": None,
                             "code": code or status}}, status)

    def _authorize(self, path):
        if path == "/health" or not self.server.api_keys:
            return
        supplied = self.headers.get("Authorization", "")
        if not supplied.lower().startswith("bearer ") or not any(
            hmac.compare_digest(supplied[7:].encode(), key) for key in self.server.api_keys
        ):
            raise APIError("Invalid or missing API key", 401)

    def _body(self):
        if self.headers.get("Transfer-Encoding"):
            raise APIError("transfer encoding is not supported")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise APIError("invalid Content-Length")
        if size < 1:
            raise APIError("missing JSON body")
        if size > MAX_BODY:
            raise APIError("request body too large", 413)
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeError):
            raise APIError("invalid JSON body")
        if not isinstance(data, dict):
            raise APIError("request must be a JSON object")
        return data

    @property
    def engine(self):
        return self.server.engine

    def _model(self, data):
        model = data.get("model", self.server.model_names[0])
        if not isinstance(model, str) or model not in self.server.model_names:
            raise APIError(f"Model {str(model)[:256]!r} does not exist", 404, "model_not_found")
        return model

    def _model_card(self, name):
        return {"id": name, "object": "model", "created": self.server.created, "owned_by": "simvllm",
                "root": self.engine.model, "parent": None, "max_model_len": self.engine.max_model_len,
                "permission": []}

    def do_GET(self):
        try:
            path = urlsplit(self.path).path
            self._authorize(path)
            if path == "/health":
                self._json({})
            elif path == "/version":
                self._json({"version": __version__, "engine": "simvllm"})
            elif path == "/v1/models":
                self._json({"object": "list", "data": [self._model_card(n) for n in self.server.model_names]})
            elif path.startswith("/v1/models/"):
                self._json(self._model_card(self._model({"model": unquote(path[len("/v1/models/"):])})))
            else:
                raise APIError("Endpoint not found", 404)
        except APIError as exc:
            self._error(exc, exc.status, exc.code)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        try:
            path = urlsplit(self.path).path
            self._authorize(path)
            data = self._body()
            model = self._model(data)
            if path in ("/v1/chat/completions", "/v1/completions"):
                self._completion(data, model, path.endswith("/chat/completions"))
            elif path == "/v1/embeddings":
                self._embeddings(data, model)
            elif path in ("/tokenize", "/v1/tokenize"):
                self._tokenize(data)
            elif path in ("/detokenize", "/v1/detokenize"):
                validate_fields(data, {"model", "tokens", "skip_special_tokens"})
                self._json({"prompt": self.engine.detokenize(data.get("tokens"),
                             bool_arg(data, "skip_special_tokens", True))})
            elif path == "/v1/responses":
                self._responses(data, model)
            else:
                raise APIError("Endpoint not found", 404)
        except APIError as exc:
            self._error(exc, exc.status, exc.code)
        except (ValueError, TypeError, KeyError) as exc:
            self._error(exc)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            LOG.exception("Inference failed")
            self._error("Inference failed; see server log", 500)

    def _tokenize(self, data):
        validate_fields(data, {"model", "prompt", "messages", "add_special_tokens",
                               "add_generation_prompt", "return_token_strs"})
        if "messages" in data:
            _, ids = self.engine.prepare_chat(data["messages"], bool_arg(data, "add_generation_prompt", True))
        else:
            ids = self.engine.tokenize(data.get("prompt"), bool_arg(data, "add_special_tokens", True))
        result = {"count": len(ids), "max_model_len": self.engine.max_model_len, "tokens": ids}
        if bool_arg(data, "return_token_strs"):
            result["token_strs"] = [self.engine.detokenize([token], False) for token in ids]
        self._json(result)

    def _embeddings(self, data, model):
        validate_fields(data, {"model", "input", "encoding_format", "dimensions", "user"})
        encoding = data.get("encoding_format", "float")
        if encoding not in ("float", "base64"):
            raise APIError("invalid encoding_format")
        results = self.engine.embed(data.get("input"), use_tqdm=False)
        vectors = []
        for i, result in enumerate(results):
            vector = result.outputs.embedding
            if data.get("dimensions") not in (None, len(vector)):
                raise APIError("changing embedding dimensions is not supported")
            if encoding == "base64":
                vector = base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()
            vectors.append({"object": "embedding", "embedding": vector, "index": i})
        count = sum(len(r.prompt_token_ids) for r in results)
        self._json({"object": "list", "model": model, "data": vectors,
                    "usage": {"prompt_tokens": count, "total_tokens": count}})

    def _completion(self, data, model, chat):
        allowed = SAMPLING_FIELDS | {"model", "stream", "stream_options", "user", "logprobs",
                  "top_logprobs", "best_of", "max_completion_tokens", "response_format",
                  "tools", "tool_choice", "functions", "parallel_tool_calls", "suffix",
                  "logit_bias", "add_special_tokens", "add_generation_prompt",
                  "messages" if chat else "prompt"}
        if not chat:
            allowed.add("echo")
        validate_fields(data, allowed)
        params = sampling(data, None if chat else 16)
        streaming = bool_arg(data, "stream")
        echo = bool_arg(data, "echo")
        if params.n > 1 and chat and not isinstance(data.get("messages"), list):
            raise APIError("messages must be a conversation")
        if chat:
            prompts = [self.engine.prepare_chat(data.get("messages"), bool_arg(data, "add_generation_prompt", True))]
        else:
            prompts = [self.engine.prepare(p, bool_arg(data, "add_special_tokens", True))
                       for p in _prompt_list(data.get("prompt"))]
        for _, ids in prompts:
            self.engine.generation_limit(ids, params)
        stream_options = data.get("stream_options") or {}
        if not isinstance(stream_options, dict):
            raise APIError("stream_options must be an object")
        validate_fields(stream_options, {"include_usage"})
        include_usage = bool_arg(stream_options, "include_usage")
        request_id = ("chatcmpl-" if chat else "cmpl-") + uuid4().hex
        base = {"id": request_id, "created": int(time.time()), "model": model}
        prompt_tokens = sum(len(ids) for _, ids in prompts)
        if streaming:
            self._stream_completion(base, prompts, params, chat, echo, include_usage, prompt_tokens)
            return
        choices, completion_tokens = [], 0
        for k, (text, ids) in enumerate(prompts):
            for j in range(params.n):
                index = k * params.n + j
                for output in self.engine.stream(ids, params, j):
                    pass
                completion_tokens += len(output.token_ids)
                content = output.text
                if echo:
                    content = (text if text is not None else self.engine.detokenize(ids)) + content
                choice = {"index": index, "finish_reason": output.finish_reason, "logprobs": None,
                          "stop_reason": output.stop_reason}
                if chat:
                    choice["message"] = {"role": "assistant", "content": content}
                else:
                    choice["text"] = content
                choices.append(choice)
        self._json({**base, "object": "chat.completion" if chat else "text_completion",
                    "choices": choices, "usage": usage(prompt_tokens, completion_tokens)})

    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

    def _sse(self, data):
        message = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(f"data: {message}\n\n".encode())
        self.wfile.flush()

    def _stream_completion(self, base, prompts, params, chat, echo, include_usage, prompt_tokens):
        self._sse_start()
        base = {**base, "object": "chat.completion.chunk" if chat else "text_completion"}
        completion_tokens = 0

        def chunk(index, content=None, finish=None, role=False):
            choice = {"index": index, "finish_reason": finish, "logprobs": None}
            if chat:
                choice["delta"] = {"role": "assistant", "content": ""} if role else (
                    {"content": content} if content is not None else {})
            else:
                choice["text"] = content or ""
            self._sse({**base, "choices": [choice], **({"usage": None} if include_usage else {})})

        try:
            for k, (text, ids) in enumerate(prompts):
                for j in range(params.n):
                    index = k * params.n + j
                    if chat:
                        chunk(index, role=True)
                    if echo:
                        chunk(index, text if text is not None else self.engine.detokenize(ids))
                    previous = ""
                    with closing(self.engine.stream(ids, params, j)) as source:
                        for output in source:
                            if not output.text.startswith(previous):
                                raise RuntimeError("backend produced a non-monotonic text stream")
                            delta = output.text[len(previous):]
                            if delta:
                                chunk(index, delta)
                            previous = output.text
                            if output.finish_reason:
                                completion_tokens += len(output.token_ids)
                                chunk(index, finish=output.finish_reason)
            if include_usage:
                self._sse({**base, "choices": [], "usage": usage(prompt_tokens, completion_tokens)})
            self._sse("[DONE]")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            LOG.exception("Streaming inference failed")
            try:
                self._sse({"error": {"message": "Streaming inference failed", "type": "InternalServerError",
                                    "param": None, "code": 500}})
                self._sse("[DONE]")
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

    def _responses(self, data, model):
        """Stateless text-only subset of the Responses API."""
        validate_fields(data, {"model", "input", "instructions", "max_output_tokens", "temperature",
                               "top_p", "stream", "store", "metadata", "user"})
        if bool_arg(data, "stream"):
            raise APIError("use chat/completions for streaming; Responses streaming is not supported")
        messages = data.get("input")
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
        elif isinstance(messages, list):
            messages = [{**m, "content": [{"type": "text", "text": p.get("text", "")}
                         if isinstance(p, dict) and p.get("type") in ("input_text", "output_text") else p
                         for p in m["content"]]} if isinstance(m, dict) and isinstance(m.get("content"), list)
                         else m for m in messages]
        else:
            raise APIError("input must be text or a list of text messages")
        if data.get("instructions"):
            messages = [{"role": "system", "content": data["instructions"]}, *messages]
        params = SamplingParams(max_tokens=data.get("max_output_tokens"),
                                temperature=data.get("temperature", 1.0), top_p=data.get("top_p", 1.0))
        _, ids = self.engine.prepare_chat(messages)
        for result in self.engine.stream(ids, params):
            pass
        status = "incomplete" if result.finish_reason == "length" else "completed"
        self._json({"id": "resp_" + uuid4().hex, "object": "response", "created_at": int(time.time()),
                    "model": model, "status": status, "error": None, "instructions": data.get("instructions"),
                    "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
                    "output": [{"id": "msg_" + uuid4().hex, "type": "message", "role": "assistant", "status": status,
                                "content": [{"type": "output_text", "text": result.text, "annotations": []}]}],
                    "usage": {"input_tokens": len(ids), "output_tokens": len(result.token_ids),
                              "total_tokens": len(ids) + len(result.token_ids),
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}},
                    "tools": [], "tool_choice": "none", "parallel_tool_calls": False,
                    "temperature": params.temperature, "top_p": params.top_p, "metadata": data.get("metadata") or {}})
