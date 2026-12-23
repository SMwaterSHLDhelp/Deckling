"""Controller-input tool offers, prompts, and JSON/XML dispatch."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ai_assistant.imageutil import encode_png
from ai_assistant.input_emulation import BTN_SOUTH, EV_KEY, FakeBackend, InputController
from ai_assistant.service import AssistantService
from ai_assistant.web import WebClient
from ai_assistant.web_chat import GameInput, ScreenCapture, iter_with_tools, text_tool_calls, tool_spec

QWEN4_XML = (
    "<tool_call>\n"
    "<function=game_input>\n"
    "<parameter=type>\n"
    "press\n"
    "</parameter>\n"
    "<parameter=button>\n"
    "a\n"
    "</parameter>\n"
    "</function>\n"
    "</tool_call>"
)
QWEN35_XML = "<tool_call>\n<function=game_input>\n<parameter=button>\na\n</parameter>\n<parameter=type>\npress\n</tool_call>"


class _Host:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def emit(self, event: str, payload: dict) -> None:
        self.events.append(payload)

    def info(self, message: str, *args: object) -> None:
        return None

    def warning(self, message: str, *args: object) -> None:
        return None


def _serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _pad() -> tuple[InputController, FakeBackend, GameInput]:
    fake = FakeBackend()
    pad = InputController(fake, sleep=lambda _seconds: None)
    pad.configure({"enabled": True})
    pad.begin_turn()
    return pad, fake, GameInput(pad.run)


def test_game_input_tool_is_gated_and_described() -> None:
    hidden = {spec["name"] for spec in tool_spec()}
    assert "game_input" not in hidden
    specs = tool_spec(include_input=True, include_web=False)
    names = {spec["name"] for spec in specs}
    assert names == {"game_input"}
    description = specs[0]["description"].lower()
    assert "simulate" in description
    assert "controller" in description
    hidden_call = text_tool_calls('<tool_call>{"name":"game_input","arguments":{"type":"press","button":"a"}}</tool_call>')
    assert hidden_call == []


def test_qwen_xml_game_input_calls_are_parsed() -> None:
    allowed = {"game_input", "look_at_screen"}
    parsed = text_tool_calls(QWEN4_XML, allowed)
    assert parsed[0]["name"] == "game_input"
    arguments = json.loads(parsed[0]["arguments"])
    assert arguments["type"] == "press"
    assert arguments["button"] == "a"
    loose = text_tool_calls(QWEN35_XML, allowed)
    assert loose[0]["name"] == "game_input"
    json_call = text_tool_calls(
        '<tool_call>{"name":"game_input","arguments":{"type":"press","button":"a"}}</tool_call>',
        allowed,
    )
    assert json_call[0]["name"] == "game_input"


def test_llamacpp_qwen4_json_game_input_presses_a(tmp_path) -> None:
    seen: list[dict] = []
    pad, fake, game_input = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            if fed:
                raw = b'data: {"choices":[{"delta":{"content":"Pressed A."}}]}\n\ndata: [DONE]\n\n'
            else:
                body = '<tool_call>{"name":"game_input","arguments":{"type":"press","button":"a","hold_ms":10}}</tool_call>'
                raw = (
                    b'data: {"choices":[{"delta":{"content":'
                    + json.dumps(body).encode()
                    + b"}}]}\n\ndata: [DONE]\n\n"
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    provider = {"kind": "llamacpp", "base_url": f"http://127.0.0.1:{server.server_address[1]}", "api_key": ""}
    try:
        client = WebClient(str(tmp_path), sleep=lambda _seconds: None)
        text = "".join(
            iter_with_tools(
                provider,
                [{"role": "user", "content": "press A"}],
                "qwen4",
                threading.Event(),
                client,
                game_input=game_input,
                include_web=False,
            )
        )
    finally:
        server.shutdown()

    assert text == "Pressed A."
    assert "game_input" in json.dumps(seen[0]["tools"])
    system = " ".join(str(item.get("content") or "") for item in seen[0]["messages"] if item.get("role") == "system")
    assert "CAN simulate" in system
    assert "game_input" in system
    keys = [event for event in fake.events if event[1] == EV_KEY and event[2] == BTN_SOUTH]
    assert keys[0][3] == 1
    assert keys[-1][3] == 0
    assert pad.public()["held"] == 0


def test_ollama_qwen4_xml_game_input_presses_a(tmp_path) -> None:
    seen: list[dict] = []
    _pad_controller, fake, game_input = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            if fed:
                body = {"message": {"role": "assistant", "content": "Pressed A."}, "done": True}
            else:
                body = {"message": {"role": "assistant", "content": QWEN4_XML}, "done": True}
            raw = (json.dumps(body) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    provider = {"kind": "ollama", "base_url": f"http://127.0.0.1:{server.server_address[1]}"}
    try:
        client = WebClient(str(tmp_path), sleep=lambda _seconds: None)
        text = "".join(
            iter_with_tools(
                provider,
                [{"role": "user", "content": "press A"}],
                "qwen4",
                threading.Event(),
                client,
                game_input=game_input,
                include_web=False,
            )
        )
    finally:
        server.shutdown()

    assert text == "Pressed A."
    assert "game_input" in json.dumps(seen[0]["tools"])
    system = " ".join(str(item.get("content") or "") for item in seen[0]["messages"] if item.get("role") == "system")
    assert "CAN simulate" in system
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH and event[3] == 1 for event in fake.events)


def test_disabled_game_control_hides_tool_and_tells_the_model(tmp_path) -> None:
    bodies: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"data": [{"id": "qwen4"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            bodies.append(json.loads(self.rfile.read(length)))
            raw = b'data: {"choices":[{"delta":{"content":"Turn on Game control in Settings."}}]}\n\ndata: [DONE]\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    host = _Host()
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"), host)
    service.input = InputController(FakeBackend(), sleep=lambda _seconds: None)
    try:
        saved = service.save_provider(
            {
                "kind": "custom",
                "name": "Local",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
                "default_model": "qwen4",
            }
        )
        service.save_web({"enabled": False})
        service.save_voice({"screen_capture": False})
        assert service._offer_input_tool(saved["provider"]) is False

        async def run() -> None:
            started = service.start_chat(saved["provider"]["id"], "qwen4", "press A", "req-off", "")
            assert started["ok"] is True
            for _ in range(50):
                if any(item.get("type") == "chat_done" for item in host.events):
                    break
                await asyncio.sleep(0.05)
            await service.shutdown()

        asyncio.run(run())
    finally:
        server.shutdown()

    assert bodies
    assert "game_input" not in json.dumps(bodies[0].get("tools") or [])
    system = " ".join(str(item.get("content") or "") for item in bodies[0]["messages"] if item.get("role") == "system")
    assert "AI game control is off" in system
    assert "Settings" in system
    assert "CAN simulate" not in system


def test_enabled_qwen4_chat_offers_game_input(tmp_path) -> None:
    bodies: list[dict] = []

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
            bodies.append(json.loads(self.rfile.read(length)))
            raw = b'data: {"choices":[{"delta":{"content":"I can press buttons."}}]}\n\ndata: [DONE]\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    host = _Host()
    fake = FakeBackend()
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"), host)
    service.input = InputController(fake, sleep=lambda _seconds: None)
    try:
        saved = service.save_provider(
            {
                "kind": "llamacpp",
                "name": "Local",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}",
                "default_model": "qwen4",
            }
        )
        enabled = service.save_input({"enabled": True})
        assert enabled["ok"] is True
        service.save_web({"enabled": False})
        assert service._offer_input_tool(service.store.get_provider(saved["provider"]["id"])) is True

        async def run() -> None:
            started = service.start_chat(saved["provider"]["id"], "qwen4", "press A", "req-on", "")
            assert started["ok"] is True
            for _ in range(50):
                if any(item.get("type") == "chat_done" for item in host.events):
                    break
                await asyncio.sleep(0.05)
            await service.shutdown()

        asyncio.run(run())
    finally:
        server.shutdown()

    assert bodies
    assert "game_input" in json.dumps(bodies[0].get("tools"))
    system = " ".join(str(item.get("content") or "") for item in bodies[0]["messages"] if item.get("role") == "system")
    assert "CAN simulate" in system
    assert "game_input" in system


def test_look_turn_with_game_control_can_press_after_seeing_the_shot(tmp_path) -> None:
    bodies: list[dict] = []
    fake = FakeBackend()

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
            payload = json.loads(self.rfile.read(length))
            bodies.append(payload)
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            if fed:
                raw = b'data: {"choices":[{"delta":{"content":"Pressed A."}}]}\n\ndata: [DONE]\n\n'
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

    server = _serve(Handler)
    host = _Host()
    png = encode_png(bytes((9, 8, 7)) * 4, 2, 2)
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"), host)
    service.input = InputController(fake, sleep=lambda _seconds: None)
    try:
        saved = service.save_provider(
            {
                "kind": "custom",
                "name": "Local",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
                "default_model": "qwen4",
            }
        )
        assert service.save_input({"enabled": True})["ok"] is True
        service.save_web({"enabled": False})
        service.screen_grabbers = [lambda _context: png]

        async def run() -> None:
            result = service.look_at_screen(
                saved["provider"]["id"],
                "qwen4",
                "press A",
                "req-look",
                "Hades",
                "",
                True,
            )
            assert result["ok"] is True
            for _ in range(80):
                if any(item.get("type") == "chat_done" for item in host.events):
                    break
                await asyncio.sleep(0.05)
            await service.shutdown()

        asyncio.run(run())
    finally:
        server.shutdown()

    assert bodies
    assert "game_input" in json.dumps(bodies[0].get("tools"))
    blob = json.dumps(bodies[0])
    assert "data:image/jpeg;base64," in blob
    system = " ".join(str(item.get("content") or "") for item in bodies[0]["messages"] if item.get("role") == "system")
    assert "CAN simulate" in system
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH and event[3] == 1 for event in fake.events)
    done = next(item for item in host.events if item.get("type") == "chat_done")
    assert done["text"] == "Pressed A."


def test_screen_tool_and_game_input_can_share_a_turn(tmp_path) -> None:
    grabbed: list[int] = []
    _pad_controller, fake, game_input = _pad()
    seen: list[dict] = []

    def grab(_arguments):
        grabbed.append(1)
        return json.dumps({"ok": True}), b"\xff\xd8jpeg"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            roles = [item.get("role") for item in payload.get("messages") or []]
            if roles.count("tool") >= 2:
                raw = b'data: {"choices":[{"delta":{"content":"Opened the door."}}]}\n\ndata: [DONE]\n\n'
            elif "tool" in roles:
                raw = (
                    b'data: {"choices":[{"delta":{"content":'
                    + json.dumps(QWEN4_XML).encode()
                    + b"}}]}\n\ndata: [DONE]\n\n"
                )
            else:
                body = '<tool_call>{"name":"look_at_screen","arguments":{}}</tool_call>'
                raw = (
                    b'data: {"choices":[{"delta":{"content":'
                    + json.dumps(body).encode()
                    + b"}}]}\n\ndata: [DONE]\n\n"
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    provider = {"kind": "llamacpp", "base_url": f"http://127.0.0.1:{server.server_address[1]}", "api_key": ""}
    try:
        client = WebClient(str(tmp_path), sleep=lambda _seconds: None)
        text = "".join(
            iter_with_tools(
                provider,
                [{"role": "user", "content": "open the door"}],
                "qwen4",
                threading.Event(),
                client,
                screen=ScreenCapture(grab),
                game_input=game_input,
                include_web=False,
                max_rounds=5,
            )
        )
    finally:
        server.shutdown()

    assert text == "Opened the door."
    assert grabbed == [1]
    tools = json.dumps(seen[0]["tools"])
    assert "look_at_screen" in tools
    assert "game_input" in tools
    system = " ".join(str(item.get("content") or "") for item in seen[0]["messages"] if item.get("role") == "system")
    assert "CAN look" in system
    assert "CAN simulate" in system
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH for event in fake.events)
