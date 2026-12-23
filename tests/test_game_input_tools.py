"""Controller tool schema, Qwen dispatch, and llama.cpp tool-JSON recovery."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ai_assistant.input_emulation import BTN_SOUTH, EV_KEY, FakeBackend, InputController
from ai_assistant.service import AssistantService
from ai_assistant.web import WebClient
from ai_assistant.web_chat import (
    GameInput,
    arguments_json,
    iter_with_tools,
    parse_tool_arguments,
    sanitize_tool_history,
    text_tool_calls,
    tool_call_json_failed,
    tool_spec,
)

PARSE_500 = {
    "error": {
        "code": 500,
        "message": (
            "Failed to parse tool call arguments as JSON: [json.exception.parse_error.101] "
            "parse error at line 1, column 14: syntax error while parsing value - invalid literal; "
            "last read: '\"actions\":[ty'"
        ),
        "type": "server_error",
    }
}
QWEN4_GAME_XML = (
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
JSON_GAME_CALL = {
    "choices": [
        {
            "delta": {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_pad",
                        "type": "function",
                        "function": {"name": "game_input", "arguments": '{"type":"press","button":"a","hold_ms":10}'},
                    }
                ]
            }
        }
    ]
}


def _serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _sse(payload: dict | str) -> bytes:
    if isinstance(payload, str):
        body = {"choices": [{"delta": {"content": payload}}]}
    else:
        body = payload
    return f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n".encode()


def _pad() -> tuple[InputController, FakeBackend, GameInput]:
    fake = FakeBackend()
    pad = InputController(fake, sleep=lambda _seconds: None)
    pad.configure({"enabled": True, "max_actions_per_turn": 12})
    pad.begin_turn()
    return pad, fake, GameInput(pad.run)


def test_game_input_schema_is_strict_and_keeps_actions() -> None:
    spec = next(item for item in tool_spec(include_web=False, include_input=True) if item["name"] == "game_input")
    params = spec["parameters"]
    assert params["type"] == "object"
    assert "properties" in params
    assert "required" in params
    props = params["properties"]
    assert props["type"]["enum"] == ["press", "hold", "release", "dpad", "stick", "trigger", "wait", "release_all"]
    assert "a" in props["button"]["enum"]
    assert props["sequence"]["type"] == "string"
    assert props["actions"]["type"] == "string"
    assert "array" not in json.dumps(props["actions"])
    assert "game_input" not in {item["name"] for item in tool_spec()}
    assert "Simulate" in spec["description"] or "controller" in spec["description"].lower()


def test_qwen_xml_and_json_parse_game_input() -> None:
    allowed = {"game_input", "look_at_screen"}
    xml = text_tool_calls(QWEN4_GAME_XML, allowed)
    assert xml[0]["name"] == "game_input"
    args = json.loads(xml[0]["arguments"])
    assert args["type"] == "press"
    assert args["button"] == "a"
    encoded = text_tool_calls(
        '<tool_call>{"name":"game_input","arguments":{"actions":[{"type":"press","button":"b"}]}}</tool_call>',
        allowed,
    )
    assert json.loads(encoded[0]["arguments"])["actions"][0]["button"] == "b"
    hidden = text_tool_calls(QWEN4_GAME_XML)
    assert hidden == []
    assert tool_call_json_failed(PARSE_500["error"]["message"])
    assert tool_call_json_failed(f"HTTP 500: {json.dumps(PARSE_500)}")


def test_flat_button_and_string_actions_still_press() -> None:
    pad, fake, _game = _pad()
    pressed = json.loads(pad.run({"button": "a", "hold_ms": 10}))
    assert pressed["ok"] is True
    sequenced = json.loads(pad.run({"actions": '[{"type":"press","button":"a","hold_ms":10}]'}))
    assert sequenced["ok"] is True
    relaxed = json.loads(pad.run({"actions": '[{"type":press,"button":a}]'}))
    assert relaxed["ok"] is True
    combo = json.loads(pad.run({"sequence": "press a; wait 5; dpad up"}))
    assert combo["ok"] is True
    keys = [event for event in fake.events if event[1] == EV_KEY and event[2] == BTN_SOUTH]
    assert keys[0][3] == 1
    pad.shutdown()


def test_llamacpp_json_tool_call_presses_the_pad(tmp_path) -> None:
    seen: list[dict] = []
    pad, fake, game = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            raw = _sse("Pressed A.") if fed else _sse(JSON_GAME_CALL)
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
                "qwen4-35b-a3b",
                threading.Event(),
                client,
                include_web=False,
                game_input=game,
            )
        )
    finally:
        server.shutdown()
        pad.shutdown()

    assert text == "Pressed A."
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH and event[3] == 1 for event in fake.events)
    tools = json.dumps(seen[0]["tools"])
    assert "game_input" in tools
    system = " ".join(str(item.get("content") or "") for item in seen[0]["messages"] if item.get("role") == "system")
    assert "CAN simulate controller inputs" in system
    assert '{"type":"press","button":"a"}' in system
    assert "game_input" in system


def test_llamacpp_qwen_xml_game_input_presses_the_pad(tmp_path) -> None:
    seen: list[dict] = []
    pad, fake, game = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            raw = _sse("Pressed A.") if fed else _sse(QWEN4_GAME_XML)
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
                [{"role": "user", "content": "tap A"}],
                "qwen4-35b-a3b",
                threading.Event(),
                client,
                include_web=False,
                game_input=game,
            )
        )
    finally:
        server.shutdown()
        pad.shutdown()

    assert text == "Pressed A."
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH for event in fake.events)
    tool_messages = [item for item in seen[-1]["messages"] if item.get("role") == "tool"]
    assert tool_messages
    assert "press" in tool_messages[0]["content"]


def test_llamacpp_tool_json_500_retries_then_succeeds(tmp_path) -> None:
    seen: list[dict] = []
    pad, fake, game = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            if len(seen) == 1:
                raw = json.dumps(PARSE_500).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            raw = _sse("Pressed A.") if fed else _sse(JSON_GAME_CALL)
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
                "qwen4-35b-a3b",
                threading.Event(),
                client,
                include_web=False,
                game_input=game,
            )
        )
    finally:
        server.shutdown()
        pad.shutdown()

    assert text == "Pressed A."
    assert len(seen) >= 2
    retry_text = " ".join(str(item.get("content") or "") for item in seen[1]["messages"])
    assert "not valid JSON" in retry_text
    assert '{"type":"press","button":"a"}' in retry_text
    assert seen[1].get("tools")
    assert seen[1].get("parse_tool_calls") is False
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH for event in fake.events)


def test_llamacpp_tool_json_500_falls_back_without_raw_error(tmp_path) -> None:
    seen: list[dict] = []
    _pad_unused, _fake, game = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            if payload.get("tools"):
                raw = json.dumps(PARSE_500).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            raw = _sse("I could not press the button this turn.")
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
                "qwen4-35b-a3b",
                threading.Event(),
                client,
                include_web=False,
                game_input=game,
            )
        )
    finally:
        server.shutdown()

    assert text == "I could not press the button this turn."
    assert "Failed to parse tool call arguments" not in text
    assert any("tools" not in item for item in seen)


def test_chat_offers_game_input_and_recovers_from_llamacpp_500(tmp_path) -> None:
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"data": [{"id": "qwen4-35b-a3b"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            if len(seen) == 1:
                raw = json.dumps(PARSE_500).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            raw = _sse("Tapped A.") if fed else _sse(JSON_GAME_CALL)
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
            host_events.append({"type": "warning", "message": message})

    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"), Host())
    fake = FakeBackend()
    service.input = InputController(fake, sleep=lambda _seconds: None)
    try:
        saved = service.save_provider(
            {
                "kind": "llamacpp",
                "name": "Local",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}",
                "default_model": "qwen4-35b-a3b",
            }
        )
        enabled = service.save_input({"enabled": True})
        assert enabled["ok"] is True
        service.save_web({"enabled": False})
        service.save_voice({"screen_capture": False})

        async def run() -> None:
            started = service.start_chat(saved["provider"]["id"], "qwen4-35b-a3b", "Press A", "req-pad", "")
            assert started["ok"] is True
            for _ in range(80):
                if any(item.get("type") in {"chat_done", "chat_error"} for item in host_events):
                    break
                await asyncio.sleep(0.05)
            await service.shutdown()

        asyncio.run(run())
    finally:
        server.shutdown()

    errors = [item for item in host_events if item.get("type") == "chat_error"]
    assert errors == []
    done = next(item for item in host_events if item.get("type") == "chat_done")
    assert done["text"] == "Tapped A."
    assert "game_input" in json.dumps(seen[0].get("tools"))
    system = " ".join(str(item.get("content") or "") for item in seen[0]["messages"] if item.get("role") == "system")
    assert "CAN simulate controller inputs" in system
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH for event in fake.events)


MALFORMED_ACTIONS = '{"actions":[type:press,button:a]}'
QWEN_RAW_COMBO = (
    "<tool_call>\n"
    '{"name":"game_input","arguments":{"actions":[type:press,button:a]}}\n'
    "</tool_call>"
)


def _history_has_invalid_arguments(messages: list[dict]) -> bool:
    for item in messages:
        for call in item.get("tool_calls") or []:
            raw = ((call.get("function") or {}).get("arguments"))
            if isinstance(raw, str):
                try:
                    json.loads(raw)
                except json.JSONDecodeError:
                    return True
    return False


def test_relaxed_qwen_actions_json_is_repaired() -> None:
    parsed = parse_tool_arguments(MALFORMED_ACTIONS)
    assert parsed["actions"][0]["type"] == "press"
    assert parsed["actions"][0]["button"] == "a"
    encoded = arguments_json(MALFORMED_ACTIONS)
    assert json.loads(encoded)["actions"][0]["button"] == "a"
    poisoned = sanitize_tool_history(
        [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "call_bad", "type": "function", "function": {"name": "game_input", "arguments": MALFORMED_ACTIONS}}
                ],
            }
        ]
    )
    assert json.loads(poisoned[0]["tool_calls"][0]["function"]["arguments"])["actions"][0]["type"] == "press"
    xml = text_tool_calls(QWEN_RAW_COMBO, {"game_input"})
    assert json.loads(xml[0]["arguments"])["actions"][0]["button"] == "a"
    assert tool_call_json_failed(f"HTTP 500: {json.dumps(PARSE_500)}")


def test_llamacpp_malformed_tool_call_still_presses_and_does_not_poison_history(tmp_path) -> None:
    seen: list[dict] = []
    pad, fake, game = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            if _history_has_invalid_arguments(payload.get("messages") or []):
                raw = json.dumps(PARSE_500).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            if fed:
                raw = _sse("Pressed A.")
            else:
                raw = _sse(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_bad",
                                            "type": "function",
                                            "function": {"name": "game_input", "arguments": MALFORMED_ACTIONS},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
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
                "qwen4-35b-a3b",
                threading.Event(),
                client,
                include_web=False,
                game_input=game,
            )
        )
    finally:
        server.shutdown()
        pad.shutdown()

    assert text == "Pressed A."
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH and event[3] == 1 for event in fake.events)
    assert all(not _history_has_invalid_arguments(item.get("messages") or []) for item in seen)
    tool_messages = [item for item in seen[-1]["messages"] if item.get("role") == "tool"]
    assert tool_messages
    assert "press" in tool_messages[0]["content"]


def test_llamacpp_actions_ty_500_recovers_raw_qwen_call_and_presses(tmp_path) -> None:
    seen: list[dict] = []
    pad, fake, game = _pad()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            if payload.get("tools") and payload.get("parse_tool_calls") is not False:
                raw = json.dumps(PARSE_500).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            fed = any(item.get("role") == "tool" for item in payload.get("messages") or [])
            raw = _sse("Pressed A.") if fed else _sse(QWEN_RAW_COMBO)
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
                "qwen4-35b-a3b",
                threading.Event(),
                client,
                include_web=False,
                game_input=game,
            )
        )
    finally:
        server.shutdown()
        pad.shutdown()

    assert text == "Pressed A."
    assert "Failed to parse tool call arguments" not in text
    assert seen[0].get("tools")
    assert any(item.get("parse_tool_calls") is False for item in seen[1:])
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH for event in fake.events)
    tool_messages = [item for request in seen for item in request.get("messages") or [] if item.get("role") == "tool"]
    assert tool_messages
    assert "press" in tool_messages[0]["content"]


def test_chat_recovers_from_poisoned_actions_history_and_presses(tmp_path) -> None:
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"data": [{"id": "qwen4-35b-a3b"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            seen.append(payload)
            if _history_has_invalid_arguments(payload.get("messages") or []):
                raw = json.dumps(PARSE_500).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            fed = sum(1 for item in payload.get("messages") or [] if item.get("role") == "tool")
            if fed == 0:
                raw = _sse(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_ok",
                                            "type": "function",
                                            "function": {
                                                "name": "game_input",
                                                "arguments": '{"type":"press","button":"a","hold_ms":10}',
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )
            elif fed == 1:
                raw = _sse(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_bad",
                                            "type": "function",
                                            "function": {"name": "game_input", "arguments": MALFORMED_ACTIONS},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )
            else:
                raw = _sse("Tapped A.")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = _serve(Handler)
    host_events: list[dict] = []
    logs: list[str] = []

    class Host:
        async def emit(self, event: str, payload: dict) -> None:
            host_events.append(payload)

        def info(self, message: str, *args: object) -> None:
            logs.append(message % args if args else message)

        def warning(self, message: str, *args: object) -> None:
            host_events.append({"type": "warning", "message": message})

    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"), Host())
    fake = FakeBackend()
    service.input = InputController(fake, sleep=lambda _seconds: None, log=service.host.info)
    try:
        saved = service.save_provider(
            {
                "kind": "llamacpp",
                "name": "Local",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}",
                "default_model": "qwen4-35b-a3b",
            }
        )
        enabled = service.save_input({"enabled": True})
        assert enabled["ok"] is True
        service.save_web({"enabled": False})
        service.save_voice({"screen_capture": False})

        async def run() -> None:
            started = service.start_chat(saved["provider"]["id"], "qwen4-35b-a3b", "Press A", "req-poison", "")
            assert started["ok"] is True
            for _ in range(80):
                if any(item.get("type") in {"chat_done", "chat_error"} for item in host_events):
                    break
                await asyncio.sleep(0.05)
            await service.shutdown()

        asyncio.run(run())
    finally:
        server.shutdown()

    errors = [item for item in host_events if item.get("type") == "chat_error"]
    assert errors == []
    done = next(item for item in host_events if item.get("type") == "chat_done")
    assert done["text"] == "Tapped A."
    presses = [event for event in fake.events if event[1] == EV_KEY and event[2] == BTN_SOUTH and event[3] == 1]
    assert len(presses) >= 2
    assert all(not _history_has_invalid_arguments(item.get("messages") or []) for item in seen)
    assert any("game_input executed" in line for line in logs)
    assert any("Virtual Xbox controller created" in line for line in logs)
