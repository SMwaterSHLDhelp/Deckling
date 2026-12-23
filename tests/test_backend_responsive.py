"""The Decky event loop must keep answering while a slow RPC is in flight."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import time
import types
from pathlib import Path

from ai_assistant.hearing import MIC_LEVEL_WAIT_S, HearingEngine
from ai_assistant.store import Store


def _load_plugin(tmp_path: Path):
    fake = types.ModuleType("decky")
    fake.logger = logging.getLogger("decky-responsive")
    fake.DECKY_PLUGIN_SETTINGS_DIR = str(tmp_path / "settings")
    fake.DECKY_PLUGIN_RUNTIME_DIR = str(tmp_path / "runtime")

    async def emit(event: str, payload: dict) -> None:
        return None

    fake.emit = emit
    sys.modules["decky"] = fake
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    if "main" in sys.modules:
        del sys.modules["main"]
    import main

    return main


def test_detect_vision_does_not_stall_health(tmp_path) -> None:
    main = _load_plugin(tmp_path)

    async def run() -> None:
        plugin = main.Plugin()
        await plugin._main()

        def slow(_provider_id: str, _model: str) -> dict:
            time.sleep(0.6)
            return {"ok": True, "mode": "auto", "detected": "unknown", "label": "not sure yet", "sees": False}

        plugin.service.detect_vision = slow  # type: ignore[method-assign]
        pending = asyncio.create_task(plugin.detect_vision("provider", "qwen4-35b-a3b"))
        await asyncio.sleep(0.05)
        started = time.perf_counter()
        health = await plugin.health()
        elapsed = time.perf_counter() - started
        assert health["ok"] is True
        assert elapsed < 0.3
        result = await pending
        assert result["ok"] is True
        await plugin._unload()

    asyncio.run(run())


def test_set_game_context_does_not_stall_health(tmp_path) -> None:
    main = _load_plugin(tmp_path)

    async def run() -> None:
        plugin = main.Plugin()
        await plugin._main()

        def slow(_snapshot: dict) -> dict:
            time.sleep(0.6)
            return {"ok": True, "game": None, "suggestions": []}

        plugin.service.set_game_context = slow  # type: ignore[method-assign]
        pending = asyncio.create_task(plugin.set_game_context({"name": "Hades", "appid": 1145360}))
        await asyncio.sleep(0.05)
        started = time.perf_counter()
        health = await plugin.health()
        elapsed = time.perf_counter() - started
        assert health["ok"] is True
        assert elapsed < 0.3
        result = await pending
        assert result["ok"] is True
        await plugin._unload()

    asyncio.run(run())


def test_look_at_screen_vision_check_does_not_stall_health(tmp_path) -> None:
    main = _load_plugin(tmp_path)

    async def run() -> None:
        plugin = main.Plugin()
        await plugin._main()
        saved = plugin.service.save_provider(
            {
                "kind": "llamacpp",
                "name": "llama.cpp on my PC",
                "base_url": "http://127.0.0.1:8080/v1",
                "default_model": "qwen4-35b-a3b",
            }
        )
        plugin.service.save_voice({"screen_capture": True})

        def slow(_provider: dict, _chosen: str) -> dict:
            time.sleep(0.6)
            return {"ok": False, "vision": False, "error": "text only", "suggestions": []}

        plugin.service._screen_vision_block = slow  # type: ignore[method-assign]
        pending = asyncio.create_task(
            plugin.look_at_screen(
                saved["provider"]["id"],
                "qwen4-35b-a3b",
                "what am I looking at",
                "req-look",
                "Hades",
                "",
                True,
            )
        )
        await asyncio.sleep(0.05)
        started = time.perf_counter()
        health = await plugin.health()
        elapsed = time.perf_counter() - started
        assert health["ok"] is True
        assert elapsed < 0.3
        result = await pending
        assert result["ok"] is False
        await plugin._unload()

    asyncio.run(run())


def test_mic_level_gives_up_when_capture_stays_silent(tmp_path) -> None:
    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "rb", buffering=0)
    writer = os.fdopen(write_fd, "wb", buffering=0)

    class Proc:
        def __init__(self) -> None:
            self.stdout = reader
            self.stderr = io.BytesIO(b"")
            self.returncode = None

        def kill(self) -> None:
            self.returncode = -9
            try:
                writer.close()
            except OSError:
                pass

        def wait(self, timeout: float | None = None) -> int:
            return int(self.returncode or 0)

        def poll(self) -> int | None:
            return self.returncode

    def popen(*_args, **_kwargs):
        return Proc()

    def which(name: str) -> str | None:
        if name in {"parec", "pactl"}:
            return f"/usr/bin/{name}"
        return None

    store = Store(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    engine = HearingEngine(store, python=sys.executable, popen=popen, which=which)
    engine.autostart = False
    started = time.monotonic()
    result = engine.mic_level()
    elapsed = time.monotonic() - started
    try:
        reader.close()
    except OSError:
        pass
    assert elapsed < MIC_LEVEL_WAIT_S + 1.5
    assert result["level"] == 0
