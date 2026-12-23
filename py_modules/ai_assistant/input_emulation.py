"""Opt-in virtual gamepad (and optional keyboard/mouse) for SteamOS.

The controller talks to an InputBackend. Tests inject FakeBackend so they never
need /dev/uinput. The real backend opens Linux uinput and creates a virtual
Xbox-style pad. Missing device nodes and permission errors become status text.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import struct
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

DEVICE_NAME = "Deckling Virtual Gamepad"
KEYBOARD_NAME = "Deckling Virtual Keyboard"
MOUSE_NAME = "Deckling Virtual Mouse"

# linux/input-event-codes.h
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
SYN_REPORT = 0
REL_X = 0x00
REL_Y = 0x01
REL_WHEEL = 0x08
ABS_X = 0x00
ABS_Y = 0x01
ABS_Z = 0x02
ABS_RX = 0x03
ABS_RY = 0x04
ABS_RZ = 0x05
ABS_HAT0X = 0x10
ABS_HAT0Y = 0x11
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112
BTN_SOUTH = 0x130
BTN_EAST = 0x131
BTN_NORTH = 0x133
BTN_WEST = 0x134
BTN_TL = 0x136
BTN_TR = 0x137
BTN_SELECT = 0x13A
BTN_START = 0x13B
BTN_MODE = 0x13C
BTN_THUMBL = 0x13D
BTN_THUMBR = 0x13E
KEY_ESC = 1
KEY_1 = 2
KEY_ENTER = 28
KEY_SPACE = 57
KEY_LEFTCTRL = 29
KEY_LEFTSHIFT = 42
KEY_LEFTALT = 56
KEY_UP = 103
KEY_LEFT = 105
KEY_RIGHT = 106
KEY_DOWN = 108
BUS_USB = 0x03

# linux/uinput.h
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567

AXIS_MAX = 32767
TRIGGER_MAX = 255
DEFAULT_HOLD_MS = 80
MAX_HOLD_MS = 3000
MAX_WAIT_MS = 5000
MAX_SEQUENCE = 24
DEVICE_SETTLE_S = 0.4
_LOG = logging.getLogger("deckling")

BUTTONS = {
    "a": BTN_SOUTH,
    "b": BTN_EAST,
    "x": BTN_WEST,
    "y": BTN_NORTH,
    "lb": BTN_TL,
    "rb": BTN_TR,
    "back": BTN_SELECT,
    "select": BTN_SELECT,
    "start": BTN_START,
    "guide": BTN_MODE,
    "ls": BTN_THUMBL,
    "rs": BTN_THUMBR,
    "l3": BTN_THUMBL,
    "r3": BTN_THUMBR,
}

DPAD = {
    "up": (0, -1),
    "down": (0, 1),
    "left": (-1, 0),
    "right": (1, 0),
    "upleft": (-1, -1),
    "upright": (1, -1),
    "downleft": (-1, 1),
    "downright": (1, 1),
    "neutral": (0, 0),
}

KEYS = {
    "esc": KEY_ESC,
    "escape": KEY_ESC,
    "enter": KEY_ENTER,
    "return": KEY_ENTER,
    "space": KEY_SPACE,
    "ctrl": KEY_LEFTCTRL,
    "shift": KEY_LEFTSHIFT,
    "alt": KEY_LEFTALT,
    "up": KEY_UP,
    "down": KEY_DOWN,
    "left": KEY_LEFT,
    "right": KEY_RIGHT,
    "1": KEY_1,
}

MOUSE_BUTTONS = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}

_PLAY_PHRASES = (
    "play the game",
    "play this game",
    "play for me",
    "you play",
    "take control",
    "control the game",
    "beat this part",
    "get past this",
    "keep playing",
    "play until",
)


class InputError(Exception):
    """The virtual device could not be opened or an action was rejected."""


class InputBackend(Protocol):
    def probe(self) -> dict[str, Any]: ...

    def open(self, *, keyboard_mouse: bool) -> None: ...

    def emit(self, device: str, etype: int, code: int, value: int) -> None: ...

    def close(self) -> None: ...

    def opened(self) -> bool: ...


def default_input_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "keyboard_mouse": False,
        "max_actions_per_turn": 12,
        "max_loop_steps": 8,
        "hold_ms_max": 2000,
    }


def normalize_input(raw: Any) -> dict[str, Any]:
    settings = default_input_settings()
    if isinstance(raw, dict):
        for key in settings:
            if key in raw:
                settings[key] = raw[key]
    settings["enabled"] = bool(settings["enabled"])
    settings["keyboard_mouse"] = bool(settings["keyboard_mouse"])
    settings["max_actions_per_turn"] = _clamp_int(settings["max_actions_per_turn"], 1, 32, 12)
    settings["max_loop_steps"] = _clamp_int(settings["max_loop_steps"], 1, 24, 8)
    settings["hold_ms_max"] = _clamp_int(settings["hold_ms_max"], 50, MAX_HOLD_MS, 2000)
    return settings


def wants_play(text: str) -> bool:
    cleaned = " ".join(str(text or "").lower().split())
    return any(phrase in cleaned for phrase in _PLAY_PHRASES)


def probe_uinput(path: str = "/dev/uinput") -> dict[str, Any]:
    if not os.path.exists(path):
        return {
            "available": False,
            "path": path,
            "error": f"{path} is missing. SteamOS needs the uinput module for AI game control.",
        }
    if not os.access(path, os.W_OK):
        return {
            "available": False,
            "path": path,
            "error": (
                f"Deckling cannot write {path}. Decky Loader normally runs as root; "
                "if this Deck uses a locked-down image, AI game control stays unavailable."
            ),
        }
    return {"available": True, "path": path, "error": ""}


class FakeBackend:
    """Records events. Used by tests and when a real device is not wanted."""

    def __init__(self, *, available: bool = True, error: str = "") -> None:
        self.available = available
        self.error = error
        self.events: list[tuple[str, int, int, int]] = []
        self.opened_keyboard = False
        self._open = False
        self.closed = 0

    def probe(self) -> dict[str, Any]:
        return {"available": self.available, "path": "fake", "error": self.error}

    def open(self, *, keyboard_mouse: bool) -> None:
        if not self.available:
            raise InputError(self.error or "Virtual input is not available.")
        self._open = True
        self.opened_keyboard = keyboard_mouse

    def emit(self, device: str, etype: int, code: int, value: int) -> None:
        if not self._open:
            raise InputError("The virtual device is not open.")
        self.events.append((device, etype, code, value))

    def close(self) -> None:
        self._open = False
        self.closed += 1

    def opened(self) -> bool:
        return self._open


class UinputBackend:
    """Creates virtual devices through /dev/uinput."""

    def __init__(self, path: str = "/dev/uinput") -> None:
        self.path = path
        self._fds: dict[str, int] = {}

    def probe(self) -> dict[str, Any]:
        return probe_uinput(self.path)

    def open(self, *, keyboard_mouse: bool) -> None:
        status = self.probe()
        if not status["available"]:
            raise InputError(str(status["error"]))
        if self._fds:
            return
        try:
            self._fds["pad"] = _create_gamepad(self.path)
            if keyboard_mouse:
                self._fds["keyboard"] = _create_keyboard(self.path)
                self._fds["mouse"] = _create_mouse(self.path)
        except Exception:
            self.close()
            raise

    def emit(self, device: str, etype: int, code: int, value: int) -> None:
        fd = self._fds.get(device)
        if fd is None:
            raise InputError("The virtual device is not open.")
        _write_event(fd, etype, code, value)
        if etype != EV_SYN:
            _write_event(fd, EV_SYN, SYN_REPORT, 0)

    def close(self) -> None:
        for name, fd in list(self._fds.items()):
            try:
                _ioctl(fd, UI_DEV_DESTROY)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            self._fds.pop(name, None)

    def opened(self) -> bool:
        return bool(self._fds)


class InputController:
    """Opt-in gate, action runner, and guaranteed release of held inputs."""

    def __init__(
        self,
        backend: InputBackend | None = None,
        *,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        log: Callable[..., None] | None = None,
    ) -> None:
        self.backend = backend or UinputBackend()
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._log = log
        self._lock = threading.RLock()
        self._settings = default_input_settings()
        self._cancel = threading.Event()
        self._held_keys: set[tuple[str, int]] = set()
        self._held_abs: dict[tuple[str, int], int] = {}
        self._actions_this_turn = 0
        self._loop_steps = 0
        self._active = False
        self._loop_running = False
        self._last_error = ""
        self._stop_reason = ""

    def configure(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            previous = self._settings["enabled"]
            self._settings = normalize_input(settings)
            if previous and not self._settings["enabled"]:
                self._stop_locked("Input emulation was turned off.")
            return self.public()

    def public(self) -> dict[str, Any]:
        probe = self.backend.probe()
        with self._lock:
            return {
                **self._settings,
                "available": bool(probe.get("available")),
                "device_error": str(probe.get("error") or self._last_error),
                "active": self._active,
                "loop_running": self._loop_running,
                "held": len(self._held_keys) + len(self._held_abs),
                "stop_reason": self._stop_reason,
                "actions_this_turn": self._actions_this_turn,
                "loop_steps": self._loop_steps,
            }

    def begin_turn(self) -> None:
        with self._lock:
            self._actions_this_turn = 0
            self._loop_steps = 0
            self._cancel.clear()
            self._stop_reason = ""

    def start_loop(self) -> dict[str, Any]:
        denied = self._require_enabled()
        if denied:
            return denied
        with self._lock:
            self._loop_running = True
            self._active = True
            self._loop_steps = 0
        return {"ok": True, **self.public()}

    def note_loop_step(self) -> dict[str, Any]:
        with self._lock:
            if not self._loop_running:
                return {"ok": True, "continue": False, **self.public()}
            self._loop_steps += 1
            if self._loop_steps >= self._settings["max_loop_steps"]:
                self._stop_locked("The play loop reached its step limit.")
                return {"ok": True, "continue": False, **self.public()}
            return {"ok": True, "continue": True, **self.public()}

    def run(self, arguments: dict[str, Any]) -> str:
        denied = self._require_enabled()
        if denied:
            return _json_error(denied["error"])
        try:
            actions = _normalize_actions(arguments)
        except InputError as exc:
            return _json_error(str(exc))
        results: list[dict[str, Any]] = []
        try:
            opened_now = not self.backend.opened()
            self._ensure_open()
            if opened_now:
                self._settle()
            with self._lock:
                self._active = True
            for action in actions:
                if self._cancel.is_set():
                    self.release_all()
                    return _json_error("AI control was stopped.")
                with self._lock:
                    if self._actions_this_turn >= self._settings["max_actions_per_turn"]:
                        self.release_all()
                        return _json_error("This turn reached the action limit. Ask again to continue.")
                    self._actions_this_turn += 1
                results.append(self._run_one(action))
            payload = _json_ok({"actions": results, "held": self.public()["held"]})
            self._info("game_input executed %s", json.dumps(results, ensure_ascii=False)[:300])
            return payload
        except InputError as exc:
            self._last_error = str(exc)
            self.release_all()
            return _json_error(str(exc))
        except Exception as exc:  # noqa: BLE001 - returned to the model, device must still release
            self._last_error = str(exc)[:300]
            self.release_all()
            return _json_error(self._last_error)

    def stop(self, reason: str = "Stopped.") -> dict[str, Any]:
        with self._lock:
            self._stop_locked(reason)
            return {"ok": True, **self.public()}

    def release_all(self) -> None:
        with self._lock:
            self._release_locked()

    def shutdown(self) -> None:
        with self._lock:
            self._stop_locked("Deckling unloaded.")

    def _require_enabled(self) -> dict[str, Any] | None:
        if not self._settings["enabled"]:
            return {"ok": False, "error": "AI game control is off. Turn it on in settings first."}
        probe = self.backend.probe()
        if not probe.get("available"):
            error = str(probe.get("error") or "Virtual input is not available.")
            self._last_error = error
            return {"ok": False, "error": error}
        return None

    def _ensure_open(self) -> None:
        if self.backend.opened():
            return
        self.backend.open(keyboard_mouse=self._settings["keyboard_mouse"])
        self._info("Virtual Xbox controller created")

    def _settle(self) -> None:
        # Steam Input often misses the first report if it arrives as the pad appears.
        self._info("Waiting %.1fs for the virtual controller to settle", DEVICE_SETTLE_S)
        if self._cancel.is_set():
            raise InputError("AI control was stopped.")
        self._sleep(DEVICE_SETTLE_S)

    def _info(self, message: str, *args: object) -> None:
        if self._log:
            self._log(message, *args)
            return
        _LOG.info(message, *args)

    def _run_one(self, action: dict[str, Any]) -> dict[str, Any]:
        kind = str(action.get("type") or action.get("action") or "").strip().lower()
        if kind in {"press", "tap", "button"}:
            button = _button_code(action)
            hold = self._hold_ms(action)
            self._key("pad", button, 1)
            self._wait_ms(hold)
            self._key("pad", button, 0)
            return {"type": "press", "button": _button_name(button), "hold_ms": hold}
        if kind == "hold":
            button = _button_code(action)
            self._key("pad", button, 1)
            return {"type": "hold", "button": _button_name(button)}
        if kind == "release":
            if str(action.get("button") or "").lower() in {"all", "*"}:
                self.release_all()
                return {"type": "release", "button": "all"}
            button = _button_code(action)
            self._key("pad", button, 0)
            return {"type": "release", "button": _button_name(button)}
        if kind in {"dpad", "hat"}:
            direction = str(action.get("direction") or action.get("button") or "neutral").lower().replace("-", "").replace(" ", "")
            if direction not in DPAD:
                raise InputError(f"Unknown D-pad direction: {direction}")
            hat_x, hat_y = DPAD[direction]
            hold = self._hold_ms(action)
            self._abs("pad", ABS_HAT0X, hat_x)
            self._abs("pad", ABS_HAT0Y, hat_y)
            if direction != "neutral":
                self._wait_ms(hold)
                self._abs("pad", ABS_HAT0X, 0)
                self._abs("pad", ABS_HAT0Y, 0)
            return {"type": "dpad", "direction": direction, "hold_ms": hold}
        if kind in {"stick", "axis"}:
            stick = str(action.get("stick") or "left").lower()
            x = _axis_value(action.get("x"), AXIS_MAX)
            y = _axis_value(action.get("y"), AXIS_MAX)
            hold = self._hold_ms(action, default=0)
            if stick in {"right", "r", "rs"}:
                self._abs("pad", ABS_RX, x)
                self._abs("pad", ABS_RY, y)
            else:
                self._abs("pad", ABS_X, x)
                self._abs("pad", ABS_Y, y)
            if hold:
                self._wait_ms(hold)
                if stick in {"right", "r", "rs"}:
                    self._abs("pad", ABS_RX, 0)
                    self._abs("pad", ABS_RY, 0)
                else:
                    self._abs("pad", ABS_X, 0)
                    self._abs("pad", ABS_Y, 0)
            return {"type": "stick", "stick": "right" if stick in {"right", "r", "rs"} else "left", "x": x, "y": y}
        if kind == "trigger":
            side = str(action.get("trigger") or action.get("side") or "right").lower()
            value = _trigger_value(action.get("value", 1))
            code = ABS_Z if side in {"left", "l", "lt"} else ABS_RZ
            hold = self._hold_ms(action, default=0)
            self._abs("pad", code, value)
            if hold:
                self._wait_ms(hold)
                self._abs("pad", code, 0)
            return {"type": "trigger", "trigger": "left" if code == ABS_Z else "right", "value": value}
        if kind == "wait":
            wait_ms = _clamp_int(action.get("ms") or action.get("hold_ms") or 0, 0, MAX_WAIT_MS, 0)
            self._wait_ms(wait_ms)
            return {"type": "wait", "ms": wait_ms}
        if kind in {"key", "keyboard"}:
            self._require_keyboard()
            code = _key_code(action)
            hold = self._hold_ms(action)
            self._key("keyboard", code, 1)
            self._wait_ms(hold)
            self._key("keyboard", code, 0)
            return {"type": "key", "key": str(action.get("key") or ""), "hold_ms": hold}
        if kind in {"mouse_move", "mousemove"}:
            self._require_keyboard()
            dx = _clamp_int(action.get("dx") or action.get("x") or 0, -500, 500, 0)
            dy = _clamp_int(action.get("dy") or action.get("y") or 0, -500, 500, 0)
            if dx:
                self.backend.emit("mouse", EV_REL, REL_X, dx)
            if dy:
                self.backend.emit("mouse", EV_REL, REL_Y, dy)
            return {"type": "mouse_move", "dx": dx, "dy": dy}
        if kind in {"mouse_click", "click"}:
            self._require_keyboard()
            name = str(action.get("button") or "left").lower()
            code = MOUSE_BUTTONS.get(name)
            if code is None:
                raise InputError(f"Unknown mouse button: {name}")
            hold = self._hold_ms(action)
            self._key("mouse", code, 1)
            self._wait_ms(hold)
            self._key("mouse", code, 0)
            return {"type": "mouse_click", "button": name}
        if kind in {"release_all", "reset"}:
            self.release_all()
            return {"type": "release_all"}
        raise InputError(f"Unknown input action: {kind or 'missing type'}")

    def _require_keyboard(self) -> None:
        if not self._settings["keyboard_mouse"]:
            raise InputError("Keyboard and mouse control is off. Turn it on in Game control settings.")
        if not self.backend.opened():
            self._ensure_open()

    def _hold_ms(self, action: dict[str, Any], default: int = DEFAULT_HOLD_MS) -> int:
        raw = action.get("hold_ms", action.get("duration_ms", default))
        return _clamp_int(raw, 0, self._settings["hold_ms_max"], default)

    def _wait_ms(self, milliseconds: int) -> None:
        remaining = max(0, milliseconds) / 1000.0
        deadline = self._clock() + remaining
        while remaining > 0:
            if self._cancel.is_set():
                raise InputError("AI control was stopped.")
            slice_s = min(0.05, remaining)
            self._sleep(slice_s)
            remaining = deadline - self._clock()

    def _key(self, device: str, code: int, value: int) -> None:
        self.backend.emit(device, EV_KEY, code, value)
        slot = (device, code)
        with self._lock:
            if value:
                self._held_keys.add(slot)
            else:
                self._held_keys.discard(slot)

    def _abs(self, device: str, code: int, value: int) -> None:
        self.backend.emit(device, EV_ABS, code, value)
        slot = (device, code)
        with self._lock:
            if value:
                self._held_abs[slot] = value
            else:
                self._held_abs.pop(slot, None)

    def _stop_locked(self, reason: str) -> None:
        self._cancel.set()
        self._release_locked()
        self._active = False
        self._loop_running = False
        self._stop_reason = reason
        try:
            self.backend.close()
        except Exception:
            pass

    def _release_locked(self) -> None:
        held_keys = list(self._held_keys)
        held_abs = list(self._held_abs)
        for device, code in held_keys:
            try:
                if self.backend.opened():
                    self.backend.emit(device, EV_KEY, code, 0)
            except Exception:
                pass
        for device, code in held_abs:
            try:
                if self.backend.opened():
                    self.backend.emit(device, EV_ABS, code, 0)
            except Exception:
                pass
        self._held_keys.clear()
        self._held_abs.clear()


def _normalize_actions(arguments: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(arguments, dict):
        raise InputError("Input actions must be an object.")
    raw = arguments.get("actions")
    sequence = arguments.get("sequence")
    if isinstance(raw, str):
        parsed = _parse_action_text(raw)
        if parsed is None:
            raise InputError("actions must be a JSON array, a sequence string, or action objects.")
        raw = parsed
    if raw is None and isinstance(sequence, str):
        parsed = _parse_action_text(sequence)
        if parsed is None:
            raise InputError("sequence must be a short combo such as 'press a; wait 200'.")
        raw = parsed
    if isinstance(raw, dict):
        raw = [raw]
    if isinstance(raw, list):
        actions = raw
    elif arguments.get("type") or arguments.get("action"):
        actions = [arguments]
    elif arguments.get("button"):
        actions = [{**arguments, "type": "press"}]
    else:
        raise InputError("Send type plus button, or an actions list.")
    if not actions:
        raise InputError("No input actions were sent.")
    if len(actions) > MAX_SEQUENCE:
        raise InputError(f"A sequence can have at most {MAX_SEQUENCE} actions.")
    cleaned: list[dict[str, Any]] = []
    for item in actions:
        if not isinstance(item, dict):
            raise InputError("Each action must be an object.")
        cleaned.append(item)
    return cleaned


def _parse_action_text(raw: str) -> list[Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    for candidate in (text, _repair_action_json(text)):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            return [parsed]
    sequence = _parse_sequence(text)
    return sequence or None


def _repair_action_json(text: str) -> str:
    repaired = text.strip()
    if "'" in repaired and '"' not in repaired:
        repaired = repaired.replace("'", '"')
    repaired = re.sub(r"\[\s*(?=[A-Za-z_][\w]*\s*:)", "[{", repaired)

    def close_wrapped(match: re.Match[str]) -> str:
        inner = match.group(1)
        if inner.rstrip().endswith("}"):
            return match.group(0)
        return "[{" + inner + "}]"

    repaired = re.sub(r"\[\{([^\[\]]*?)\]", close_wrapped, repaired)
    repaired = re.sub(r'([{\[,]\s*)([A-Za-z_][\w]*)\s*:', r'\1"\2":', repaired)
    repaired = re.sub(
        r':\s*([A-Za-z_][\w\-]*)\s*([,}\]])',
        lambda match: match.group(0) if match.group(1) in {"true", "false", "null"} else ': "' + match.group(1) + '"' + match.group(2),
        repaired,
    )
    return repaired


def _parse_sequence(text: str) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for part in re.split(r"[;\n]+", text):
        tokens = [token for token in re.split(r"[\s,]+", part.strip().lower()) if token]
        if not tokens:
            continue
        head = tokens[0]
        rest = tokens[1:]
        if head in {"press", "tap", "hold", "release"} and rest:
            actions.append({"type": "press" if head == "tap" else head, "button": rest[0]})
            continue
        if head in BUTTONS:
            actions.append({"type": "press", "button": head})
            continue
        if head in {"dpad", "hat"} and rest:
            actions.append({"type": "dpad", "direction": rest[0]})
            continue
        if head in DPAD:
            actions.append({"type": "dpad", "direction": head})
            continue
        if head == "wait":
            wait_ms = 200
            if rest:
                try:
                    wait_ms = int(rest[0])
                except ValueError:
                    wait_ms = 200
            actions.append({"type": "wait", "ms": wait_ms})
            continue
        if head in {"release_all", "reset"}:
            actions.append({"type": "release_all"})
            continue
        return []
    return actions


def _button_code(action: dict[str, Any]) -> int:
    name = str(action.get("button") or action.get("key") or "").strip().lower()
    code = BUTTONS.get(name)
    if code is None:
        raise InputError(f"Unknown button: {name or 'missing'}")
    return code


def _button_name(code: int) -> str:
    for name, value in BUTTONS.items():
        if value == code and name not in {"select", "l3", "r3"}:
            return name
    return str(code)


def _key_code(action: dict[str, Any]) -> int:
    name = str(action.get("key") or "").strip().lower()
    if name in KEYS:
        return KEYS[name]
    if len(name) == 1 and "a" <= name <= "z":
        # KEY_A is 30; letters are not contiguous with ASCII. Map the common row.
        letters = {
            "a": 30,
            "b": 48,
            "c": 46,
            "d": 32,
            "e": 18,
            "f": 33,
            "g": 34,
            "h": 35,
            "i": 23,
            "j": 36,
            "k": 37,
            "l": 38,
            "m": 50,
            "n": 49,
            "o": 24,
            "p": 25,
            "q": 16,
            "r": 19,
            "s": 31,
            "t": 20,
            "u": 22,
            "v": 47,
            "w": 17,
            "x": 45,
            "y": 21,
            "z": 44,
        }
        return letters[name]
    raise InputError(f"Unknown key: {name or 'missing'}")


def _axis_value(raw: Any, scale: int) -> int:
    try:
        number = float(raw)
    except (TypeError, ValueError):
        number = 0.0
    if number > 1.0 or number < -1.0:
        number = max(-1.0, min(1.0, number / scale if scale else 0.0))
    return int(round(max(-1.0, min(1.0, number)) * scale))


def _trigger_value(raw: Any) -> int:
    try:
        number = float(raw)
    except (TypeError, ValueError):
        number = 0.0
    if number > 1.0:
        number = min(1.0, number / TRIGGER_MAX)
    return int(round(max(0.0, min(1.0, number)) * TRIGGER_MAX))


def _clamp_int(raw: Any, low: int, high: int, default: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _json_ok(payload: dict[str, Any]) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False)[:4000]


def _json_error(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _ioctl(fd: int, request: int, arg: Any = 0) -> None:
    import fcntl

    fcntl.ioctl(fd, request, arg)


def _write_event(fd: int, etype: int, code: int, value: int) -> None:
    now = time.time()
    sec = int(now)
    usec = int((now - sec) * 1_000_000)
    payload = struct.pack("llHHi", sec, usec, etype, code, value)
    os.write(fd, payload)


def _uinput_setup(name: str, vendor: int, product: int) -> bytes:
    packed_name = name.encode("ascii")[:79]
    packed_name = packed_name + b"\x00" * (80 - len(packed_name))
    return struct.pack("HHHH80sI", BUS_USB, vendor, product, 1, packed_name, 0)


def _abs_setup(code: int, minimum: int, maximum: int, flat: int = 16) -> bytes:
    # struct uinput_abs_setup { u16 code; pad; input_absinfo }
    return struct.pack("Hxxiiiiii", code, 0, minimum, maximum, 0, flat, 0)


def _open_uinput(path: str) -> int:
    try:
        return os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENODEV}:
            raise InputError(f"{path} is missing. SteamOS needs the uinput module for AI game control.") from exc
        if exc.errno in {errno.EACCES, errno.EPERM}:
            raise InputError(
                f"Deckling cannot write {path}. Decky Loader normally runs as root; "
                "if this Deck uses a locked-down image, AI game control stays unavailable."
            ) from exc
        raise InputError(f"Could not open {path}: {exc}") from exc


def _create_gamepad(path: str) -> int:
    fd = _open_uinput(path)
    try:
        _ioctl(fd, UI_SET_EVBIT, EV_KEY)
        _ioctl(fd, UI_SET_EVBIT, EV_ABS)
        _ioctl(fd, UI_SET_EVBIT, EV_SYN)
        for code in sorted(set(BUTTONS.values())):
            _ioctl(fd, UI_SET_KEYBIT, code)
        for code, low, high, flat in (
            (ABS_X, -AXIS_MAX, AXIS_MAX, 16),
            (ABS_Y, -AXIS_MAX, AXIS_MAX, 16),
            (ABS_RX, -AXIS_MAX, AXIS_MAX, 16),
            (ABS_RY, -AXIS_MAX, AXIS_MAX, 16),
            (ABS_Z, 0, TRIGGER_MAX, 0),
            (ABS_RZ, 0, TRIGGER_MAX, 0),
            (ABS_HAT0X, -1, 1, 0),
            (ABS_HAT0Y, -1, 1, 0),
        ):
            _ioctl(fd, UI_SET_ABSBIT, code)
            _ioctl(fd, UI_ABS_SETUP, _abs_setup(code, low, high, flat))
        _ioctl(fd, UI_DEV_SETUP, _uinput_setup(DEVICE_NAME, 0x045E, 0x028E))
        _ioctl(fd, UI_DEV_CREATE)
        time.sleep(0.05)
        return fd
    except Exception:
        os.close(fd)
        raise


def _create_keyboard(path: str) -> int:
    fd = _open_uinput(path)
    try:
        _ioctl(fd, UI_SET_EVBIT, EV_KEY)
        _ioctl(fd, UI_SET_EVBIT, EV_SYN)
        codes = set(KEYS.values()) | set(range(16, 26)) | set(range(30, 39)) | set(range(44, 51))
        for code in sorted(codes):
            _ioctl(fd, UI_SET_KEYBIT, code)
        _ioctl(fd, UI_DEV_SETUP, _uinput_setup(KEYBOARD_NAME, 0x1209, 0xDEC1))
        _ioctl(fd, UI_DEV_CREATE)
        return fd
    except Exception:
        os.close(fd)
        raise


def _create_mouse(path: str) -> int:
    fd = _open_uinput(path)
    try:
        _ioctl(fd, UI_SET_EVBIT, EV_KEY)
        _ioctl(fd, UI_SET_EVBIT, EV_REL)
        _ioctl(fd, UI_SET_EVBIT, EV_SYN)
        for code in MOUSE_BUTTONS.values():
            _ioctl(fd, UI_SET_KEYBIT, code)
        for code in (REL_X, REL_Y, REL_WHEEL):
            _ioctl(fd, UI_SET_RELBIT, code)
        _ioctl(fd, UI_DEV_SETUP, _uinput_setup(MOUSE_NAME, 0x1209, 0xDEC2))
        _ioctl(fd, UI_DEV_CREATE)
        return fd
    except Exception:
        os.close(fd)
        raise
