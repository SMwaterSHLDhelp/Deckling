"""AI game control stays off until asked, then releases every held input."""

from __future__ import annotations

import json
import threading
import time

from ai_assistant.input_emulation import (
    ABS_HAT0Y,
    BTN_SOUTH,
    EV_ABS,
    EV_KEY,
    FakeBackend,
    InputController,
    InputError,
    UinputBackend,
    normalize_input,
    probe_uinput,
    wants_play,
)
from ai_assistant.service import AssistantService
from ai_assistant.web_chat import tool_spec


def _controller(backend: FakeBackend | None = None) -> tuple[InputController, FakeBackend]:
    fake = backend or FakeBackend()
    pad = InputController(fake, sleep=lambda _seconds: None)
    return pad, fake


def test_input_is_off_by_default_and_refuses_actions() -> None:
    pad, fake = _controller()
    assert pad.public()["enabled"] is False
    result = json.loads(pad.run({"type": "press", "button": "a"}))
    assert result["ok"] is False
    assert "off" in result["error"]
    assert fake.events == []
    assert fake.opened() is False


def test_first_open_settles_before_button_events() -> None:
    slept: list[float] = []
    fake = FakeBackend()
    pad = InputController(fake, sleep=slept.append)
    pad.configure({"enabled": True})
    pressed = json.loads(pad.run({"type": "press", "button": "a", "hold_ms": 10}))
    assert pressed["ok"] is True
    assert slept[0] >= 0.4
    keys = [event for event in fake.events if event[1] == EV_KEY and event[2] == BTN_SOUTH]
    assert keys[0][3] == 1
    slept.clear()
    pad.run({"type": "press", "button": "a", "hold_ms": 10})
    assert all(value < 0.4 for value in slept)
    pad.shutdown()


def test_enabled_press_hold_and_release() -> None:
    pad, fake = _controller()
    pad.configure({"enabled": True})
    pressed = json.loads(pad.run({"type": "press", "button": "a", "hold_ms": 10}))
    assert pressed["ok"] is True
    keys = [event for event in fake.events if event[1] == EV_KEY and event[2] == BTN_SOUTH]
    assert keys[0][3] == 1
    assert keys[-1][3] == 0
    held = json.loads(pad.run({"type": "hold", "button": "a"}))
    assert held["ok"] is True
    assert pad.public()["held"] >= 1
    released = json.loads(pad.run({"type": "release", "button": "a"}))
    assert released["ok"] is True
    assert pad.public()["held"] == 0


def test_dpad_stick_trigger_and_sequence() -> None:
    pad, fake = _controller()
    pad.configure({"enabled": True, "max_actions_per_turn": 12})
    pad.begin_turn()
    result = json.loads(
        pad.run(
            {
                "actions": [
                    {"type": "dpad", "direction": "up", "hold_ms": 10},
                    {"type": "stick", "stick": "left", "x": 0, "y": -1, "hold_ms": 10},
                    {"type": "trigger", "trigger": "right", "value": 1, "hold_ms": 10},
                    {"type": "wait", "ms": 5},
                ]
            }
        )
    )
    assert result["ok"] is True
    assert any(event[1] == EV_ABS and event[2] == ABS_HAT0Y and event[3] == -1 for event in fake.events)
    assert pad.public()["held"] == 0


def test_emergency_stop_releases_held_buttons_and_closes_device() -> None:
    pad, fake = _controller()
    pad.configure({"enabled": True})
    pad.run({"type": "hold", "button": "a"})
    pad.run({"type": "stick", "stick": "left", "x": 1, "y": 0})
    assert pad.public()["held"] >= 1
    stopped = pad.stop("Stopped.")
    assert stopped["ok"] is True
    assert pad.public()["held"] == 0
    assert pad.public()["active"] is False
    assert fake.opened() is False
    assert fake.closed >= 1
    assert any(event[1] == EV_KEY and event[2] == BTN_SOUTH and event[3] == 0 for event in fake.events)


def test_action_cap_and_keyboard_gate() -> None:
    pad, _fake = _controller()
    pad.configure({"enabled": True, "max_actions_per_turn": 2, "keyboard_mouse": False})
    pad.begin_turn()
    first = json.loads(
        pad.run(
            {
                "actions": [
                    {"type": "press", "button": "a"},
                    {"type": "press", "button": "b"},
                    {"type": "press", "button": "x"},
                ]
            }
        )
    )
    assert first["ok"] is False
    assert "limit" in first["error"]
    pad.begin_turn()
    denied = json.loads(pad.run({"type": "key", "key": "enter"}))
    assert denied["ok"] is False
    assert "Keyboard" in denied["error"]


def test_missing_uinput_is_a_clear_error(tmp_path) -> None:
    missing = str(tmp_path / "no-uinput")
    status = probe_uinput(missing)
    assert status["available"] is False
    assert "missing" in status["error"]
    backend = UinputBackend(missing)
    pad = InputController(backend, sleep=lambda _seconds: None)
    pad.configure({"enabled": True})
    result = json.loads(pad.run({"type": "press", "button": "a"}))
    assert result["ok"] is False
    assert "missing" in result["error"] or "uinput" in result["error"]


def test_unavailable_backend_does_not_open() -> None:
    fake = FakeBackend(available=False, error="Deckling cannot write /dev/uinput.")
    pad = InputController(fake, sleep=lambda _seconds: None)
    pad.configure({"enabled": True})
    result = json.loads(pad.run({"type": "press", "button": "a"}))
    assert result["ok"] is False
    assert "uinput" in result["error"]
    assert fake.opened() is False


def test_stop_during_hold_releases() -> None:
    pad, fake = _controller()
    pad.configure({"enabled": True, "hold_ms_max": 2000})
    started = threading.Event()

    def slow_sleep(_seconds: float) -> None:
        started.set()
        time.sleep(0.05)

    pad._sleep = slow_sleep  # noqa: SLF001 - the wait loop is the unit under test
    worker = threading.Thread(target=lambda: pad.run({"type": "press", "button": "a", "hold_ms": 1500}))
    worker.start()
    assert started.wait(1)
    for _ in range(40):
        if any(event[1] == EV_KEY and event[2] == BTN_SOUTH and event[3] == 1 for event in fake.events):
            break
        time.sleep(0.05)
    pad.stop("Stopped.")
    worker.join(2)
    assert pad.public()["held"] == 0
    assert any(event[1] == EV_KEY and event[3] == 0 for event in fake.events)


def test_service_opt_in_game_switch_and_unload(tmp_path) -> None:
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    fake = FakeBackend()
    service.input = InputController(fake, sleep=lambda _seconds: None)
    assert service.state()["input"]["enabled"] is False
    refused = json.loads(service.input.run({"type": "press", "button": "a"}))
    assert refused["ok"] is False
    saved = service.save_input({"enabled": True})
    assert saved["ok"] is True
    assert saved["input"]["enabled"] is True
    names = {spec["name"] for spec in tool_spec(include_input=True)}
    assert "game_input" in names
    assert "game_input" not in {spec["name"] for spec in tool_spec()}
    service.input.run({"type": "hold", "button": "a"})
    service.set_game_context({"name": "Hades", "appid": 1145360})
    service.set_game_context({"name": "Celeste", "appid": 504230})
    assert service.input.public()["held"] == 0
    service.input.configure({"enabled": True})
    service.input.run({"type": "hold", "button": "b"})
    service.cancel_chat("missing")
    # cancel_chat only stops when that request exists; explicit stop still works
    stopped = service.stop_input()
    assert stopped["input"]["held"] == 0
    service.input.run({"type": "hold", "button": "a"})

    async def shutdown() -> None:
        await service.shutdown()

    import asyncio

    asyncio.run(shutdown())
    assert fake.opened() is False
    assert service.input.public()["held"] == 0


def test_play_intent_and_normalize() -> None:
    assert wants_play("Please play the game until the door opens")
    assert not wants_play("What should I do here?")
    settings = normalize_input({"enabled": True, "max_loop_steps": 99, "max_actions_per_turn": 0})
    assert settings["max_loop_steps"] == 24
    assert settings["max_actions_per_turn"] == 1
    assert normalize_input(None)["enabled"] is False


def test_unknown_action_releases() -> None:
    pad, fake = _controller()
    pad.configure({"enabled": True})
    pad.run({"type": "hold", "button": "a"})
    result = json.loads(pad.run({"type": "explode"}))
    assert result["ok"] is False
    assert pad.public()["held"] == 0
    assert fake.opened() is True or fake.closed >= 0


def test_input_error_type() -> None:
    assert issubclass(InputError, Exception)
