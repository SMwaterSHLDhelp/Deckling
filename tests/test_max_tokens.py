"""Provider-reported max output tokens, request omission, and config compatibility."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ai_assistant.providers import (
    ANTHROPIC_FALLBACK_MAX_TOKENS,
    describe_models,
    iter_text,
    list_models,
    output_limit_from_row,
    reported_max_tokens,
)
from ai_assistant.store import Store, public_provider

Responder = Callable[[str, str], tuple[int, bytes, str]]


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode()


@contextmanager
def _server(responder: Responder):
    calls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            calls.append({"method": method, "path": self.path, "body": raw})
            status, payload, content_type = responder(method, self.path)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], calls
    finally:
        server.shutdown()
        server.server_close()


def _chat(kind: str, port: int, *, key: str = "", base_path: str = "") -> tuple[list[str], str]:
    provider = {
        "kind": kind,
        "base_url": f"http://127.0.0.1:{port}{base_path}",
        "api_key": key,
        "max_tokens": 64,
    }
    models = list_models(provider)
    text = "".join(
        iter_text(
            provider,
            [{"role": "user", "content": "Hi"}],
            "chosen-model",
            threading.Event(),
        )
    )
    return models, text


def _json_body(call: dict) -> dict:
    return json.loads(call["body"].decode())


def test_output_limit_reads_common_provider_fields() -> None:
    assert output_limit_from_row({"id": "openrouter", "top_provider": {"max_completion_tokens": 16384}}) == 16384
    assert output_limit_from_row({"name": "models/gemini-2.5-flash", "outputTokenLimit": 65536}) == 65536
    assert output_limit_from_row({"id": "local", "max_output_tokens": 2048}) == 2048
    assert output_limit_from_row({"id": "compat", "max_completion_tokens": 8192}) == 8192
    assert output_limit_from_row({"id": "plain", "max_tokens": 1024}) == 1024
    assert output_limit_from_row({"id": "llama", "n_ctx": 4096}) is None
    assert output_limit_from_row({"id": "none"}) is None
    assert output_limit_from_row({"parameters": "num_ctx 2048\nnum_predict 256\n"}) == 256


def test_saved_settings_max_tokens_are_ignored_at_request_time() -> None:
    provider = {"max_tokens": 64, "model_max_tokens": {"chosen-model": 2048}}
    assert reported_max_tokens(provider, "chosen-model") == 2048
    assert reported_max_tokens({"max_tokens": 64}, "chosen-model") is None


def test_openrouter_and_gemini_discovery_store_output_limits(monkeypatch) -> None:
    def fake_request(method, url, **kwargs):  # type: ignore[no-untyped-def]
        if url.endswith("/models") and "generativelanguage" in url:
            return {
                "models": [
                    {
                        "name": "models/gemini-2.5-flash",
                        "supportedGenerationMethods": ["generateContent"],
                        "outputTokenLimit": 65536,
                    }
                ]
            }
        return {
            "data": [
                {
                    "id": "openai/gpt-4o-mini",
                    "top_provider": {"max_completion_tokens": 16384},
                    "max_completion_tokens": 16384,
                }
            ]
        }

    monkeypatch.setattr("ai_assistant.providers.request_json", fake_request)
    gemini = describe_models(
        {"kind": "gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta", "api_key": "AIza-test"}
    )
    assert gemini.limits["gemini-2.5-flash"] == 65536
    custom = describe_models({"kind": "custom", "base_url": "https://openrouter.ai/api/v1", "api_key": "sk-or-test"})
    assert custom.limits["openai/gpt-4o-mini"] == 16384


def test_ollama_show_and_llamacpp_props_supply_limits() -> None:
    def ollama(method: str, path: str) -> tuple[int, bytes, str]:
        if method == "GET" and path == "/api/tags":
            return 200, json.dumps({"models": [{"name": "llama3:latest"}]}).encode(), "application/json"
        if method == "POST" and path == "/api/show":
            payload = {"capabilities": ["completion"], "parameters": "num_predict 512\n"}
            return 200, json.dumps(payload).encode(), "application/json"
        return 404, b"missing", "text/plain"

    with _server(ollama) as (port, _calls):
        report = describe_models({"kind": "ollama", "base_url": f"http://127.0.0.1:{port}"})
    assert report.limits["llama3:latest"] == 512

    def llama(method: str, path: str) -> tuple[int, bytes, str]:
        if method == "GET" and path == "/v1/models":
            return 200, json.dumps({"data": [{"id": "qwen-test"}]}).encode(), "application/json"
        if method == "GET" and path == "/props":
            payload = {"default_generation_settings": {"n_predict": 768, "n_ctx": 4096}}
            return 200, json.dumps(payload).encode(), "application/json"
        return 404, b"missing", "text/plain"

    with _server(llama) as (port, _calls):
        report = describe_models({"kind": "llamacpp", "base_url": f"http://127.0.0.1:{port}"})
    assert report.limits["qwen-test"] == 768

    def llama_ctx_only(method: str, path: str) -> tuple[int, bytes, str]:
        if method == "GET" and path == "/v1/models":
            return 200, json.dumps({"data": [{"id": "qwen-test"}]}).encode(), "application/json"
        if method == "GET" and path == "/props":
            payload = {"default_generation_settings": {"n_predict": -1, "n_ctx": 4096}, "n_ctx": 4096}
            return 200, json.dumps(payload).encode(), "application/json"
        return 404, b"missing", "text/plain"

    with _server(llama_ctx_only) as (port, _calls):
        unlimited = describe_models({"kind": "llamacpp", "base_url": f"http://127.0.0.1:{port}"})
    assert "qwen-test" not in unlimited.limits


def test_reported_limit_is_sent_and_missing_limit_is_omitted() -> None:
    def respond(method: str, path: str) -> tuple[int, bytes, str]:
        if method == "GET" and path == "/v1/models":
            payload = {"data": [{"id": "chosen-model", "max_completion_tokens": 1234}]}
            return 200, json.dumps(payload).encode(), "application/json"
        if method == "POST" and path == "/v1/chat/completions":
            return 200, _sse({"choices": [{"delta": {"content": "hello"}}]}), "text/event-stream"
        return 404, b"missing", "text/plain"

    with _server(respond) as (port, calls):
        models, text = _chat("openai", port, key="sk-test", base_path="/v1")
    assert models == ["chosen-model"]
    assert text == "hello"
    posted = _json_body(calls[1])
    assert "max_completion_tokens" not in posted

    with _server(respond) as (port, calls):
        provider = {
            "kind": "openai",
            "base_url": f"http://127.0.0.1:{port}/v1",
            "api_key": "sk-test",
            "model_max_tokens": {"chosen-model": 1234},
        }
        text = "".join(iter_text(provider, [{"role": "user", "content": "Hi"}], "chosen-model", threading.Event()))
    assert text == "hello"
    posted = _json_body(next(call for call in calls if call["path"] == "/v1/chat/completions"))
    assert posted["max_completion_tokens"] == 1234


def test_anthropic_falls_back_when_the_provider_omits_a_limit() -> None:
    def respond(method: str, path: str) -> tuple[int, bytes, str]:
        if method == "GET" and path == "/v1/models":
            return 200, json.dumps({"data": [{"id": "claude-sonnet-4-5", "max_tokens": 8192}]}).encode(), "application/json"
        if method == "POST" and path == "/v1/messages":
            event = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}}
            return 200, _sse(event), "text/event-stream"
        return 404, b"missing", "text/plain"

    with _server(respond) as (port, calls):
        _models, text = _chat("anthropic", port, key="sk-ant-test")
    assert text == "hello"
    posted = _json_body(calls[1])
    assert posted["max_tokens"] == ANTHROPIC_FALLBACK_MAX_TOKENS

    with _server(respond) as (port, calls):
        provider = {
            "kind": "anthropic",
            "base_url": f"http://127.0.0.1:{port}",
            "api_key": "sk-ant-test",
            "model_max_tokens": {"chosen-model": 8192},
        }
        text = "".join(iter_text(provider, [{"role": "user", "content": "Hi"}], "chosen-model", threading.Event()))
    assert text == "hello"
    posted = _json_body(next(call for call in calls if call["path"] == "/v1/messages"))
    assert posted["max_tokens"] == 8192


def test_old_saved_max_tokens_still_load(tmp_path) -> None:
    store = Store(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    store.save_config(
        {
            "version": 1,
            "providers": [
                {
                    "id": "legacy",
                    "kind": "ollama",
                    "name": "Home",
                    "base_url": "http://127.0.0.1:11434",
                    "default_model": "llama3",
                    "max_tokens": 2048,
                    "api_key": "",
                }
            ],
        }
    )
    loaded = store.get_provider("legacy")
    public = public_provider(loaded)
    assert public["max_tokens"] == 2048
    updated = store.upsert_provider(
        {"id": "legacy", "kind": "ollama", "name": "Home", "base_url": "http://127.0.0.1:11434", "default_model": "llama3"}
    )
    assert updated["max_tokens"] == 2048
    store.set_model_limits("legacy", {"llama3": 4096}, ["llama3"])
    assert store.get_provider("legacy")["model_max_tokens"]["llama3"] == 4096
    bare = store.upsert_provider({"kind": "custom", "name": "New", "base_url": "http://127.0.0.1:8080/v1"})
    assert "max_tokens" not in bare
