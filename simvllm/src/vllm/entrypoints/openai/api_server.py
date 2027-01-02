"""Compatibility entry point for python -m vllm.entrypoints.openai.api_server."""
import sys
from simvllm.cli import main

if __name__ == "__main__":
    main(["serve", *sys.argv[1:]])
