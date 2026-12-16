"""Tests for background monitors, customizable keybinds, and OpenRouter model presets."""

from __future__ import annotations

from imit8 import api, mcp
from imit8.computer import Screenshot
from imit8.config import DEFAULT_KEYBIND, DEFAULT_MODEL, Config, resolve_model
from imit8.hotkey import format_keybind_label, parse_keybind
from imit8.monitors import MonitorEngine, MonitorStore, parse_monitor_request


class FakeComp:
    def __init__(self, frames: list[bytes]) -> None:
        self._frames = list(frames)

    def screenshot(self) -> Screenshot:
        raw = self._frames.pop(0) if len(self._frames) > 1 else self._frames[0]
        return Screenshot(image=raw, width=100, height=100)


class FakeLLM:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        text = self.replies.pop(0) if self.replies else '{"matched": false}'
        return {"role": "assistant", "content": text}


def test_parse_monitor_request():
    assert parse_monitor_request("monitor Slack for deploy alerts") == ("Slack", "deploy alerts")
    assert parse_monitor_request("watch my screen for build finished") == ("", "build finished")
    assert parse_monitor_request("open spotify and play lofi") is None


def test_monitor_store_and_engine_deduplicates_unchanged_frames(tmp_path):
    store = MonitorStore(tmp_path / "monitors.sqlite")
    mon = store.add("deploy alerts", target_app="Slack", interval_seconds=15)
    assert mon.target_app == "Slack"

    seen_callbacks: list[str] = []
    comp = FakeComp([b"FRAME_A", b"FRAME_A", b"FRAME_B"])
    llm = FakeLLM(
        [
            '{"matched": false, "summary": ""}',
            '{"matched": true, "summary": "Prod deploy started in #releases", "details": "v2.4"}',
        ]
    )
    engine = MonitorEngine(
        store=store,
        config=Config(api_key="sk-test"),
        computer=comp,
        client=llm,
        on_alert=lambda a: seen_callbacks.append(a.summary),
    )

    # Frame A: LLM called once, no match
    assert engine.check_monitor(mon) is None
    assert llm.calls == 1

    # Frame A again: hash unchanged -> 0 LLM calls!
    assert engine.check_monitor(mon) is None
    assert llm.calls == 1

    # Frame B: changed -> LLM called -> alert recorded!
    alert = engine.check_monitor(mon)
    assert alert is not None
    assert alert.summary == "Prod deploy started in #releases"
    assert llm.calls == 2
    assert seen_callbacks == ["Prod deploy started in #releases"]

    unread = store.unread_alerts()
    assert len(unread) == 1
    assert store.mark_seen() == 1
    assert store.unread_alerts() == []


def test_model_presets_and_keybind_parsing():
    assert DEFAULT_MODEL == "openai/gpt-6.3-astra"
    assert DEFAULT_KEYBIND == "caps_lock"
    assert resolve_model("astra") == "openai/gpt-6.3-astra"
    assert resolve_model("astra-6.3") == "openai/gpt-6.3-astra"
    assert resolve_model("gemini") == "google/gemini-4-neon"
    assert resolve_model("jev") == "google/gemini-4-neon"
    assert resolve_model("flash") == "google/gemini-3.8-flash"
    assert resolve_model("anthropic/claude-sonnet-4") == "anthropic/claude-sonnet-4"

    assert parse_keybind("caps_lock") == ["caps_lock"]
    assert parse_keybind("ctrl+option") == ["ctrl", "alt"]
    assert format_keybind_label("caps_lock") == "Caps Lock"
    assert format_keybind_label("ctrl+option", darwin=True) == "ctrl+option"


def test_monitor_api_and_mcp_registration(tmp_path):
    store = MonitorStore(tmp_path / "m.sqlite")
    created = api.add_monitor("urgent DMs", target_app="Slack", store=store)
    assert created["target_app"] == "Slack"
    assert len(api.list_monitors(store=store)) == 1
    assert api.delete_monitor(created["id"], store=store)["deleted"] is True

    names = {t["name"] for t in mcp.TOOLS}
    assert "imit8_monitor_add" in names
    assert "imit8_monitor_alerts" in names


def test_monitor_engine_get_client_builds_openrouter_client(tmp_path):
    store = MonitorStore(tmp_path / "m.sqlite")
    cfg = Config(api_key="test-key", monitor_model="google/gemini-3.8-flash")
    engine = MonitorEngine(store=store, config=cfg, computer=object())
    client = engine._get_client()
    assert client.config.api_key == "test-key"
    assert client.config.model == "google/gemini-3.8-flash"
