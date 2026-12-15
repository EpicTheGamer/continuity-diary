"""Small, replaceable inference clients with a loopback-only transport."""
from __future__ import annotations

import json
import http.client
import io
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class ModelUnavailable(RuntimeError):
    pass


class GenerationCancelled(RuntimeError):
    pass


class GenerationControl:
    """Cooperative cancellation with an interrupt for a blocking loopback read."""
    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._interrupt = None

    def check(self):
        if self._event.is_set():
            raise GenerationCancelled("Response cancelled.")

    def attach(self, interrupt):
        with self._lock:
            self.check()
            self._interrupt = interrupt

    def detach(self):
        with self._lock:
            self._interrupt = None

    def cancel(self):
        with self._lock:
            self._event.set()
            if self._interrupt:
                self._interrupt()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CancellableReader(io.RawIOBase):
    """Let the HTTP parser keep its buffer while checking for cancellation on Windows."""
    def __init__(self, sock, control):
        super().__init__()
        self.control = control
        self.socket = sock
        # Keep the descriptor alive if HTTPConnection releases a close-delimited response.
        self.owner = sock.makefile("rb", buffering=0)
        self.socket.settimeout(0.2)

    def readable(self):
        return True

    def readinto(self, destination):
        deadline = time.monotonic() + 120
        while True:
            self.control.check()
            try:
                return self.socket.recv_into(destination)
            except TimeoutError:
                if time.monotonic() >= deadline:
                    raise

    def close(self):
        if not self.closed:
            self.owner.close()
        super().close()


class ResponseSocket:
    def __init__(self, sock, control):
        self.sock = sock
        self.control = control

    def makefile(self, _mode):
        return io.BufferedReader(CancellableReader(self.sock, self.control))


def local_endpoint(value: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme not in {"http", "https"} or parts.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parts.username is not None or parts.password is not None or parts.query or parts.fragment
            or parts.port is None):
        raise ValueError("Use a loopback model URL with an explicit port.")
    host = "[::1]" if parts.hostname == "::1" else "127.0.0.1"
    return urlunsplit((parts.scheme, f"{host}:{parts.port}", parts.path.rstrip("/"), "", ""))


def local_model_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,140}", value) or re.search(
        r"(^|[/:._-])cloud($|[/:._-])", value, flags=re.IGNORECASE
    ):
        raise ValueError("Choose a local model name.")
    return value


class Loopback:
    def __init__(self, url: str):
        self.url = local_endpoint(url)
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def json(self, path: str, data=None, timeout=120):
        payload = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
        req = Request(self.url + path, payload, {"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout) as response:
                raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ModelUnavailable("The local model response exceeded the size limit.")
            return json.loads(raw)
        except HTTPError as exc:
            exc.close()
            raise ModelUnavailable(f"Local inference returned HTTP {exc.code}. Check the model settings.") from None
        except (OSError, URLError, ValueError) as exc:
            raise ModelUnavailable("The local inference engine is unavailable or returned invalid data.") from exc

    def events(self, path, body, control, *, sse=False):
        endpoint = urlsplit(self.url)
        connection_type = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(endpoint.hostname, endpoint.port, timeout=120)
        connection.response_class = lambda sock, *args, **kwargs: http.client.HTTPResponse(
            ResponseSocket(sock, control), *args, **kwargs
        )
        try:
            control.check()
            connection.connect()
            connected_socket = connection.sock

            def interrupt():
                try:
                    connected_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            control.attach(interrupt)
            connection.request("POST", endpoint.path + path, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                               {"Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ModelUnavailable(f"Local inference returned HTTP {response.status}.")
                remaining = 2_000_000
                while remaining > 0:
                    control.check()
                    raw = response.readline(remaining)
                    if not raw:
                        control.check()
                        return
                    remaining -= len(raw)
                    raw = raw.strip()
                    if sse:
                        if not raw.startswith(b"data:"):
                            continue
                        raw = raw[5:].strip()
                        if raw == b"[DONE]":
                            yield None
                            return
                    if raw:
                        yield json.loads(raw)
                raise ModelUnavailable("The local response exceeded the stream size limit.")
        except (OSError, http.client.HTTPException, ValueError) as exc:
            control.check()
            raise ModelUnavailable("The local model stream disconnected or returned invalid data.") from exc
        finally:
            control.detach()
            connection.close()


def installed_ollama() -> str | None:
    local = os.environ.get("LOCALAPPDATA")
    installed = Path(local) / "Programs/Ollama/ollama.exe" if local else None
    return str(installed) if installed and installed.is_file() else shutil.which("ollama")


class ManagedOllama:
    def __init__(self, model: str, models_path: Path, executable: str | None = None, context=4096):
        self.model = local_model_name(model)
        self.models_path = models_path
        self.executable = executable or installed_ollama()
        self.context = max(2048, min(int(context), 8192))
        self.lock = threading.RLock()
        self.proc = None
        self.client = None
        self.last_metrics = {}
        self._verified = False
        self._server_ready = False

    def _start(self, control=None):
        if self.proc is not None and self.proc.poll() is None and self.client is not None:
            if not self._server_ready:
                self._wait_for_server(control)
            return
        if not self.executable:
            raise ModelUnavailable("Ollama was not found. Open Model settings to select a local engine.")
        if not self.models_path.is_dir():
            raise ModelUnavailable("The selected model directory is unavailable.")
        self._verified = False
        self._server_ready = False
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {key: value for key, value in os.environ.items()
               if not key.upper().endswith("_PROXY") and not key.upper().startswith("OLLAMA_")}
        env.update(OLLAMA_HOST=f"127.0.0.1:{port}", OLLAMA_MODELS=str(self.models_path),
                   OLLAMA_NO_CLOUD="1", OLLAMA_NUM_PARALLEL="1", OLLAMA_MAX_LOADED_MODELS="1",
                   OLLAMA_CONTEXT_LENGTH=str(self.context), OLLAMA_KEEP_ALIVE="3m", OLLAMA_NOPRUNE="1",
                   HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                   NO_PROXY="127.0.0.1,localhost,::1")
        try:
            self.proc = subprocess.Popen([self.executable, "serve"], env=env, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise ModelUnavailable("Could not start the installed Ollama executable.") from exc
        self.client = Loopback(f"http://127.0.0.1:{port}")
        self._wait_for_server(control)

    def _wait_for_server(self, control):
        for _ in range(40):
            if control is not None:
                control.check()
            if self.proc.poll() is not None:
                break
            try:
                self.client.json("/api/version", timeout=0.5)
                self._server_ready = True
                return
            except ModelUnavailable:
                time.sleep(0.15)
        self.close()
        raise ModelUnavailable("The private Ollama process could not start.")

    def check(self, control=None):
        with self.lock:
            self._start(control)
            if control is not None:
                control.check()
            if self._verified:
                return
            data = self.client.json("/api/tags", timeout=2)
            for item in data.get("models", []):
                if (self.model in (item.get("name"), item.get("model"))
                        and item.get("size", 0) > 1_000_000 and not item.get("remote_host")
                        and not item.get("remote_model")):
                    self._verified = True
                    return
            raise ModelUnavailable("The selected model is not installed locally in the configured model folder.")

    def complete(self, messages, temperature=0.2, schema=None, max_tokens=400):
        with self.lock:
            self.check()
            payload = {"model": self.model, "messages": messages, "stream": False, "think": False,
                       "options": {"num_ctx": self.context, "temperature": temperature,
                                   "num_predict": max_tokens}, "keep_alive": "3m"}
            if schema:
                payload["format"] = schema
            data = self.client.json("/api/chat", payload)
            self.last_metrics = {key: data.get(key) for key in (
                "total_duration", "load_duration", "prompt_eval_count", "eval_count", "eval_duration", "done_reason")}
            self.last_metrics["device"] = "unknown"
            try:
                models = self.client.json("/api/ps", timeout=1)
                running = next((m for m in models.get("models", []) if m.get("name") == self.model), {})
                if running.get("size"):
                    self.last_metrics["device"] = f"{running.get('size_vram', 0) / running['size']:.0%} GPU"
            except ModelUnavailable:
                pass
            return response_text(data.get("message"))

    def stream(self, messages, *, on_chunk, control, temperature=0.2, max_tokens=400, schema=None):
        with self.lock:
            self.last_metrics = {}
            control.check()
            self.check(control)
            payload = {"model": self.model, "messages": messages, "stream": True, "think": False,
                       "options": {"num_ctx": self.context, "temperature": temperature,
                                   "num_predict": max_tokens}, "keep_alive": "3m"}
            if schema:
                payload["format"] = schema
            chunks = []
            for packet in self.client.events("/api/chat", payload, control):
                control.check()
                if packet.get("error"):
                    raise ModelUnavailable("The local model reported an inference error.")
                fragment = packet.get("message", {}).get("content")
                if isinstance(fragment, str) and fragment:
                    chunks.append(fragment)
                    on_chunk(fragment)
                if packet.get("done"):
                    self.last_metrics = {key: packet.get(key) for key in (
                        "total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration",
                        "eval_count", "eval_duration", "done_reason")}
                    # Read model placement after output completes, without delaying the first token.
                    try:
                        running = self.client.json("/api/ps", timeout=1).get("models", [])
                        entry = next((item for item in running if item.get("name") == self.model), {})
                        if entry.get("size"):
                            self.last_metrics["gpu_fraction"] = round(entry.get("size_vram", 0) / entry["size"], 3)
                            self.last_metrics["model_memory_bytes"] = entry["size"]
                    except ModelUnavailable:
                        pass
                    control.check()
                    return response_text({"content": "".join(chunks)})
            raise ModelUnavailable("The local model stream ended before completing the response.")

    def close(self):
        with self.lock:
            proc, self.proc = self.proc, None
            self.client = None
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def response_text(message):
    text = message.get("content") if isinstance(message, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ModelUnavailable("The local model produced an empty response.")
    return text.strip()


class CompatibleModel:
    """Explicitly configured local OpenAI-compatible engine."""
    def __init__(self, url, model):
        self.client = Loopback(url)
        self.model = local_model_name(model)
        self.last_metrics = {}

    def check(self):
        models = self.client.json("/models", timeout=5).get("data", [])
        if not any(item.get("id") == self.model for item in models):
            raise ModelUnavailable("The configured loopback engine did not list the selected model.")

    def complete(self, messages, temperature=0.2, schema=None, max_tokens=400):
        self.check()
        payload = {"model": self.model, "messages": messages, "stream": False,
                   "temperature": temperature, "max_tokens": max_tokens}
        if schema:
            payload["response_format"] = {"type": "json_object"}
        data = self.client.json("/chat/completions", payload)
        try:
            return response_text(data["choices"][0]["message"])
        except (TypeError, KeyError, IndexError) as exc:
            raise ModelUnavailable("Unexpected response from the local inference engine.") from exc

    def stream(self, messages, *, on_chunk, control, temperature=0.2, max_tokens=400, schema=None):
        control.check()
        self.check()
        chunks = []
        payload = {"model": self.model, "messages": messages, "stream": True,
                   "temperature": temperature, "max_tokens": max_tokens}
        if schema:
            payload["response_format"] = {"type": "json_object"}
        finished = False
        try:
            for packet in self.client.events("/chat/completions", payload, control, sse=True):
                if packet is None:
                    finished = True
                    break
                choice = (packet.get("choices") or [{}])[0]
                fragment = choice.get("delta", {}).get("content")
                if isinstance(fragment, str) and fragment:
                    chunks.append(fragment)
                    on_chunk(fragment)
                finished |= bool(choice.get("finish_reason"))
        except ModelUnavailable:
            # Older compatible engines may reject streaming. Preserve their ordinary chat support.
            if chunks:
                raise
            control.check()
            answer = self.complete(messages, temperature=temperature, max_tokens=max_tokens, schema=schema)
            control.check()
            on_chunk(answer)
            return answer
        if not finished:
            raise ModelUnavailable("The compatible model stream ended early.")
        return response_text({"content": "".join(chunks)})

    def close(self):
        pass
