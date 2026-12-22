"""Qwen4 vision detection, screen-tool offers, and XML tool-call execution."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ai_assistant.service import AssistantService
from ai_assistant.vision import model_sees_images, vision_status
from ai_assistant.web import WebClient
from ai_assistant.web_chat import ScreenCapture, iter_with_tools, text_tool_calls

QWEN4_XML = (
    "<tool_call>\n"
    "<function=look_at_screen>\n"
    "<parameter=reason>\n"
    "what is on screen\n"
    "</parameter>\n"
    "</function>\n"
    "</tool_call>"
)
QWEN35_XML = "<tool_call>\n<function=look_at_screen>\n<parameter=reason>\nlook\n</tool_call>"


def test_qwen4_and_modern_qwen_names_are_vision() -> None:
    for name in (
        "qwen4",
        "qwen4-35b-a3b",
        "Qwen/Qwen4-35B-A3B",
        "qwen3.5:latest",
        "qwen3.8-flash-next",
        "qwen3-vl",
        "qwen2.5-vl",
        "qwen-vl",
    ):
        assert model_sees_images(name), name
        assert vision_status({"id": name}, None) is True
    assert vision_status({"id": "qwen4", "architecture": {"input_modalities": ["text", "image"]}}, None) is True
    assert vision_status({"modalities": {"vision": True}}, None) is True
    assert not model_sees_images("qwen2.5:latest")
    assert not model_sees_images("llama3:latest")


def test_qwen_xml_tool_calls_are_parsed() -> None:
    allowed = {"look_at_screen", "web_search"}
    parsed = text_tool_calls(QWEN4_XML, allowed)
    assert parsed[0]["name"] == "look_at_screen"
    assert json.loads(parsed[0]["arguments"])["reason"] == "what is on screen"
    loose = text_tool_calls(QWEN35_XML, allowed)
    assert loose[0]["name"] == "look_at_screen"
    json_call = text_tool_calls('<tool_call>{"name":"look_at_screen","arguments":{}}</tool_call>', allowed)
    assert json_call[0]["name"] == "look_at_screen"


def _serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_llamacpp_qwen4_chat_offers_screen_tool_and_reads_the_shot(tmp_path) -> None:
    seen: list[dict] = []
    grabbed: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.endswith("/props"):
                body = json.dumps({"modalities": {"vision": True}}).encode()
            else:
                body = json.dumps({"data": [{"id": "qwen4"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            fed = any(
                item.get("role") == "tool" or "screenshot you just took" in json.dumps(item.get("content"))
                for item in payload.get("messages") or []
            )
            if fed:
                raw = b'data: {"choices":[{"delta":{"content":"A red door."}}]}\n\ndata: [DONE]\n\n'
            else:
                raw = (
                    b'data: {"choices":[{"delta":{"content":'
                    + json.dumps(QWEN4_XML).encode()
                    + b"}}]}\n\ndata: [DONE]\n\n"
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    def grab(_arguments):
        grabbed.append(1)
        return json.dumps({"ok": True}), b"\xff\xd8jpeg"

    server = _serve(Handler)
    provider = {"kind": "llamacpp", "base_url": f"http://127.0.0.1:{server.server_address[1]}", "api_key": ""}
    try:
        client = WebClient(str(tmp_path), sleep=lambda _seconds: None)
        text = "".join(
            iter_with_tools(
                provider,
                [{"role": "user", "content": "can you see my screen?"}],
                "qwen4",
                threading.Event(),
                client,
                screen=ScreenCapture(grab),
                include_web=False,
            )
        )
    finally:
        server.shutdown()

    assert text == "A red door."
    assert grabbed == [1]
    assert "look_at_screen" in json.dumps(seen[0]["tools"])
    system = " ".join(str(item.get("content") or "") for item in seen[0]["messages"] if item.get("role") == "system")
    assert "CAN look" in system
    assert "look_at_screen" in system
    assert "data:image/jpeg;base64," in json.dumps(seen[-1])


def test_ollama_qwen4_xml_screen_tool_attaches_jpeg(tmp_path) -> None:
    seen: list[dict] = []
    grabbed: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            fed = any(item.get("images") or item.get("role") == "tool" for item in payload.get("messages") or [])
            if fed:
                body = {"message": {"role": "assistant", "content": "A red door."}, "done": True}
            else:
                body = {"message": {"role": "assistant", "content": QWEN4_XML}, "done": True}
            raw = (json.dumps(body) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    def grab(_arguments):
        grabbed.append(1)
        return json.dumps({"ok": True}), b"\xff\xd8jpeg"

    server = _serve(Handler)
    provider = {"kind": "ollama", "base_url": f"http://127.0.0.1:{server.server_address[1]}"}
    try:
        client = WebClient(str(tmp_path), sleep=lambda _seconds: None)
        text = "".join(
            iter_with_tools(
                provider,
                [{"role": "user", "content": "what is on screen"}],
                "qwen4",
                threading.Event(),
                client,
                screen=ScreenCapture(grab),
                include_web=False,
            )
        )
    finally:
        server.shutdown()

    assert text == "A red door."
    assert grabbed == [1]
    assert "look_at_screen" in json.dumps(seen[0]["tools"])
    assert any(item.get("images") for item in seen[-1]["messages"])


def test_openai_compatible_qwen4_chat_sends_screen_tool(tmp_path) -> None:
    bodies: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(
                {"data": [{"id": "qwen4", "architecture": {"input_modalities": ["text", "image"]}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            bodies.append(json.loads(self.rfile.read(length)))
            raw = b'data: {"choices":[{"delta":{"content":"I can look if needed."}}]}\n\ndata: [DONE]\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    host_events: list[dict] = []

    class Host:
        async def emit(self, event: str, payload: dict) -> None:
            host_events.append(payload)

        def info(self, message: str, *args: object) -> None:
            return None

        def warning(self, message: str, *args: object) -> None:
            return None

    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"), Host())
    try:
        saved = service.save_provider(
            {
                "kind": "custom",
                "name": "Local",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
                "default_model": "qwen4",
            }
        )
        assert service._offer_screen_tool(saved["provider"], "qwen4") is True

        async def run() -> None:
            import asyncio

            started = service.start_chat(saved["provider"]["id"], "qwen4", "Can you see my screen?", "req-qwen4", "")
            assert started["ok"] is True
            for _ in range(50):
                if any(item.get("type") == "chat_done" for item in host_events):
                    break
                await asyncio.sleep(0.05)
            await service.shutdown()

        import asyncio

        asyncio.run(run())
    finally:
        server.shutdown()

    assert bodies
    assert "look_at_screen" in json.dumps(bodies[0].get("tools"))
    system = " ".join(str(item.get("content") or "") for item in bodies[0]["messages"] if item.get("role") == "system")
    assert "CAN look" in system


def test_openrouter_image_modality_offers_screen_tool_for_unknown_name(tmp_path) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(
                {"data": [{"id": "lab/custom-vlm", "architecture": {"input_modalities": ["text", "image"]}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    try:
        saved = service.save_provider(
            {
                "kind": "hermes",
                "name": "OpenRouter",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
                "default_model": "lab/custom-vlm",
                "api_key": "sk-test",
            }
        )
        offered = service._offer_screen_tool(service.store.get_provider(saved["provider"]["id"]), "lab/custom-vlm")
    finally:
        server.shutdown()
    assert offered is True
    assert not model_sees_images("lab/custom-vlm")
