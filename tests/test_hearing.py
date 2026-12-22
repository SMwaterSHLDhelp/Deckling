"""Wake word, speech capture, and phrase routing without a microphone or a model download."""

from __future__ import annotations

import array
import io
import os
import stat
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

from ai_assistant.audio_in import capture_command, deck_audio_env, preferred_source, sources_from_pactl
from ai_assistant.diagnostics import snapshot
from ai_assistant.hearing import (
    FASTER_WORKER,
    WAKE_WORKER,
    HearingEngine,
    _read_until_silence,
    classify_phrase,
    describe_worker_exit,
    start_stderr_drain,
    threshold_for,
    worker_error_text,
)
from ai_assistant.interpreter import system_python
from ai_assistant.service import AssistantService
from ai_assistant.store import Store
from ai_assistant.vad import FRAME_MS, RATE, speech_region

WIDTH = RATE * FRAME_MS // 1000 * 2


def _pcm(ms: int, amplitude: int) -> bytes:
    count = RATE * ms // 1000
    samples = array.array("h", [amplitude] * count)
    return samples.tobytes()


def _engine(tmp_path, **kwargs) -> HearingEngine:
    store = Store(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    kwargs.setdefault("python", sys.executable)
    engine = HearingEngine(store, **kwargs)
    engine.autostart = False
    return engine


def _which(*names: str):
    def which(name: str) -> str | None:
        if name in names:
            return f"/usr/bin/{name}"
        return None

    return which


def test_speech_region_closes_after_silence() -> None:
    spoken = _pcm(300, 8000) + _pcm(900, 0)
    region = speech_region(spoken)
    assert region is not None
    start, end = region
    assert start == 0
    assert end == (300 // FRAME_MS + 700 // FRAME_MS) * WIDTH
    assert speech_region(_pcm(300, 8000) + _pcm(200, 0)) is None
    assert speech_region(_pcm(90, 8000) + _pcm(2000, 0)) is None
    assert speech_region(_pcm(500, 0)) is None


def test_recording_stops_on_silence_and_gives_up_when_nobody_talks() -> None:
    spoken = _pcm(300, 8000) + _pcm(900, 0)

    class Stream:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._offset = 0

        def read(self, count: int) -> bytes:
            chunk = self._data[self._offset : self._offset + count]
            self._offset += len(chunk)
            return chunk

    heard = _read_until_silence(Stream(spoken), threading.Event())
    assert heard.startswith(_pcm(300, 8000)[:WIDTH])
    assert _read_until_silence(Stream(_pcm(4500, 0)), threading.Event()) == b""


def test_phrase_routing() -> None:
    assert classify_phrase("   ", False) == "ignore"
    assert classify_phrase("Stop listening", False) == "stop_listening"
    assert classify_phrase("stop listening please", True) == "stop_listening"
    assert classify_phrase("New chat", False) == "new_chat"
    assert classify_phrase("start a new chat", False) == "new_chat"
    assert classify_phrase("How do I do this?", True) == "screen"
    assert classify_phrase("what am I looking at", False) == "screen"
    assert classify_phrase("Yes!", True) == "confirm"
    assert classify_phrase("go ahead", True) == "confirm"
    assert classify_phrase("do it", True) == "confirm"
    assert classify_phrase("yeah", True) == "confirm"
    assert classify_phrase("yes", False) == "message"
    assert classify_phrase("cancel", True) == "cancel"
    assert classify_phrase("stop", True) == "cancel"
    assert classify_phrase("stop", False) == "message"
    assert classify_phrase("open the map", False) == "message"
    assert classify_phrase("stop", False, True) == "stop_talking"
    assert classify_phrase("stop talking", False, True) == "stop_talking"
    assert classify_phrase("shut up", False, True) == "stop_talking"
    assert classify_phrase("be quiet", False, True) == "stop_talking"
    assert classify_phrase("open the map", False, True) == "ignore"
    assert classify_phrase("what am I looking at", False, True) == "screen"
    assert classify_phrase("stop listening", False, True) == "stop_listening"


def test_sensitivity_maps_onto_a_wake_threshold() -> None:
    assert threshold_for(0) == 0.85
    assert threshold_for(0.5) == 0.55
    assert threshold_for(1) == 0.25
    assert threshold_for(4) == 0.25


def test_capture_as_root_uses_the_deck_session(monkeypatch) -> None:
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/decky/lib")
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    argv, env = capture_command(_which("parec", "runuser"), euid=0)
    assert argv[:5] == ["runuser", "-u", "deck", "--preserve-environment", "--"]
    assert "parec" in argv
    assert "--rate=16000" in argv
    assert "--format=s16le" in argv
    assert "LD_LIBRARY_PATH" not in env
    assert env["PULSE_SERVER"].startswith("unix:/run/user/")
    assert env["PULSE_SERVER"].endswith("/pulse/native")
    assert env["XDG_RUNTIME_DIR"] == env["PULSE_SERVER"].removeprefix("unix:").removesuffix("/pulse/native")
    assert env["USER"] == "deck"
    assert env["HOME"] == "/home/deck"

    record, record_env = capture_command(_which("pw-record"), euid=1000)
    assert record[0] == "pw-record"
    assert "runuser" not in record
    assert "LD_LIBRARY_PATH" not in record_env
    with pytest.raises(RuntimeError, match="PipeWire"):
        capture_command(_which(), euid=1000)
    with pytest.raises(RuntimeError, match="login user"):
        capture_command(_which("parec"), euid=0)


def test_non_root_audio_env_uses_the_runtime_dir(monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/decky/lib")
    env = deck_audio_env(euid=1000, uid=1000)
    assert env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert env["PULSE_SERVER"] == "unix:/run/user/1000/pulse/native"
    assert "LD_LIBRARY_PATH" not in env


def test_hearing_settings_survive_a_normal_save_and_do_not_download(tmp_path) -> None:
    fetched: list[str] = []
    engine = _engine(tmp_path, fetch=lambda url, dest, progress=None: fetched.append(url))
    saved = engine.update(
        {
            "wake_enabled": True,
            "sensitivity": 5,
            "wake_model": "hey_deckling",
            "stt_model": "large-v3",
            "battery_saver": True,
            "debug_audio": True,
        }
    )
    assert saved["wake_enabled"] is True
    assert saved["sensitivity"] == 1
    assert saved["wake_model"] == "hey_jarvis"
    assert saved["stt_model"] == "tiny.en"
    assert [item["id"] for item in saved["wake_models"]] == ["hey_jarvis", "alexa", "hey_mycroft", "hey_rhasspy"]
    chosen = engine.update({"wake_model": "alexa"})
    assert chosen["wake_model"] == "alexa"
    assert engine.store.load_config()["hearing"]["wake_model"] == "alexa"
    assert saved["battery_saver"] is True
    assert engine._thread is None
    assert fetched == []
    engine.store.update_settings("be helpful", "", "")
    config = engine.store.load_config()
    assert config["system_prompt"] == "be helpful"
    assert config["hearing"]["wake_enabled"] is True
    assert config["hearing"]["debug_audio"] is True
    assert config["hearing"]["sensitivity"] == 1
    mode = stat.S_IMODE(os.stat(engine.store.credentials_path).st_mode)
    assert mode == 0o600


def test_install_prefers_faster_whisper_and_keeps_models_in_the_data_dir(tmp_path) -> None:
    destinations: list[str] = []
    envs: list[dict[str, str]] = []

    def fetch(url: str, dest: str, progress=None) -> None:
        destinations.append(dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        Path(dest).write_bytes(b"model")

    def run(command: list[str], env: dict[str, str]) -> None:
        envs.append(env)
        assert "--target" in command
        assert command[command.index("--target") + 1].endswith("/hearing/py")
        if any(part.startswith("openwakeword") for part in command):
            assert "openwakeword==0.4.0" in command

    engine = _engine(tmp_path, fetch=fetch, run=run, machine="x86_64", python="/usr/bin/python")
    public = engine.install()
    assert public["stt_backend"] == "faster-whisper"
    assert public["wake_error"] == ""
    assert "closes after each line" in public["install_message"]
    assert destinations
    assert all(str(tmp_path / "runtime") in dest for dest in destinations)
    assert all("LD_LIBRARY_PATH" not in env and env.get("PYTHONNOUSERSITE") == "1" for env in envs)
    worker = Path(engine.store.runtime_dir, "hearing", "faster_worker.py").read_text(encoding="utf-8")
    assert "download_root" in worker
    assert 'compute_type="int8"' in worker
    assert "os.nice(15)" in WAKE_WORKER
    assert "int8" in FASTER_WORKER


def test_install_falls_back_to_whisper_cpp_when_wheels_fail(tmp_path, monkeypatch) -> None:
    def fetch(url: str, dest: str, progress=None) -> None:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if url.endswith(".tar.gz"):
            payload = b"#!/bin/sh\nprintf '%s\\n' 'heard you'\n"
            info = tarfile.TarInfo("build/whisper-cli")
            info.size = len(payload)
            info.mode = 0o755
            with tarfile.open(dest, "w:gz") as archive:
                archive.addfile(info, io.BytesIO(payload))
            return
        Path(dest).write_bytes(b"model")

    def run(command: list[str], env: dict[str, str]) -> None:
        if "openwakeword" in command or "faster-whisper" in command:
            raise RuntimeError("wheel failed")
        raise AssertionError(command)

    engine = _engine(tmp_path, fetch=fetch, run=run, machine="x86_64")
    public = engine.install()
    assert public["stt_backend"] == "whisper.cpp"
    assert "Push to talk still works" in public["wake_error"]
    binary = Path(engine.store.runtime_dir, "hearing", "whisper", "build", "whisper-cli")
    assert binary.is_file()
    assert os.access(binary, os.X_OK)
    model = Path(engine.store.runtime_dir, "hearing", "whisper", "ggml-tiny.en.bin")
    assert model.is_file()

    def fake_run(argv, **kwargs):
        assert argv[0] == str(binary)
        assert any(item.endswith("ggml-tiny.en.bin") for item in argv)
        assert kwargs["env"]["PULSE_SERVER"].endswith("/pulse/native")
        assert "LD_LIBRARY_PATH" not in kwargs["env"]

        class Completed:
            returncode = 0
            stdout = "heard you\n"
            stderr = ""

        return Completed()

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert engine.transcribe_file(str(tmp_path / "line.wav")) == "heard you"


def test_unknown_whisper_architecture_is_rejected(tmp_path) -> None:
    def fetch(url: str, dest: str, progress=None) -> None:
        raise RuntimeError("offline")

    def run(command: list[str], env: dict[str, str]) -> None:
        raise RuntimeError("wheel failed")

    engine = _engine(tmp_path, fetch=fetch, run=run, machine="mips")
    engine.install()
    assert "no Linux build" in engine.public()["install_message"]


def test_debug_audio_is_kept_at_mode_0600_and_otherwise_deleted(tmp_path) -> None:
    engine = _engine(tmp_path)
    engine.update({"debug_audio": True, "stt_backend": "faster-whisper"})
    seen: list[str] = []

    def transcribe(path: str) -> str:
        seen.append(path)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        return "yes"

    engine.transcribe_file = transcribe
    engine._finish_pcm(b"\x01\x00" * 80)
    assert seen
    assert Path(seen[0]).is_file()
    assert "debug-audio" in seen[0]

    engine.update({"debug_audio": False})

    def fail(path: str) -> str:
        seen.append(path)
        raise RuntimeError("transcribe failed")

    engine.transcribe_file = fail
    with pytest.raises(RuntimeError, match="transcribe failed"):
        engine._finish_pcm(b"\x01\x00" * 80)
    assert not Path(seen[-1]).exists()
    assert "hearing/tmp" in seen[-1].replace("\\", "/")


def test_dispatch_confirm_cancel_screen_and_stop(tmp_path) -> None:
    commands: list[tuple[str, str]] = []
    notes: list[dict] = []
    engine = _engine(
        tmp_path,
        notify=notes.append,
        on_command=lambda action, text: commands.append((action, text)),
        pending=lambda: True,
    )
    engine.update({"wake_enabled": True})
    assert engine.dispatch("go ahead") == "confirm"
    assert commands[-1] == ("confirm", "Yes, go ahead.")
    assert engine.dispatch("what should I do here") == "screen"
    assert commands[-1][0] == "screen"
    assert engine.dispatch("cancel") == "cancel"
    assert engine.dispatch("stop listening") == "stop_listening"
    assert engine.public()["wake_enabled"] is False
    assert engine.public()["phase"] == "off"
    assert any(item.get("action") == "screen" for item in notes)


def test_service_commands_and_activity_do_not_start_a_download(tmp_path) -> None:
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    service.hearing.autostart = False
    saved = service.save_hearing({"wake_enabled": True, "sensitivity": 0.2, "battery_saver": True})
    assert saved["ok"] is True
    assert saved["hearing"]["wake_model"] == "hey_jarvis"
    assert saved["hearing"]["done_sound"] is True
    assert service.hearing._thread is None
    service.hearing._phase = "listening"
    paused = service.set_hearing_activity(True, False)
    assert paused["hearing"]["phase"] == "paused"
    asleep = service.set_hearing_activity(False, True)
    assert asleep["hearing"]["phase"] == "paused"
    service.hearing._busy = True
    assert service.push_to_talk()["ok"] is True
    service.hearing._busy = False
    service.hearing.stop()
    disabled = service.save_hearing({"ptt_enabled": False, "wake_enabled": False})
    assert disabled["hearing"]["ptt_enabled"] is False
    refused = service.push_to_talk()
    assert refused["ok"] is False
    assert "turned off" in refused["error"]

    _sessions, current = service.store.ensure_session()
    service.store.append_message(current["id"], "assistant", "Should I open the map?")
    assert service._hearing_pending() is True
    service.hearing.dispatch("cancel")
    messages = service.store.load_sessions()["sessions"][0]["messages"]
    assert messages[-1]["content"] == "Cancelled."
    service.store.append_message(current["id"], "assistant", "The door is locked.")
    assert service._hearing_pending() is False
    before = service.store.load_sessions()["current_id"]
    service.hearing.dispatch("new chat")
    assert service.store.load_sessions()["current_id"] != before
    stopped = service.stop_listening()
    assert stopped["hearing"]["wake_enabled"] is False
    assert service.state()["hearing"]["ptt_enabled"] is False


def test_faster_whisper_uses_the_model_name_and_the_data_dir(tmp_path, monkeypatch) -> None:
    engine = _engine(tmp_path)
    engine.update({"stt_backend": "faster-whisper", "stt_model": "base.en"})
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/decky/lib")
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs["env"]

        class Completed:
            returncode = 0
            stdout = "open the chest\n"
            stderr = ""

        return Completed()

    monkeypatch.setattr(subprocess, "run", fake_run)
    wav = tmp_path / "line.wav"
    wav.write_bytes(b"RIFF")
    assert engine.transcribe_file(str(wav)) == "open the chest"
    assert captured["argv"][2:5] == ["base.en", str(wav), str(Path(engine.store.runtime_dir, "hearing", "faster"))]
    assert captured["env"]["HF_HOME"].endswith("/hearing/hf")
    assert "LD_LIBRARY_PATH" not in captured["env"]


def test_wake_process_env_drops_decky_library_path(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/decky/lib")
    seen: list[dict] = []

    class Proc:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(b'{"wake": true}\n')

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def popen(argv, **kwargs):
        seen.append(kwargs.get("env") or {})
        return Proc()

    engine = _engine(tmp_path, popen=popen, which=_which("parec"))
    engine.update({"wake_enabled": True, "sensitivity": 1})
    assert engine._listen_once() is True
    assert len(seen) == 2
    assert all("LD_LIBRARY_PATH" not in env for env in seen)
    assert seen[1]["DECKLING_WAKE_THRESHOLD"] == "0.25"
    assert seen[1]["DECKLING_WAKE_MODEL"].endswith("hey_jarvis_v0.1.onnx")
    worker = Path(engine.store.runtime_dir, "hearing", "wake_worker.py").read_text(encoding="utf-8")
    assert "os.nice(15)" in worker
    assert "wakeword_model_paths" in worker
    assert 'inference_framework="onnx"' in worker
    assert 'warnings.filterwarnings("ignore", message=".*CUDAExecutionProvider.*", category=UserWarning)' in worker
    assert '["CPUExecutionProvider"]' in worker
    assert 'kwargs["providers"] = cpu' in worker
    assert 'kwargs.setdefault("providers"' not in worker
    assert 'os.environ[_thread_env] = "1"' in worker
    assert "enable_cpu_mem_arena" in worker
    assert 'wanted = {"melspectrogram.onnx", "embedding_model.onnx", os.path.basename(path)}' in worker
    assert seen[1]["OMP_NUM_THREADS"] == "1"
    assert seen[1]["OPENBLAS_NUM_THREADS"] == "1"


def test_loader_log_line_is_not_a_wake(tmp_path) -> None:
    class Proc:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(b"[main][INFO]: Starting Decky\n")
            self.stderr = io.BytesIO(b"")

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 1

    engine = _engine(tmp_path, popen=lambda *args, **kwargs: Proc(), which=_which("parec"), python="/usr/bin/python3")
    assert engine._listen_once() is False


def test_frozen_loader_is_not_spawned(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("ai_assistant.hearing.frozen_runtime", lambda: True)
    monkeypatch.setattr("ai_assistant.interpreter.frozen_runtime", lambda: True)
    monkeypatch.setattr(os.path, "realpath", lambda path: path)
    engine = _engine(tmp_path, python=sys.executable)
    with pytest.raises(RuntimeError, match="system Python"):
        engine._argv("worker.py")


def test_system_python_skips_the_loader_binary(monkeypatch) -> None:
    monkeypatch.setattr("ai_assistant.interpreter.frozen_runtime", lambda: True)
    monkeypatch.setattr("ai_assistant.interpreter.sys.executable", "/opt/decky/PluginLoader")
    monkeypatch.setattr("ai_assistant.interpreter.os.path.realpath", lambda path: path)
    monkeypatch.setattr("ai_assistant.interpreter.os.access", lambda path, mode: True)

    def which(name: str) -> str | None:
        if name == "python3.13":
            return "/usr/bin/python3"
        return None

    monkeypatch.setattr("ai_assistant.interpreter.shutil.which", which)
    assert system_python() == "/usr/bin/python3"


def test_post_wake_failure_is_isolated_and_recorded(tmp_path) -> None:
    notes: list[dict] = []

    class Proc:
        returncode = 1

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            return (b'{"ok": false, "error": "ModuleNotFoundError: No module named audioop"}\n', b"")

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 1

    engine = _engine(
        tmp_path,
        popen=lambda *args, **kwargs: Proc(),
        notify=notes.append,
        python="/usr/bin/python3",
    )
    engine.update({"wake_enabled": True})
    engine._chime = lambda: None  # type: ignore[method-assign]
    engine._done_chime = lambda: None  # type: ignore[method-assign]
    engine._record_held = lambda: b"\x00\x10" * 800  # type: ignore[method-assign]
    engine._utterance_isolated()
    assert engine._busy is False
    assert any("audioop" in str(item.get("message") or "") for item in notes)
    assert any("audioop" in line for line in snapshot())
    assert engine._phase == "error"


def test_sources_skip_monitors_and_use_the_default() -> None:
    text = (
        "0\taliases.monitor\talsa_output.pci.monitor\n"
        "1\talsa_input.usb\tmodule-alsa-source.c\n"
        "2\talsa_input.built-in\tmodule-alsa-source.c"
    )
    sources = sources_from_pactl(text, "alsa_input.built-in")
    assert [item["name"] for item in sources] == ["alsa_input.usb", "alsa_input.built-in"]
    assert preferred_source(sources, "") == "alsa_input.built-in"
    assert preferred_source(sources, "alsa_input.usb") == "alsa_input.usb"
    assert preferred_source(sources, "missing") == "alsa_input.built-in"
    monitor_default = sources_from_pactl(text, "aliases.monitor")
    assert preferred_source(monitor_default, "") == "alsa_input.usb"
    argv, _env = capture_command(_which("parec"), euid=1000, source="alsa_input.built-in")
    assert "--device=alsa_input.built-in" in argv
    assert "--rate=16000" in argv
    assert "--channels=1" in argv
    bare, _env = capture_command(_which("parec"), euid=1000, source="")
    assert not any(part.startswith("--device=") for part in bare)


def test_frontend_listening_controls_and_no_bundled_models() -> None:
    hearing = Path("src/hearing.ts").read_text(encoding="utf-8")
    screen = Path("src/screenHelp.ts").read_text(encoding="utf-8")
    panel = Path("src/chat/ChatPanel.tsx").read_text(encoding="utf-8")
    settings = Path("src/settings/HearingSection.tsx").read_text(encoding="utf-8")
    assert "face_x" in hearing
    assert "Push to talk" in hearing
    assert "face_y" in screen
    assert "Push to talk" in panel
    assert "Stop listening" not in panel
    assert "Wake word sensitivity" in settings
    assert "hey deckling" in settings
    assert "Test wake word" in settings
    assert "Input level" in settings
    assert 'label="Microphone"' in settings
    assert "System default" in settings
    assert 'label="Wake word"' in settings
    assert "defaultHearing().wake_models" in settings
    assert "Pick the phrase Deckling listens for." in settings
    root = Path(".")
    skipped = {"node_modules", ".git", "dist", "out", ".venv"}
    bundled = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in skipped]
        for name in filenames:
            if name.endswith(".onnx") or name.startswith("ggml-") and name.endswith(".bin"):
                bundled.append(os.path.join(dirpath, name))
    assert bundled == []


CUDA_WARNING = (
    "/home/deck/homebrew/data/Deckling/hearing/py/onnxruntime/capi/"
    "onnxruntime_inference_collection.py:197: UserWarning: Specified provider "
    "'CUDAExecutionProvider' is not in available provider names. Available providers: "
    "'AzureExecutionProvider, CPUExecutionProvider'\n"
    "  warnings.warn(\n"
)


def test_wake_worker_suppresses_cuda_provider_userwarning() -> None:
    assert 'warnings.filterwarnings("ignore", message=".*CUDAExecutionProvider.*", category=UserWarning)' in WAKE_WORKER
    assert '["CPUExecutionProvider"]' in WAKE_WORKER
    preamble = WAKE_WORKER.split("def main", 1)[0]
    script = (
        preamble
        + "\nimport warnings\n"
        + "warnings.warn("
        + "\"Specified provider 'CUDAExecutionProvider' is not in available provider names. "
        + "Available providers: 'AzureExecutionProvider, CPUExecutionProvider'\", "
        + "UserWarning)\n"
        + "print('worker-ok')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == "worker-ok"
    assert "CUDAExecutionProvider" not in completed.stderr
    assert "UserWarning" not in completed.stderr


def test_worker_error_text_skips_cuda_warning_and_keeps_the_crash_tail() -> None:
    stderr = (
        CUDA_WARNING
        + "Traceback (most recent call last):\n"
        + '  File "wake_worker.py", line 112, in main\n'
        + "    model = Model(wakeword_models=[path], inference_framework=\"onnx\")\n"
        + "RuntimeError: wake model is unreadable\n"
    )
    clipped = stderr[:300]
    assert "warni" in clipped
    assert "wake model is unreadable" not in clipped
    detail = worker_error_text(stderr, returncode=1)
    assert detail == "RuntimeError: wake model is unreadable"
    assert "CUDAExecutionProvider" not in detail
    assert "UserWarning" not in detail
    assert worker_error_text(CUDA_WARNING, returncode=0) == ""
    assert worker_error_text(CUDA_WARNING, returncode=1) == "wake worker exited 1"


def _write_wake_model(engine: HearingEngine) -> None:
    path = Path(engine._model_path(engine.public()["wake_model"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"model")


class _Proc:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> None:
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode

    def poll(self) -> int:
        return self.returncode

    def kill(self) -> None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


def test_wake_test_surfaces_the_crash_hidden_behind_the_cuda_warning(tmp_path) -> None:
    notes: list[dict] = []
    crash = (
        CUDA_WARNING
        + "Traceback (most recent call last):\n"
        + '  File "wake_worker.py", line 112, in main\n'
        + "RuntimeError: wake model is unreadable\n"
    )
    procs = [
        _Proc(stdout=b"", stderr=b"", returncode=0),
        _Proc(stdout=b"", stderr=crash.encode(), returncode=1),
    ]

    def popen(argv, **kwargs):
        return procs.pop(0)

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), notify=notes.append, python=sys.executable)
    _write_wake_model(engine)
    engine._wake_test()
    messages = [str(item.get("message") or "") for item in notes if item.get("phase") == "error"]
    assert messages
    assert any("wake model is unreadable" in message for message in messages)
    assert all("CUDAExecutionProvider" not in message for message in messages)
    assert all("UserWarning" not in message for message in messages)
    assert all("warni" not in message for message in messages)


def test_service_saves_the_selected_wake_word(tmp_path) -> None:
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    service.hearing.autostart = False
    listed = service.state()["hearing"]
    assert [item["id"] for item in listed["wake_models"]] == ["hey_jarvis", "alexa", "hey_mycroft", "hey_rhasspy"]
    saved = service.save_hearing({"wake_model": "hey_mycroft", "wake_enabled": True})
    assert saved["ok"] is True
    assert saved["hearing"]["wake_model"] == "hey_mycroft"
    assert saved["hearing"]["wake_enabled"] is True
    assert service.state()["hearing"]["wake_model"] == "hey_mycroft"
    refused = service.save_hearing({"wake_model": "hey_deckling"})
    assert refused["hearing"]["wake_model"] == "hey_jarvis"


def test_listen_once_keeps_reading_until_the_wake_word(tmp_path) -> None:
    class Proc:
        def __init__(self, stdout: bytes = b"") -> None:
            self.stdout = io.BytesIO(stdout)
            self.stderr = io.BytesIO(b"")
            self.returncode = 0

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    lines = b'{"wake": false, "score": 0.1}\nnot-json\n{"wake": true, "score": 0.91}\n'
    procs = [Proc(), Proc(lines)]

    engine = _engine(tmp_path, popen=lambda *args, **kwargs: procs.pop(0), which=_which("parec"))
    engine.update({"wake_enabled": True})
    assert engine._listen_once() is True


def test_listen_once_survives_a_stderr_flood(tmp_path) -> None:
    flood = b"CUDAExecutionProvider " + (b"E" * 120000) + b"\n"

    class Proc:
        def __init__(self, stdout=None, stderr: bytes = b"") -> None:
            self.stdout = stdout if stdout is not None else io.BytesIO(b"")
            self.stderr = io.BytesIO(stderr)
            self.returncode = 0

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    procs = [Proc(), Proc(stdout=io.BytesIO(b'{"wake": true, "score": 0.88}\n'), stderr=flood)]
    engine = _engine(tmp_path, popen=lambda *args, **kwargs: procs.pop(0), which=_which("parec"))
    engine.update({"wake_enabled": True})
    assert engine._listen_once() is True


def test_wake_worker_overrides_cuda_provider_requests() -> None:
    preamble = WAKE_WORKER.split("def main", 1)[0]
    script = (
        preamble
        + "\n"
        + "class FakeSession:\n"
        + "    def __init__(self, *args, **kwargs):\n"
        + "        self.providers = kwargs.get('providers')\n"
        + "import types, sys\n"
        + "fake = types.ModuleType('onnxruntime')\n"
        + "fake.InferenceSession = FakeSession\n"
        + "sys.modules['onnxruntime'] = fake\n"
        + "_prefer_cpu_provider()\n"
        + "session = fake.InferenceSession('model.onnx', providers=['CUDAExecutionProvider', 'CPUExecutionProvider'])\n"
        + "assert session.providers == ['CPUExecutionProvider'], session.providers\n"
        + "print('cpu-only')\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "cpu-only"


def test_changing_the_wake_word_restarts_listening(tmp_path) -> None:
    started: list[str] = []

    class Proc:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")
            self.returncode = 0

        def poll(self) -> int:
            return 0

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def popen(argv, **kwargs):
        started.append(str(argv[0]))
        return Proc()

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), python=sys.executable)
    engine.autostart = True
    engine.install = lambda: engine.public()  # type: ignore[method-assign]
    engine.update({"wake_enabled": True, "wake_model": "hey_jarvis"})
    thread = engine._thread
    assert thread is not None
    engine.update({"wake_model": "alexa"})
    assert engine.public()["wake_model"] == "alexa"
    assert engine._thread is not None
    assert engine._thread is not thread
    engine.stop()


def test_stderr_drain_collects_a_pipe_without_blocking() -> None:
    from ai_assistant.hearing import read_proc_stderr

    proc = _Proc(stderr=b"hello stderr\n")
    start_stderr_drain(proc)
    assert "hello stderr" in read_proc_stderr(proc)


def test_listen_once_does_not_deadlock_when_worker_stderr_is_a_full_pipe(tmp_path) -> None:
    script = (
        "import sys, time\n"
        "sys.stderr.write('E' * 120000)\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write('{\"wake\": true, \"score\": 0.99}\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(2)\n"
    )

    class Mic:
        def __init__(self) -> None:
            read_fd, write_fd = os.pipe()
            self.stdout = os.fdopen(read_fd, "rb", buffering=0)
            self._write_fd = write_fd
            self.stderr = io.BytesIO(b"")
            self.returncode = 0

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            self.returncode = 0
            try:
                os.close(self._write_fd)
            except OSError:
                pass

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    def popen(argv, **kwargs):
        if argv and "parec" in str(argv[0]):
            return Mic()
        return subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=kwargs.get("stdin"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), python=sys.executable)
    engine.update({"wake_enabled": True})
    finished = threading.Event()
    result: dict[str, bool] = {}

    def run() -> None:
        result["woke"] = engine._listen_once()
        finished.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert finished.wait(4), "wake listen deadlocked on a full worker stderr pipe"
    assert result["woke"] is True


def test_wake_test_does_not_surface_a_cuda_warning_when_the_worker_exits_cleanly(tmp_path) -> None:
    notes: list[dict] = []
    procs = [
        _Proc(stdout=b"", stderr=b"", returncode=0),
        _Proc(stdout=b"", stderr=CUDA_WARNING.encode(), returncode=0),
    ]

    def popen(argv, **kwargs):
        return procs.pop(0)

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), notify=notes.append, python=sys.executable)
    _write_wake_model(engine)
    engine._wake_test()
    errors = [item for item in notes if item.get("phase") == "error"]
    assert errors == []
    joined = " ".join(str(item.get("message") or "") for item in notes)
    assert "CUDAExecutionProvider" not in joined
    assert "UserWarning" not in joined


class _BlockingStdout:
    def __init__(self) -> None:
        self._closed = threading.Event()

    def readline(self) -> bytes:
        self._closed.wait(5)
        return b""

    def read(self, count: int = -1) -> bytes:
        self._closed.wait(5)
        return b""

    def close(self) -> None:
        self._closed.set()


class _KillableProc:
    def __init__(self, stdout=None, stderr: bytes = b"", returncode: int | None = None) -> None:
        self.stdout = stdout if stdout is not None else _BlockingStdout()
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.pid = 1

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9
        closer = getattr(self.stdout, "close", None)
        if callable(closer):
            closer()

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self.returncode is None else self.returncode


def _errors(notes: list[dict]) -> list[str]:
    return [str(item.get("message") or "") for item in notes if item.get("phase") == "error"]


def test_intentional_stop_does_not_surface_sigkill(tmp_path) -> None:
    notes: list[dict] = []
    created: list[_KillableProc] = []

    def popen(argv, **kwargs):
        proc = _KillableProc()
        created.append(proc)
        return proc

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), notify=notes.append, python=sys.executable)
    engine.update({"wake_enabled": True})
    finished = threading.Event()

    def run() -> None:
        engine._listen_once()
        finished.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(50):
        if len(created) >= 2:
            break
        threading.Event().wait(0.02)
    engine.stop()
    assert finished.wait(3)
    assert _errors(notes) == []
    assert engine._last_failure == ""


def test_wake_test_does_not_surface_sigkill_from_the_listen_worker(tmp_path) -> None:
    notes: list[dict] = []
    created: list[_KillableProc] = []

    def popen(argv, **kwargs):
        proc = _KillableProc(stdout=_BlockingStdout() if len(created) % 2 else io.BytesIO(b""))
        created.append(proc)
        return proc

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), notify=notes.append, python=sys.executable)
    engine.update({"wake_enabled": True})
    _write_wake_model(engine)
    finished = threading.Event()

    def run() -> None:
        engine._listen_once()
        finished.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(50):
        if len(created) >= 2:
            break
        threading.Event().wait(0.02)
    engine.start_wake_test()
    assert finished.wait(3)
    threading.Event().wait(0.2)
    engine.stop_wake_test()
    messages = _errors(notes)
    assert messages == []
    assert all("exited -9" not in message for message in messages)
    assert engine._last_failure == ""


def test_settings_restart_does_not_surface_sigkill(tmp_path) -> None:
    notes: list[dict] = []
    created: list[_KillableProc] = []

    def popen(argv, **kwargs):
        proc = _KillableProc()
        created.append(proc)
        return proc

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), notify=notes.append, python=sys.executable)
    engine.autostart = True
    engine.install = lambda: engine.public()  # type: ignore[method-assign]
    engine.update({"wake_enabled": True, "wake_model": "hey_jarvis"})
    for _ in range(50):
        if len(created) >= 2:
            break
        threading.Event().wait(0.02)
    engine.update({"wake_model": "alexa"})
    threading.Event().wait(0.3)
    engine.stop()
    assert _errors(notes) == []
    assert engine.public()["wake_model"] == "alexa"


def test_pause_does_not_surface_sigkill(tmp_path) -> None:
    notes: list[dict] = []
    created: list[_KillableProc] = []

    def popen(argv, **kwargs):
        proc = _KillableProc()
        created.append(proc)
        return proc

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), notify=notes.append, python=sys.executable)
    engine.update({"wake_enabled": True, "battery_saver": True})
    engine._phase = "listening"
    finished = threading.Event()

    def run() -> None:
        engine._listen_once()
        finished.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(50):
        if len(created) >= 2:
            break
        threading.Event().wait(0.02)
    engine.set_activity(True, False)
    assert finished.wait(3)
    assert _errors(notes) == []


def test_unexpected_sigkill_explains_oom_and_phase(tmp_path) -> None:
    notes: list[dict] = []
    procs = [
        _KillableProc(stdout=io.BytesIO(b""), returncode=0),
        _KillableProc(stdout=io.BytesIO(b'{"ready": true}\n'), stderr=b"", returncode=-9),
    ]

    def popen(argv, **kwargs):
        return procs.pop(0)

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), notify=notes.append, python=sys.executable)
    engine.update({"wake_enabled": True})
    assert engine._listen_once() is False
    messages = _errors(notes)
    assert messages
    assert any("SIGKILL" in message and "listening" in message for message in messages)
    assert any("OOM killer" in message or "memory" in message for message in messages)
    assert all(message != "wake worker exited -9" for message in messages)


def test_describe_worker_exit_keeps_crash_tail_and_startup_sigkill() -> None:
    crash = describe_worker_exit(
        "Traceback (most recent call last):\nRuntimeError: wake model is unreadable\n",
        returncode=1,
        phase="startup",
    )
    assert crash == "RuntimeError: wake model is unreadable"
    killed = describe_worker_exit("", returncode=-9, phase="startup")
    assert "SIGKILL" in killed
    assert "startup" in killed
    assert "wake worker exited -9" not in killed
    assert describe_worker_exit(CUDA_WARNING, returncode=0) == ""


def test_wake_worker_caps_threads_before_importing_onnxruntime() -> None:
    preamble = WAKE_WORKER.split("def main", 1)[0]
    script = preamble + "\nimport os\nprint(os.environ['OMP_NUM_THREADS'], os.environ['ORT_NUM_THREADS'])\n"
    completed = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "1 1"
    assert WAKE_WORKER.index("OMP_NUM_THREADS") < WAKE_WORKER.index("import numpy")
    assert "Model()" not in WAKE_WORKER
    assert "wakeword_model_paths=[path]" in WAKE_WORKER
    assert "for name in os.listdir(source):\n            if name.endswith(\".onnx\"):" not in WAKE_WORKER


def test_mic_level_does_not_open_a_second_capture_while_listening(tmp_path) -> None:
    opens: list[str] = []

    class Proc:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(b'{"wake": true}\n')
            self.stderr = io.BytesIO(b"")
            self.stdin = io.BytesIO()

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def popen(argv, **kwargs):
        opens.append(str(argv[0]) if argv else "")
        return Proc()

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), python=sys.executable)
    engine.update({"wake_enabled": True})
    engine._phase = "listening"
    engine._mic_held = True
    engine._input_level = 0.42
    before = len(opens)
    level = engine.mic_level()
    assert level["ok"] is True
    assert level["level"] == 0.42
    assert level.get("shared") is True
    assert len(opens) == before


def test_wake_keeps_the_same_mic_for_the_command(tmp_path) -> None:
    captures = {"count": 0}

    class Mic:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(_pcm(400, 8000) + _pcm(900, 0))
            self.stderr = io.BytesIO(b"")
            self.returncode = 0
            self.killed = False

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    class Brain:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(b'{"ready": true}\n{"wake": true, "score": 0.9}\n')
            self.stderr = io.BytesIO(b"")
            self.stdin = io.BytesIO()
            self.returncode = 0

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    mic = Mic()

    def popen(argv, **kwargs):
        if argv and "parec" in str(argv[0]):
            captures["count"] += 1
            return mic
        return Brain()

    engine = _engine(tmp_path, popen=popen, which=_which("parec"), python=sys.executable)
    engine.update({"wake_enabled": True})
    engine._chime = lambda: None  # type: ignore[method-assign]
    engine._done_chime = lambda: None  # type: ignore[method-assign]
    engine.transcribe_file = lambda path: "open the map"  # type: ignore[method-assign]
    engine._run_voice_worker = lambda wav_path="": {"ok": True, "text": "open the map"}  # type: ignore[method-assign]
    assert engine._listen_once() is True
    assert engine._live_mic is mic
    assert mic.killed is False
    engine._utterance_isolated()
    assert captures["count"] == 1
    assert mic.killed is True
    assert engine._live_mic is None
