"""Let a chat model call web_search and fetch_page, streaming the text it produces."""

from __future__ import annotations

import base64
import json
import re
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from typing import Any

from .http_util import HttpError, iter_lines, join_url
from .providers import (
    ANTHROPIC_VERSION,
    _auth_headers,
    _base,
    _gemini_headers,
    _llamacpp_default_model,
    _openai_root,
    anthropic_max_tokens,
    apply_gemini_max_tokens,
    apply_ollama_max_tokens,
    apply_openai_max_tokens,
    require_credentials,
)
from .sse import iter_json_lines, iter_sse_json
from .vision import keeps_multiple_images, retain_latest_image
from .web import WebClient

TOOL_KINDS = {"openai", "anthropic", "gemini", "xai", "ollama", "llamacpp", "hermes", "custom"}
_MAX_ROUNDS = 3
_HINT = (
    "You can call web_search and fetch_page when a fact about the game would help. "
    "Prefer Fandom or wiki.gg, PCGamingWiki, Steam guides, and the Steam store."
)
_SCREEN_HINT = (
    "You CAN look at the user's Steam Deck screen. "
    "Call look_at_screen whenever the question depends on what is currently displayed, "
    "including when they ask what you see, what is on screen, or how to do what they see. "
    "Do not say you cannot see the screen. Call look_at_screen and answer from the screenshot. "
    "The app shows a Taking photo banner before it captures, so the shot is never silent."
)
_INPUT_HINT = (
    "You CAN simulate controller inputs on a virtual Steam Deck controller. "
    "Call game_input to press buttons, tap the D-pad, move sticks, pull triggers, wait, or run a short combo. "
    "Prefer a flat object or a simple sequence string. Quote every key and every string. "
    'One button: {"type":"press","button":"a"} '
    'Short combo: {"sequence":"press a; wait 200; dpad up"} '
    "Buttons are a, b, x, y, lb, rb, start, back, ls, rs. "
    "Use short actions, then look_at_screen again when you need to see the result. "
    "Release held buttons when a move is done. Stop if the person asks you to stop."
)
_PLAY_HINT = (
    "The person asked you to play. Look at the screen, send a few game_input actions, look again, "
    "and keep going until the goal is done, the step limit is reached, or they stop you. "
    "Say when you are done. Do not hold buttons across turns."
)
_TOOL_JSON_RETRY = (
    "The last tool call was not valid JSON, so it was not run. "
    "Call the tool again with a JSON object only. Quote every key and string. "
    'For a controller press use {"type":"press","button":"a"} '
    'or {"sequence":"press a"}.'
)
_ACTION_TYPES = ["press", "hold", "release", "dpad", "stick", "trigger", "wait", "release_all"]
_BUTTONS = ["a", "b", "x", "y", "lb", "rb", "start", "back", "ls", "rs"]
_DPAD = ["up", "down", "left", "right", "upleft", "upright", "downleft", "downright", "neutral"]

Executor = Callable[[str, dict[str, Any]], str]
Status = Callable[[str], None]


class ToolsUnsupported(Exception):
    """The provider rejected the tools field. The caller streams a normal reply instead."""


def tool_spec(*, include_web: bool = True, include_screen: bool = False, include_input: bool = False) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    if include_web:
        specs.extend(
            [
                {
                    "name": "web_search",
                    "description": "Search the web. Use the game name plus what you need to know.",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
                {
                    "name": "fetch_page",
                    "description": (
                        "Read one public page and return its title and structured text. "
                        "Pass query or focus with the fact you need so long wiki pages keep the relevant sections."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "query": {"type": "string"},
                            "focus": {"type": "string"},
                        },
                        "required": ["url"],
                    },
                },
            ]
        )
    if include_screen:
        specs.append(
            {
                "name": "look_at_screen",
                "description": (
                    "Take a screenshot of the Steam Deck and look at it. "
                    "Use this when the person asks what is on screen or how to do what they see."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "required": [],
                },
            }
        )
    if include_input:
        specs.append(_game_input_spec())
    return specs


def _game_input_action_properties() -> dict[str, Any]:
    return {
        "type": {
            "type": "string",
            "enum": list(_ACTION_TYPES),
            "description": "Action kind. Use press for a tap.",
        },
        "button": {
            "type": "string",
            "enum": list(_BUTTONS),
            "description": "Controller button for press, hold, or release.",
        },
        "direction": {
            "type": "string",
            "enum": list(_DPAD),
            "description": "D-pad direction when type is dpad.",
        },
        "stick": {
            "type": "string",
            "enum": ["left", "right"],
            "description": "Which stick to move when type is stick.",
        },
        "trigger": {
            "type": "string",
            "enum": ["left", "right"],
            "description": "Which trigger to pull when type is trigger.",
        },
        "x": {"type": "number", "description": "Stick X from -1 to 1."},
        "y": {"type": "number", "description": "Stick Y from -1 to 1."},
        "value": {"type": "number", "description": "Trigger amount from 0 to 1."},
        "hold_ms": {"type": "integer", "description": "How long to hold, in milliseconds."},
        "ms": {"type": "integer", "description": "Wait time in milliseconds when type is wait."},
    }


def _game_input_spec() -> dict[str, Any]:
    properties = _game_input_action_properties()
    properties["sequence"] = {
        "type": "string",
        "description": (
            "Short combo as plain text. Example: press a; wait 200; dpad up. "
            "Use this instead of a nested actions array."
        ),
    }
    properties["actions"] = {
        "type": "string",
        "description": (
            "Optional combo. Prefer sequence. A JSON list is still accepted if the model sends one. "
            'Example: press a; wait 200; dpad up'
        ),
    }
    return {
        "name": "game_input",
        "description": (
            "Simulate Steam Deck controller input in the running game. "
            "Send one action as a flat object, or a short sequence string. "
            'Flat example: {"type":"press","button":"a"}. '
            'Sequence example: {"sequence":"press a; wait 200; dpad up"}. '
            "Buttons: a, b, x, y, lb, rb, start, back, ls, rs. "
            "Keyboard and mouse work only when that option is on."
        ),
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": [],
        },
    }


class ScreenCapture:
    """Runs the screenshot grab and keeps the JPEG for the next model turn."""

    def __init__(self, grab: Callable[[dict[str, Any]], tuple[str, bytes | None]]) -> None:
        self.grab = grab
        self._image: bytes | None = None

    def run(self, arguments: dict[str, Any]) -> str:
        text, image = self.grab(arguments)
        self._image = image
        return text

    def take(self) -> bytes | None:
        image = self._image
        self._image = None
        return image


class GameInput:
    """Runs one game_input tool call through the opt-in controller."""

    def __init__(self, run: Callable[[dict[str, Any]], str]) -> None:
        self.run = run


_TOOL_TAG = re.compile(r"<(?:tool_call|function_call)>\s*(.*?)\s*</(?:tool_call|function_call)>", re.I | re.S)
_FUNCTION_NAME = re.compile(r"<function\s*=\s*['\"]?([A-Za-z0-9_.-]+)", re.I)
_PARAMETER = re.compile(
    r"<parameter\s*=\s*['\"]?([A-Za-z0-9_.-]+)['\"]?\s*>(.*?)(?=(?:</parameter>)|<parameter\s*=|</function>|$)",
    re.I | re.S,
)
_INTENT = re.compile(
    r"(look(?:ing)? (?:it |this |that |them )?up"
    r"|let me (?:search|look)"
    r"|i(?:'|’)ll (?:search|look)"
    r"|i will (?:search|look)"
    r"|search(?:ing)? the web)",
    re.I,
)


def _coerce_argument(raw: str) -> Any:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _payload_from_tool_blob(blob: str) -> dict[str, Any]:
    """JSON tool tags, plus Qwen3.5/Qwen4 XML: <function=name><parameter=key>value."""
    payload = _loads(blob)
    if payload.get("name") or isinstance(payload.get("function"), dict):
        return payload
    name_match = _FUNCTION_NAME.search(blob or "")
    if not name_match:
        return payload
    arguments: dict[str, Any] = {}
    for match in _PARAMETER.finditer(blob or ""):
        arguments[match.group(1)] = _coerce_argument(match.group(2))
    return {"name": name_match.group(1), "arguments": arguments}


def text_tool_calls(blob: str, allowed: set[str] | None = None) -> list[dict[str, str]]:
    """Qwen and Hermes put calls in `<tool_call>` tags instead of tool_calls."""
    found: list[dict[str, str]] = []
    source = blob or ""
    bodies = [match.group(1) for match in _TOOL_TAG.finditer(source)]
    if not bodies and _FUNCTION_NAME.search(source):
        bodies = [source]
    names = allowed or {"web_search", "fetch_page"}
    for body in bodies:
        payload = _payload_from_tool_blob(body)
        name = str(payload.get("name") or "")
        arguments: Any = payload.get("arguments", payload.get("parameters", payload.get("args")))
        function = payload.get("function")
        if isinstance(function, dict):
            name = name or str(function.get("name") or "")
            if arguments is None:
                arguments = function.get("arguments")
        if name not in names:
            continue
        found.append({"id": f"text_{len(found)}", "name": name, "arguments": arguments_json(arguments)})
    return found


def wants_lookup(text: str) -> bool:
    for match in _INTENT.finditer(text or ""):
        window = (text or "")[max(0, match.start() - 20) : match.start()].lower()
        if re.search(r"\b(not|don't|dont|won't|wont|without)\b", window):
            continue
        return True
    return False


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for item in reversed(messages):
        if item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()[:300]
    return ""


def run_tool(client: WebClient, name: str, arguments: dict[str, Any]) -> str:
    if name == "web_search":
        results = client.search(str(arguments.get("query") or ""))
        payload: dict[str, Any] = {"results": results}
        if client.last_error and not results:
            payload["error"] = client.last_error
        return json.dumps(payload, ensure_ascii=False)[:4000]
    if name == "fetch_page":
        page = client.fetch_page(
            str(arguments.get("url") or ""),
            query=str(arguments.get("query") or ""),
            focus=str(arguments.get("focus") or ""),
        )
        payload = {"url": page.get("url"), "title": page.get("title"), "text": page.get("text")}
        return json.dumps(payload, ensure_ascii=False)[:8000]
    return json.dumps({"error": "Unknown tool"})


_UNQUOTED_KEY = re.compile(r'([{\[,]\s*)([A-Za-z_][\w]*)\s*:')
_BARE_VALUE = re.compile(r':\s*([A-Za-z_][\w\-]*)\s*([,}\]])')
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
_ARRAY_BODY = re.compile(r"\[([^\[\]]*)\]")
_LOOSE_FIELD = re.compile(
    r"""["']?(type|action|button|direction|stick|trigger|sequence|key|x|y|value|hold_ms|ms)["']?\s*[:=]\s*["']?([^,"'\]\}\s]+)""",
    re.I,
)


def repair_jsonish(raw: str) -> str:
    """Turn Qwen-style unquoted tool arguments into JSON llama.cpp can parse."""
    text = str(raw or "").strip()
    if not text:
        return "{}"
    if "'" in text and '"' not in text:
        text = text.replace("'", '"')

    def wrap_array(match: re.Match[str]) -> str:
        inner = match.group(1)
        stripped = inner.lstrip()
        if not stripped or stripped[0] in "{[\"'0123456789-" or stripped in {"true", "false", "null"}:
            return match.group(0)
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*\s*:", stripped):
            return "[{" + inner + "}]"
        return match.group(0)

    text = _ARRAY_BODY.sub(wrap_array, text)
    text = _UNQUOTED_KEY.sub(r'\1"\2":', text)

    def quote_value(match: re.Match[str]) -> str:
        value = match.group(1)
        if value in {"true", "false", "null"}:
            return match.group(0)
        return ': "' + value + '"' + match.group(2)

    text = _BARE_VALUE.sub(quote_value, text)
    return _TRAILING_COMMA.sub(r"\1", text)


def _coerce_parsed(parsed: Any) -> dict[str, Any]:
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, list):
        return {"actions": parsed}
    if isinstance(parsed, str) and parsed.strip():
        return {"sequence": parsed.strip()}
    return {}


def _loose_fields(text: str) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for match in _LOOSE_FIELD.finditer(text or ""):
        key = match.group(1).lower()
        value: Any = match.group(2)
        if key in {"x", "y", "value"}:
            try:
                value = float(value)
            except ValueError:
                pass
        elif key in {"hold_ms", "ms"}:
            try:
                value = int(value)
            except ValueError:
                pass
        found[key] = value
    return found


def parse_tool_arguments(value: Any) -> dict[str, Any]:
    """Parse tool arguments, including the unquoted `actions:[type:...]` Qwen emits."""
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return {"actions": value}
    text = str(value or "").strip()
    if not text:
        return {}
    for candidate in (text, repair_jsonish(text)):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        coerced = _coerce_parsed(parsed)
        if coerced:
            return coerced
    loose = _loose_fields(text)
    if loose:
        return loose
    if not text.startswith("<") and "{" not in text and "[" not in text:
        return {"sequence": text}
    return {}


def arguments_json(value: Any) -> str:
    """Always store tool arguments as valid JSON so llama.cpp can replay history."""
    return json.dumps(parse_tool_arguments(value), ensure_ascii=False)


def sanitize_tool_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rewrite malformed tool-call arguments before they are sent back to llama.cpp."""
    cleaned: list[dict[str, Any]] = []
    for item in messages:
        copied = dict(item)
        calls = copied.get("tool_calls")
        if isinstance(calls, list):
            fixed = []
            for call in calls:
                if not isinstance(call, dict):
                    continue
                entry = dict(call)
                function = entry.get("function")
                if isinstance(function, dict):
                    function = dict(function)
                    function["arguments"] = arguments_json(function.get("arguments"))
                    entry["function"] = function
                elif "arguments" in entry:
                    entry["arguments"] = arguments_json(entry.get("arguments"))
                fixed.append(entry)
            copied["tool_calls"] = fixed
        cleaned.append(copied)
    return cleaned


def _loads(value: Any) -> dict[str, Any]:
    return parse_tool_arguments(value)


def tool_call_json_failed(error: Any) -> bool:
    """llama.cpp returns HTTP 500 when the model emits invalid tool-call JSON."""
    text = str(error or "").lower()
    return "failed to parse tool call arguments as json" in text or (
        "parse tool call" in text and "json" in text and "syntax error" in text
    )


def _with_hint(
    messages: list[dict[str, Any]],
    *,
    include_web: bool = True,
    include_screen: bool = False,
    include_input: bool = False,
    play: bool = False,
) -> list[dict[str, Any]]:
    parts = []
    if include_web:
        parts.append(_HINT)
    if include_screen:
        parts.append(_SCREEN_HINT)
    if include_input:
        parts.append(_INPUT_HINT)
    if play:
        parts.append(_PLAY_HINT)
    hint = "\n\n".join(parts)
    copied = [dict(item) for item in messages]
    if not hint:
        return copied
    if copied and copied[0].get("role") == "system" and isinstance(copied[0].get("content"), str):
        copied[0]["content"] = copied[0]["content"] + "\n\n" + hint
        return copied
    copied.insert(0, {"role": "system", "content": hint})
    return copied


def _shot_bytes(screen: ScreenCapture | None, name: str) -> bytes | None:
    if screen is None or name != "look_at_screen":
        return None
    return screen.take()


def _jpeg_b64(image: bytes) -> str:
    return base64.b64encode(image).decode("ascii")


def iter_with_tools(
    provider: dict[str, Any],
    messages: list[dict[str, Any]],
    model: str,
    cancel: threading.Event,
    client: WebClient,
    on_status: Status | None = None,
    screen: ScreenCapture | None = None,
    include_web: bool = True,
    game_input: GameInput | None = None,
    max_rounds: int | None = None,
    play: bool = False,
) -> Iterator[str]:
    kind = str(provider.get("kind") or "")
    if kind not in TOOL_KINDS:
        raise ToolsUnsupported(kind)
    if not str(model or "").strip() and kind == "llamacpp":
        model = _llamacpp_default_model(provider)
    include_screen = screen is not None
    include_input = game_input is not None
    if not include_web and not include_screen and not include_input:
        raise ToolsUnsupported(kind)
    prepared = _with_hint(
        messages,
        include_web=include_web,
        include_screen=include_screen,
        include_input=include_input,
        play=play,
    )
    notify = on_status or (lambda _phase: None)
    rounds = max(1, int(max_rounds or _MAX_ROUNDS))

    pages = {"n": 0}
    user_focus = _last_user_text(messages)

    def execute(name: str, arguments: dict[str, Any]) -> str:
        if name == "look_at_screen":
            notify("screen")
            try:
                if screen is None:
                    return json.dumps({"error": "Screen capture is turned off in settings."})
                return screen.run(arguments)
            finally:
                notify("thinking")
        if name == "game_input":
            notify("playing")
            try:
                if game_input is None:
                    return json.dumps({"error": "AI game control is off. Turn it on in settings first."})
                return game_input.run(arguments)
            finally:
                notify("thinking")
        if name == "fetch_page":
            pages["n"] += 1
            notify(f"reading:{pages['n']}")
            if user_focus and not str(arguments.get("query") or arguments.get("focus") or "").strip():
                arguments = {**arguments, "query": user_focus}
        else:
            notify("searching")
        try:
            return run_tool(client, name, arguments)
        finally:
            notify("thinking")

    flags = (screen, include_web, include_input, rounds)
    if kind == "anthropic":
        yield from _anthropic_tools(provider, prepared, model, cancel, execute, *flags)
        return
    if kind == "gemini":
        yield from _gemini_tools(provider, prepared, model, cancel, execute, *flags)
        return
    if kind == "ollama":
        yield from _ollama_tools(provider, prepared, model, cancel, execute, *flags)
        return
    yield from _openai_tools(provider, prepared, model, cancel, execute, notify, *flags)


def _openai_shot(image: bytes) -> dict[str, Any]:
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": "This is the screenshot you just took."},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + _jpeg_b64(image)}},
        ],
    }


def _openai_tools(
    provider: dict[str, Any],
    messages: list[dict[str, Any]],
    model: str,
    cancel: threading.Event,
    execute: Executor,
    notify: Status | None = None,
    screen: ScreenCapture | None = None,
    include_web: bool = True,
    include_input: bool = False,
    max_rounds: int = _MAX_ROUNDS,
) -> Iterator[str]:
    if provider.get("kind") in {"openai", "hermes", "xai"}:
        require_credentials(provider)
    specs = tool_spec(include_web=include_web, include_screen=screen is not None, include_input=include_input)
    allowed = {spec["name"] for spec in specs}
    tools = [{"type": "function", "function": spec} for spec in specs]
    working = list(messages)
    url = join_url(_openai_root(provider), "chat/completions")
    timeout = 300 if provider.get("kind") == "xai" else 120
    looked_up = False
    parse_retried = False
    tools_enabled = True
    raw_tool_parse = False
    llamacpp = provider.get("kind") == "llamacpp"
    for _round in range(max_rounds):
        if cancel.is_set():
            return
        working = sanitize_tool_history(working)
        body = {
            "model": model,
            "messages": retain_latest_image(working, multiple=keeps_multiple_images(str(provider.get("kind") or ""))),
            "stream": True,
        }
        if tools_enabled:
            body["tools"] = tools
            if llamacpp and raw_tool_parse:
                # Keep the tool schema in the prompt, but stop llama-server from
                # 500ing when Qwen emits unquoted actions JSON.
                body["parse_tool_calls"] = False
        apply_openai_max_tokens(body, provider, model)
        try:
            text, calls, reasoning = yield from _stream_openai(
                provider, url, body, timeout, cancel, emit=False, notify=notify
            )
        except HttpError as exc:
            if tool_call_json_failed(exc):
                working = sanitize_tool_history(working)
                if not parse_retried:
                    parse_retried = True
                    raw_tool_parse = True
                    working.append({"role": "user", "content": _TOOL_JSON_RETRY})
                    continue
                if tools_enabled:
                    tools_enabled = False
                    continue
            raise
        if not calls:
            calls = text_tool_calls(text, allowed) + text_tool_calls(reasoning, allowed)
        if include_web and not calls and not looked_up and wants_lookup(f"{text}\n{reasoning}"):
            looked_up = True
            query = _last_user_text(working)
            result = execute("web_search", {"query": query})
            working.append(
                {
                    "role": "user",
                    "content": "Web lookup results. Answer from these excerpts and cite the URLs:\n" + result,
                }
            )
            continue
        if not calls:
            visible = _without_tool_tags(text)
            if visible:
                yield visible
            return
        working.append(
            {
                "role": "assistant",
                "content": text or None,
                "tool_calls": [
                    {
                        "id": call["id"] or f"call_{index}",
                        "type": "function",
                        "function": {"name": call["name"], "arguments": arguments_json(call["arguments"])},
                    }
                    for index, call in enumerate(calls)
                ],
            }
        )
        for call in calls:
            result = execute(call["name"], _loads(call["arguments"]))
            working.append({"role": "tool", "tool_call_id": call["id"] or call["name"], "content": result})
            image = _shot_bytes(screen, call["name"])
            if image:
                working.append(_openai_shot(image))
    if cancel.is_set():
        return
    working = sanitize_tool_history(working)
    body = {
        "model": model,
        "messages": retain_latest_image(working, multiple=keeps_multiple_images(str(provider.get("kind") or ""))),
        "stream": True,
    }
    if llamacpp:
        body["parse_tool_calls"] = False
    apply_openai_max_tokens(body, provider, model)
    try:
        text, calls, reasoning = yield from _stream_openai(
            provider, url, body, timeout, cancel, emit=False, notify=notify
        )
    except HttpError as exc:
        if not tool_call_json_failed(exc):
            raise
        working = sanitize_tool_history(working)
        body["messages"] = retain_latest_image(working, multiple=keeps_multiple_images(str(provider.get("kind") or "")))
        text, calls, reasoning = yield from _stream_openai(
            provider, url, body, timeout, cancel, emit=False, notify=notify
        )
    if not calls:
        calls = text_tool_calls(text, allowed) + text_tool_calls(reasoning, allowed)
    if calls:
        for call in calls:
            execute(call["name"], _loads(call["arguments"]))
        return
    visible = _without_tool_tags(text)
    if visible:
        yield visible


def _without_tool_tags(text: str) -> str:
    cleaned = _TOOL_TAG.sub("", text or "")
    return cleaned.strip()


def _absorb_tool(calls: dict[int, dict[str, str]], tool: dict[str, Any]) -> None:
    index = int(tool.get("index") or 0)
    slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
    if tool.get("id"):
        slot["id"] = str(tool["id"])
    function = tool.get("function") or {}
    if not isinstance(function, dict):
        return
    if function.get("name"):
        piece = str(function["name"])
        current = slot["name"]
        if not current or piece == current:
            slot["name"] = piece or current
        elif piece.startswith(current):
            slot["name"] = piece
        elif not current.startswith(piece):
            slot["name"] = current + piece
    arguments = function.get("arguments")
    if isinstance(arguments, dict):
        slot["arguments"] = json.dumps(arguments, ensure_ascii=False)
    elif arguments:
        piece = str(arguments)
        current = slot["arguments"]
        if not current or piece == current:
            slot["arguments"] = piece or current
        elif piece.startswith(current):
            slot["arguments"] = piece
        elif not current.startswith(piece):
            slot["arguments"] += piece


def _stream_openai(
    provider: dict[str, Any],
    url: str,
    body: dict[str, Any],
    timeout: float,
    cancel: threading.Event,
    emit: bool = True,
    notify: Status | None = None,
) -> Iterator[str]:
    calls: dict[int, dict[str, str]] = {}
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    try:
        lines = iter_lines(
            "POST",
            url,
            headers=_auth_headers(provider),
            body=json.dumps(body).encode("utf-8"),
            timeout=timeout,
            cancel=cancel,
        )
        for event in iter_sse_json(lines):
            if not isinstance(event, dict):
                continue
            error = event.get("error")
            if error:
                message = error.get("message") if isinstance(error, dict) else error
                if tool_call_json_failed(message):
                    raise HttpError(500, str(message)[:400])
                if "tool" in str(message).lower() or "function" in str(message).lower():
                    raise ToolsUnsupported(str(message))
                raise HttpError(400, str(message)[:400])
            choices = event.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                continue
            choice = choices[0]
            delta = choice.get("delta") or {}
            message = choice.get("message") or {}
            if not isinstance(delta, dict):
                delta = {}
            if not isinstance(message, dict):
                message = {}
            for source in (delta, message):
                content = source.get("content")
                if isinstance(content, str) and content:
                    text_parts.append(content)
                    if emit:
                        if notify:
                            notify("writing")
                        yield content
                reasoning = source.get("reasoning_content") or source.get("reasoning")
                if isinstance(reasoning, str) and reasoning:
                    reasoning_parts.append(reasoning)
                    if notify:
                        notify("thinking")
                for tool in source.get("tool_calls") or []:
                    if isinstance(tool, dict):
                        _absorb_tool(calls, tool)
    except HttpError as exc:
        if exc.status == 400 and not text_parts:
            raise ToolsUnsupported(str(exc)) from exc
        raise
    return "".join(text_parts), [calls[index] for index in sorted(calls)], "".join(reasoning_parts)


def _anthropic_tools(
    provider: dict[str, Any],
    messages: list[dict[str, Any]],
    model: str,
    cancel: threading.Event,
    execute: Executor,
    screen: ScreenCapture | None = None,
    include_web: bool = True,
    include_input: bool = False,
    max_rounds: int = _MAX_ROUNDS,
) -> Iterator[str]:
    token = require_credentials(provider)
    system = ""
    conv: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "system":
            system = str(message.get("content") or "")
        else:
            role = "assistant" if message.get("role") == "assistant" else "user"
            conv.append({"role": role, "content": str(message.get("content") or "")})
    tools = [
        {"name": spec["name"], "description": spec["description"], "input_schema": spec["parameters"]}
        for spec in tool_spec(include_web=include_web, include_screen=screen is not None, include_input=include_input)
    ]
    headers = {
        "Content-Type": "application/json",
        "x-api-key": token,
        "anthropic-version": ANTHROPIC_VERSION,
        "Accept": "text/event-stream",
    }
    url = join_url(_base(provider), "v1/messages")
    for _round in range(max_rounds):
        if cancel.is_set():
            return
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": anthropic_max_tokens(provider, model),
            "messages": conv,
            "tools": tools,
            "stream": True,
        }
        if system:
            body["system"] = system
        text, calls = yield from _stream_anthropic(url, headers, body, cancel)
        if not calls:
            return
        conv.append(
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": call["id"], "name": call["name"], "input": _loads(call["arguments"])}
                    for call in calls
                ],
            }
        )
        results = []
        shots: list[bytes] = []
        for call in calls:
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call["id"],
                    "content": execute(call["name"], _loads(call["arguments"])),
                }
            )
            image = _shot_bytes(screen, call["name"])
            if image:
                shots.append(image)
        conv.append({"role": "user", "content": results})
        for image in shots:
            conv.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/jpeg", "data": _jpeg_b64(image)},
                        },
                        {"type": "text", "text": "This is the screenshot you just took."},
                    ],
                }
            )


def _stream_anthropic(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    cancel: threading.Event,
) -> Iterator[str]:
    blocks: dict[int, dict[str, str]] = {}
    text_parts: list[str] = []
    try:
        lines = iter_lines("POST", url, headers=headers, body=json.dumps(body).encode("utf-8"), cancel=cancel)
        for event in iter_sse_json(lines):
            if not isinstance(event, dict):
                continue
            if event.get("type") == "error":
                detail = event.get("error")
                message = detail.get("message") if isinstance(detail, dict) else detail
                if "tool" in str(message).lower():
                    raise ToolsUnsupported(str(message))
                raise HttpError(400, str(message)[:400])
            if event.get("type") == "content_block_start":
                block = event.get("content_block") or {}
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    blocks[int(event.get("index") or 0)] = {
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "arguments": "",
                    }
            if event.get("type") != "content_block_delta":
                continue
            delta = event.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                text_parts.append(delta["text"])
                yield delta["text"]
            if delta.get("type") == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                slot = blocks.setdefault(int(event.get("index") or 0), {"id": "", "name": "", "arguments": ""})
                slot["arguments"] += delta["partial_json"]
    except HttpError as exc:
        if exc.status == 400 and not text_parts:
            raise ToolsUnsupported(str(exc)) from exc
        raise
    return "".join(text_parts), [blocks[index] for index in sorted(blocks)]


def _gemini_tools(
    provider: dict[str, Any],
    messages: list[dict[str, Any]],
    model: str,
    cancel: threading.Event,
    execute: Executor,
    screen: ScreenCapture | None = None,
    include_web: bool = True,
    include_input: bool = False,
    max_rounds: int = _MAX_ROUNDS,
) -> Iterator[str]:
    system = ""
    contents: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "system":
            system = str(message.get("content") or "")
            continue
        role = "model" if message.get("role") == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": str(message.get("content") or "")}]})
    declarations = [
        {"name": spec["name"], "description": spec["description"], "parameters": spec["parameters"]}
        for spec in tool_spec(include_web=include_web, include_screen=screen is not None, include_input=include_input)
    ]
    safe_model = urllib.parse.quote(model, safe="")
    url = join_url(_base(provider), f"models/{safe_model}:streamGenerateContent?alt=sse")
    for _round in range(max_rounds):
        if cancel.is_set():
            return
        body: dict[str, Any] = {
            "contents": contents,
            "tools": [{"functionDeclarations": declarations}],
        }
        apply_gemini_max_tokens(body, provider, model)
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        text, calls = yield from _stream_gemini(provider, url, body, cancel)
        if not calls:
            return
        contents.append(
            {
                "role": "model",
                "parts": [{"functionCall": {"name": call["name"], "args": _loads(call["arguments"])}} for call in calls],
            }
        )
        parts = []
        shots: list[bytes] = []
        for call in calls:
            parts.append(
                {
                    "functionResponse": {
                        "name": call["name"],
                        "response": {"result": execute(call["name"], _loads(call["arguments"]))},
                    }
                }
            )
            image = _shot_bytes(screen, call["name"])
            if image:
                shots.append(image)
        contents.append({"role": "user", "parts": parts})
        for image in shots:
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {"inlineData": {"mimeType": "image/jpeg", "data": _jpeg_b64(image)}},
                        {"text": "This is the screenshot you just took."},
                    ],
                }
            )


def _stream_gemini(
    provider: dict[str, Any],
    url: str,
    body: dict[str, Any],
    cancel: threading.Event,
) -> Iterator[str]:
    calls: list[dict[str, str]] = []
    text_parts: list[str] = []
    try:
        lines = iter_lines(
            "POST",
            url,
            headers=_gemini_headers(provider),
            body=json.dumps(body).encode("utf-8"),
            cancel=cancel,
        )
        for event in iter_sse_json(lines):
            if not isinstance(event, dict):
                continue
            error = event.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or error)
                if "tool" in message.lower() or "function" in message.lower():
                    raise ToolsUnsupported(message)
                raise HttpError(400, message[:400])
            candidates = event.get("candidates") or []
            if not candidates or not isinstance(candidates[0], dict):
                continue
            for part in (candidates[0].get("content") or {}).get("parts") or []:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str) and part["text"]:
                    text_parts.append(part["text"])
                    yield part["text"]
                call = part.get("functionCall")
                if isinstance(call, dict) and call.get("name"):
                    calls.append({"id": str(call.get("name")), "name": str(call["name"]), "arguments": json.dumps(call.get("args") or {})})
    except HttpError as exc:
        if exc.status == 400 and not text_parts:
            raise ToolsUnsupported(str(exc)) from exc
        raise
    return "".join(text_parts), calls


def _ollama_tools(
    provider: dict[str, Any],
    messages: list[dict[str, Any]],
    model: str,
    cancel: threading.Event,
    execute: Executor,
    screen: ScreenCapture | None = None,
    include_web: bool = True,
    include_input: bool = False,
    max_rounds: int = _MAX_ROUNDS,
) -> Iterator[str]:
    specs = tool_spec(include_web=include_web, include_screen=screen is not None, include_input=include_input)
    allowed = {spec["name"] for spec in specs}
    tools = [{"type": "function", "function": spec} for spec in specs]
    working = list(messages)
    url = join_url(_base(provider), "api/chat")
    for _round in range(max_rounds):
        if cancel.is_set():
            return
        body = {
            "model": model,
            "messages": working,
            "stream": True,
            "tools": tools,
        }
        apply_ollama_max_tokens(body, provider, model)
        text, calls, reasoning = _stream_ollama(provider, url, body, cancel)
        parsed = []
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = dict(call.get("function") or {})
            function["arguments"] = arguments_json(function.get("arguments"))
            parsed.append({"id": call.get("id") or "", "function": function})
        if not parsed:
            parsed = [
                {"id": item["id"], "function": {"name": item["name"], "arguments": item["arguments"]}}
                for item in text_tool_calls(text, allowed) + text_tool_calls(reasoning, allowed)
            ]
        if not parsed:
            visible = _without_tool_tags(text)
            if visible:
                yield visible
            return
        working.append({"role": "assistant", "content": text, "tool_calls": parsed})
        for call in parsed:
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            result = execute(name, _loads(function.get("arguments")))
            working.append({"role": "tool", "content": result})
            image = _shot_bytes(screen, name)
            if image:
                working.append(
                    {
                        "role": "user",
                        "content": "This is the screenshot you just took.",
                        "images": [_jpeg_b64(image)],
                    }
                )
    if cancel.is_set():
        return
    body = {
        "model": model,
        "messages": working,
        "stream": True,
    }
    apply_ollama_max_tokens(body, provider, model)
    text, _calls, _reasoning = _stream_ollama(provider, url, body, cancel)
    visible = _without_tool_tags(text)
    if visible:
        yield visible


def _stream_ollama(
    provider: dict[str, Any],
    url: str,
    body: dict[str, Any],
    cancel: threading.Event,
) -> tuple[str, list[dict[str, Any]], str]:
    calls: list[dict[str, Any]] = []
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    lines = iter_lines(
        "POST",
        url,
        headers=_auth_headers(provider),
        body=json.dumps(body).encode("utf-8"),
        cancel=cancel,
    )
    for event in iter_json_lines(lines):
        if not isinstance(event, dict):
            continue
        if event.get("error"):
            message = str(event["error"])
            if "tool" in message.lower():
                raise ToolsUnsupported(message)
            raise HttpError(400, message[:400])
        message = event.get("message") or {}
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str) and content:
                text_parts.append(content)
            thinking = message.get("thinking") or message.get("reasoning")
            if isinstance(thinking, str) and thinking:
                reasoning_parts.append(thinking)
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict):
                    calls.append(call)
        if event.get("done"):
            break
    return "".join(text_parts), calls, "".join(reasoning_parts)
