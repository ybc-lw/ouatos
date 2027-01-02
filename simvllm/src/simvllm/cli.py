"""Command line compatible with the common vllm serve usage."""
import argparse
import logging
import os
import ssl
import sys

from . import LLM, VERSION_TEXT


def parser():
    root = argparse.ArgumentParser(prog="vllm", description="simvllm: separate lightweight inference engine",
                                   allow_abbrev=False)
    root.add_argument("--version", action="store_true", help="show engine and attribution information")
    commands = root.add_subparsers(dest="command")
    serve = commands.add_parser("serve", aliases=["server"], help="start an OpenAI-compatible HTTP server",
                                allow_abbrev=False)
    serve.add_argument("model", nargs="?", help="HF model directory, model ID or GGUF file")
    serve.add_argument("--model", dest="model_option")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--served-model-name", nargs="+")
    serve.add_argument("--api-key", nargs="+")
    serve.add_argument("--ssl-keyfile")
    serve.add_argument("--ssl-certfile")
    serve.add_argument("--tokenizer")
    serve.add_argument("--dtype", default="auto", choices=["auto", "float32", "float", "float16", "half", "bfloat16"])
    serve.add_argument("--device", default="cpu")
    serve.add_argument("--max-model-len", type=int)
    serve.add_argument("--trust-remote-code", action="store_true")
    serve.add_argument("--revision")
    serve.add_argument("--download-dir")
    serve.add_argument("--seed", type=int)
    serve.add_argument("--load-format", default="auto", choices=["auto", "gguf", "safetensors", "pt"])
    serve.add_argument("--tokenizer-revision")
    serve.add_argument("--chat-template")
    serve.add_argument("--task", default="generate", choices=["auto", "generate", "embed", "embedding"])
    serve.add_argument("--runner", choices=["auto", "generate", "pooling"])
    serve.add_argument("--pooling", choices=["mean", "last"], default="mean")
    serve.add_argument("--n-threads", type=int)
    serve.add_argument("--n-gpu-layers", type=int, default=0)
    serve.add_argument("--gguf-file")
    serve.add_argument("--quantization", choices=["auto", "gguf", "bitsandbytes"])
    serve.add_argument("--tensor-parallel-size", type=int, default=1)
    serve.add_argument("--pipeline-parallel-size", type=int, default=1)
    serve.add_argument("--enforce-eager", action="store_true")
    serve.add_argument("--gpu-memory-utilization", type=float,
                       help="accepted for compatibility; simvllm does not preallocate a GPU KV cache")
    serve.add_argument("--disable-log-requests", action="store_true")
    return root


def main(argv=None):
    args = parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.version:
        try:
            print(VERSION_TEXT)
        except UnicodeEncodeError:
            sys.stdout.buffer.write((VERSION_TEXT + "\n").encode("utf-8"))
        return
    if not args.command:
        parser().print_help()
        return
    if args.model and args.model_option and args.model != args.model_option:
        parser().error("specify one model")
    model = args.model or args.model_option
    if not model:
        parser().error("a model is required")
    if not 0 <= args.port <= 65535:
        parser().error("invalid port")
    if bool(args.ssl_keyfile) != bool(args.ssl_certfile):
        parser().error("TLS requires both --ssl-keyfile and --ssl-certfile")
    if args.n_threads is not None and args.n_threads < 1:
        parser().error("--n-threads must be positive")
    logging.basicConfig(level=logging.WARNING if args.disable_log_requests else logging.INFO,
                        format="%(levelname)s: %(message)s")
    from .server import InferenceServer
    options = vars(args).copy()
    for key in ("command", "version", "model", "model_option", "host", "port", "served_model_name",
                "api_key", "ssl_keyfile", "ssl_certfile", "disable_log_requests"):
        options.pop(key)
    api_keys = args.api_key or ([os.environ["VLLM_API_KEY"]] if os.environ.get("VLLM_API_KEY") else [])
    if args.host not in ("127.0.0.1", "localhost", "::1") and not api_keys:
        logging.warning("Listening outside localhost without authentication")
    engine = LLM(model, **options)
    with InferenceServer((args.host, args.port), engine, args.served_model_name, api_keys) as server:
        tls = bool(args.ssl_certfile)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(args.ssl_certfile, args.ssl_keyfile)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        logging.warning("simvllm serving %s on %s://%s:%s/v1", model, "https" if tls else "http",
                        args.host, server.server_address[1])
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
