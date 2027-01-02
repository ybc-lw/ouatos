"""Dependency-free simvllm regression tests of the public and HTTP contracts."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from zipfile import ZipFile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "simvllm" / "src"))
from simvllm import LLM, SamplingParams, VERSION_TEXT
from simvllm.server import InferenceServer


class Backend:
    max_model_len = 64
    vocab_size = 128
    eos_ids = {0}

    def encode(self, text, add_special_tokens=True):
        return list(text.encode())

    def decode(self, ids, skip_special_tokens=True, prompt_ids=None):
        return bytes(i for i in ids if not skip_special_tokens or i).decode()

    def chat(self, messages, add_generation_prompt=True):
        return self.encode(messages[-1]["content"])

    def tokens(self, prompt, params, limit):
        yield from (list(b"hello END more") + [0])[:limit]

    def embed(self, ids):
        return [0.5, 0.5]


def engine(task="generate"):
    llm = LLM.__new__(LLM)
    llm._lock = threading.RLock()
    llm.model, llm.task, llm.backend, llm.max_model_len = "dummy", task, Backend(), 64
    return llm


@contextmanager
def server(llm):
    with InferenceServer(("127.0.0.1", 0), llm, ["test-model"], ["secret"]) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            thread.join()


def request(url, data=None, key="secret"):
    raw = None if data is None else json.dumps(data).encode()
    return urlopen(Request(url, raw, headers={"Authorization": f"Bearer {key}",
                                              "Content-Type": "application/json"}), timeout=5)


class Tests(unittest.TestCase):
    def test_import_and_version(self):
        from vllm import LLM as Alias, __version__
        from vllm.sampling_params import SamplingParams as ParamsAlias
        self.assertIs(Alias, LLM)
        self.assertIs(ParamsAlias, SamplingParams)
        self.assertEqual(__version__, "1.4.0")
        env = {**os.environ, "PYTHONPATH": str(REPO / "simvllm" / "src"), "PYTHONIOENCODING": "utf-8"}
        result = subprocess.check_output([sys.executable, "-B", "-m", "vllm", "--version"], env=env)
        self.assertEqual(result.decode().strip().replace("\r\n", "\n"), VERSION_TEXT)
        self.assertNotIn("torch", sys.modules)

    def test_generate(self):
        llm = engine()
        out = llm.generate(["test"], SamplingParams(n=2, stop="END"))[0]
        self.assertEqual(out.prompt_token_ids, list(b"test"))
        self.assertEqual([x.text for x in out.outputs], ["hello ", "hello "])
        self.assertEqual(out.outputs[0].finish_reason, "stop")
        chunks = list(llm.stream(list(b"test"), SamplingParams(stop="END")))
        self.assertFalse(any("END" in x.text for x in chunks))
        self.assertTrue(all(b.text.startswith(a.text) for a, b in zip(chunks, chunks[1:])))
        self.assertEqual(chunks[-1].stop_reason, "END")
        self.assertRaises(ValueError, llm.generation_limit, [1]*63, SamplingParams(max_tokens=2))

    def test_http(self):
        with server(engine()) as url:
            with request(url + "/v1/models") as response:
                self.assertEqual(json.load(response)["data"][0]["id"], "test-model")
            with self.assertRaises(HTTPError) as failure:
                request(url + "/v1/models", key="bad")
            self.assertEqual(failure.exception.code, 401)
            failure.exception.close()
            payload = {"model": "test-model", "messages": [{"role": "user", "content": "Hi"}],
                       "max_tokens": 16, "stop": "END"}
            with request(url + "/v1/chat/completions", payload) as response:
                obj = json.load(response)
                self.assertEqual(obj["choices"][0]["message"]["content"], "hello ")
                self.assertEqual(obj["usage"]["prompt_tokens"], 2)
            with request(url + "/v1/chat/completions", {**payload, "stream": True,
                         "stream_options": {"include_usage": True}}) as response:
                events = [line[6:] for line in response.read().decode().splitlines() if line.startswith("data: ")]
                self.assertEqual(events.pop(), "[DONE]")
                events = [json.loads(e) for e in events]
                self.assertEqual("".join(e["choices"][0]["delta"].get("content", "")
                                 for e in events if e["choices"]), "hello ")
                self.assertEqual(events[-1]["usage"], obj["usage"])
            with request(url + "/v1/completions", {"model": "test-model", "prompt": ["Hi", "Yo"],
                         "max_tokens": 3, "n": 2}) as response:
                self.assertEqual([c["index"] for c in json.load(response)["choices"]], list(range(4)))
            with request(url + "/tokenize", {"prompt": "Hi"}) as response:
                self.assertEqual(json.load(response)["tokens"], [72, 105])
            with request(url + "/detokenize", {"tokens": [72, 105]}) as response:
                self.assertEqual(json.load(response)["prompt"], "Hi")
            with request(url + "/v1/responses", {"model": "test-model", "input": "Hi",
                         "max_output_tokens": 3}) as response:
                self.assertEqual(json.load(response)["output"][0]["content"][0]["text"], "hel")
            with self.assertRaises(HTTPError) as failure:
                request(url + "/v1/chat/completions", {**payload, "model": "unknown"})
            self.assertEqual(failure.exception.code, 404)
            failure.exception.close()

    def test_embedding(self):
        with server(engine("embed")) as url:
            with request(url + "/v1/embeddings", {"model": "test-model", "input": ["hi", "bye"]}) as response:
                obj = json.load(response)
                self.assertEqual(obj["data"][0]["embedding"], [0.5, 0.5])
                self.assertEqual(obj["usage"]["total_tokens"], 5)

    def test_wheel(self):
        import base64
        import csv
        import tempfile
        sys.path.insert(0, str(REPO / "simvllm"))
        from build_wheel import build_wheel
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / build_wheel(tmp)
            with ZipFile(path) as wheel:
                self.assertIsNone(wheel.testzip())
                names = wheel.namelist()
                self.assertIn("vllm/__init__.py", names)
                self.assertFalse(any("/licenses/" in n for n in names))
                metadata = next(n for n in names if n.endswith("/METADATA"))
                self.assertIn("License-Expression: MIT", wheel.read(metadata).decode("utf-8"))
                self.assertNotIn("License-File:", wheel.read(metadata).decode("utf-8"))
                record = next(n for n in names if n.endswith("/RECORD"))
                for name, digest, size in csv.reader(wheel.read(record).decode().splitlines()):
                    if name != record:
                        data = wheel.read(name)
                        expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                        self.assertEqual(digest, "sha256=" + expected)
                        self.assertEqual(int(size), len(data))


if __name__ == "__main__":
    unittest.main()
