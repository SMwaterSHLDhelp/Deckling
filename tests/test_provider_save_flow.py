"""Saving a provider must not wait on a model list, for every provider type."""

import asyncio
from pathlib import Path

from ai_assistant import providers
from ai_assistant.catalog import KINDS
from ai_assistant.providers import ModelReport
from ai_assistant.service import AssistantService


def _minimum_payload(kind: str) -> dict:
    info = KINDS[kind]
    payload: dict = {"kind": kind, "name": info.label, "default_model": ""}
    if kind == "custom":
        payload["base_url"] = "http://127.0.0.1:9/v1"
    elif info.default_base_url:
        payload["base_url"] = info.default_base_url
    if info.auth == "required":
        payload["api_key"] = "test-key-not-a-secret"
    return payload


def test_each_provider_saves_with_an_empty_model_then_lists_models(tmp_path, monkeypatch) -> None:
    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"))
    seen: list[str] = []

    def fake_list(record: dict) -> ModelReport:
        assert record.get("default_model", "") == ""
        seen.append(str(record.get("kind")))
        kind = str(record.get("kind"))
        return ModelReport([f"{kind}-a", f"{kind}-b"], [])

    monkeypatch.setattr(providers, "describe_models", fake_list)
    for kind in KINDS:
        saved = service.save_provider(_minimum_payload(kind))
        assert saved["ok"] is True, kind
        provider = saved["provider"]
        assert provider["default_model"] == "", kind
        assert provider["id"]
        listed = asyncio.run(service.list_models(provider["id"]))
        assert listed["ok"] is True, kind
        assert listed["models"] == [f"{kind}-a", f"{kind}-b"]
    assert seen == list(KINDS)


def test_model_list_failure_is_logged_and_does_not_drop_the_provider(tmp_path, monkeypatch) -> None:
    warnings: list[str] = []

    class Host:
        async def emit(self, _event: str, _payload: dict) -> None:
            return None

        def info(self, _message: str, *_args: object) -> None:
            return None

        def warning(self, message: str, *args: object) -> None:
            warnings.append(message % args if args else message)

    service = AssistantService(str(tmp_path / "settings"), str(tmp_path / "runtime"), Host())

    def explode(_record: dict) -> ModelReport:
        raise ValueError("connection refused")

    monkeypatch.setattr(providers, "describe_models", explode)
    saved = service.save_provider(_minimum_payload("ollama"))
    listed = asyncio.run(service.list_models(saved["provider"]["id"]))
    assert saved["ok"] is True
    assert service.store.get_provider(saved["provider"]["id"])["name"] == "Ollama"
    assert listed["ok"] is False
    assert "connection refused" in listed["error"]
    assert any("Model list failed" in line and "connection refused" in line for line in warnings)


def test_settings_rows_activate_from_the_gamepad_and_from_touch() -> None:
    root = Path("src")
    page = (root / "settings" / "SettingsPage.tsx").read_text(encoding="utf-8")
    route = (root / "settings" / "SettingsRoute.tsx").read_text(encoding="utf-8")
    editor = (root / "settings" / "ProviderEditor.tsx").read_text(encoding="utf-8")
    row = (root / "DeckRow.tsx").read_text(encoding="utf-8")
    index = (root / "index.tsx").read_text(encoding="utf-8")
    assert "Focusable" not in page
    assert "onActivate" in row
    assert "onOKButton" in row
    assert "SidebarNavigation" in page
    assert 'title: "Voice"' in page
    assert 'title: "Spoken replies"' in page
    assert 'title: "Privacy and Web"' in page
    assert 'title: "Advanced"' in page
    assert "mountPageShell" not in route
    assert "SettingsRoute" in index
    assert "SettingsDialog" in editor
    assert "Save provider" in editor
    assert "Change type" in editor
    assert "typeLocked" in editor
    assert 'label="Max tokens"' not in editor
    assert "maxTokensLabel" in editor
    labels = (root / "settings" / "maxTokens.ts").read_text(encoding="utf-8")
    assert "Max tokens: Auto (from provider)" in labels
