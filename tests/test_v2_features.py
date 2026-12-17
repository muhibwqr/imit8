"""Tests for imit8 v2: overlay, Guide mode, live steering, self-healing replay, voice & Studio."""

from __future__ import annotations

import json
from dataclasses import dataclass

from imit8 import api, mcp
from imit8.agent import Agent, Event
from imit8.computer import CURSOR_SPEEDS, Computer, Screenshot
from imit8.config import Config
from imit8.elements import Element
from imit8.flows import FlowStore
from imit8.hotkey import DoubleEscapeDetector, HoldToTalk
from imit8.overlay import Annotation, OverlayState, parse_inline_tags
from imit8.schedule import ScheduleStore
from imit8.studio import StudioBackend
from imit8.voice import Speaker, Transcriber


class FakeComputer:
    def __init__(self, scale: float = 0.5) -> None:
        self.actions: list[tuple] = []
        self.scope = None
        self.action_delay = 0.0
        self.cursor_speed = "fast"
        self._scale = scale

    def screenshot(self) -> Screenshot:
        return Screenshot(image=b"\xff\xd8fake", width=640, height=400)

    def to_logical(self, x: float, y: float) -> tuple[int, int]:
        return int(x / self._scale), int(y / self._scale)

    def click(self, x, y, button="left", clicks=1):
        self.actions.append(("click", x, y, button, clicks))

    def click_at(self, x, y):
        self.actions.append(("click_at", x, y))

    def type_text(self, text):
        self.actions.append(("type_text", text))

    def key(self, keys):
        self.actions.append(("key", keys))

    def launch(self, name):
        self.actions.append(("launch", name))

    def scroll(self, x, y, amount):
        self.actions.append(("scroll", x, y, amount))

    def drag(self, x1, y1, x2, y2):
        self.actions.append(("drag", x1, y1, x2, y2))


class ScriptedClient:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict]] = []

    def complete(self, messages, tools=None, timeout=120.0):
        self.calls.append(json.loads(json.dumps(messages)))
        return self.responses.pop(0)


def _tool_call(name: str, args: dict, call_id: str = "c1") -> dict:
    return {
        "tool_calls": [
            {"id": call_id, "function": {"name": name, "arguments": json.dumps(args)}}
        ]
    }


def test_parse_inline_tags_extracts_annotations_and_cleans_text():
    raw = (
        "Click here [POINT:120,240:Layer Mask] and watch "
        "[CIRCLE:300,150,40:Inspector] then [ARROW:10,20,300,150:Drag]"
    )
    clean, anns = parse_inline_tags(raw)
    assert "[POINT" not in clean and "[CIRCLE" not in clean and "[ARROW" not in clean
    assert clean == "Click here and watch then"
    assert [a.kind for a in anns] == ["point", "circle", "arrow"]
    assert anns[0].x == 120 and anns[0].label == "Layer Mask"
    assert anns[1].radius == 40
    assert anns[2].x2 == 300 and anns[2].y2 == 150


def test_overlay_state_pointer_easing_fade_and_theme():
    state = OverlayState(theme="midnight")
    state.set_theme("neon", text_color="#ffffff", bg_color="#000000")
    assert state.theme.name == "neon"
    assert state.effective_text_color == "#ffffff"
    assert state.effective_bg_color == "#000000"

    t0 = 100.0
    state.add(Annotation(kind="point", x=500, y=300, label="Save", ttl=2.0, created_at=t0))
    assert state.pointer.visible is True
    assert state.tick(dt=0.05, now=t0 + 0.1) is True
    # After TTL expires, annotations & pointer clear automatically.
    assert state.tick(dt=0.05, now=t0 + 2.5) is False
    assert state.annotations == []
    assert state.pointer.visible is False


def test_guide_mode_annotates_without_clicking(tmp_path):
    comp = FakeComputer(scale=0.5)
    client = ScriptedClient(
        [
            _tool_call("annotate", {"kind": "circle", "x": 100, "y": 50, "label": "Mask"}),
            _tool_call(
                "answer",
                {
                    "text": "Hit the mask icon [POINT:100,50:Mask] on the right.",
                    "theme": "amber",
                },
            ),
        ]
    )
    agent = Agent(
        config=Config(verify_done=False),
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "db.sqlite"),
    )
    events: list[Event] = []
    history: list[dict] = []
    res = agent.guide("how do I add a mask?", on_event=events.append, history=history)

    assert res.status == "success"
    assert res.mode == "guide"
    assert comp.actions == []  # Guide mode NEVER touches mouse/keyboard
    assert "[POINT" not in res.summary
    # Screenshot coords (100, 50) mapped by scale=0.5 -> logical (200, 100)
    ann_events = [e for e in events if e.kind == "annotate"]
    assert any(e.data.get("kind") == "circle" and e.data.get("x") == 200 for e in ann_events)
    assert any(e.data.get("kind") == "point" and e.data.get("y") == 100 for e in ann_events)
    assert any(e.kind == "theme" and e.data.get("theme") == "amber" for e in events)
    assert len(history) >= 3


def test_live_mid_flight_steering_injects_redirect(tmp_path):
    comp = FakeComputer()
    client = ScriptedClient(
        [
            _tool_call("click", {"x": 10, "y": 20}),
            _tool_call("done", {"success": True, "summary": "switched to dark theme"}),
        ]
    )
    agent = Agent(
        config=Config(verify_done=False),
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "db.sqlite"),
    )
    events: list[Event] = []

    def on_event(ev: Event) -> None:
        events.append(ev)
        if ev.kind == "action":
            agent.steer("actually pick the dark theme")

    res = agent.run("change theme", on_event=on_event)
    assert res.status == "success"
    assert any(e.kind == "steer" and "dark theme" in e.text for e in events)
    # Second model call must contain the live steering message
    second_call = client.calls[1]
    assert any(
        isinstance(m.get("content"), str) and "[LIVE USER STEERING]" in m["content"]
        for m in second_call
    )


def test_semantic_self_healing_replay_follows_moved_element(tmp_path):
    store = FlowStore(tmp_path / "db.sqlite")
    flow = store.record_run(
        "click export",
        status="success",
        steps=1,
        duration=0.4,
        trace=[
            {
                "name": "click_at",
                "arguments": {"x": 100, "y": 100, "role": "AXButton", "label": "Export Frame"},
            }
        ],
    )
    pressed = []

    class LiveEl(Element):
        def press(self) -> bool:
            pressed.append((self.label, self.x, self.y))
            return True

    # Button moved from (100, 100) to (420, 310)!
    live_elements = lambda: ("Figma", [LiveEl(0, "AXButton", "Export Frame", 420, 310)])  # noqa: E731
    comp = FakeComputer()
    agent = Agent(
        config=Config(verify_done=False), computer=comp, client=ScriptedClient([]), store=store
    )
    events: list[Event] = []
    res = agent.replay(flow, on_event=events.append, elements_fn=live_elements)

    assert res.status == "success"
    assert pressed == [("Export Frame", 420, 310)]
    assert comp.actions == []  # Pressed natively without falling back to stale coords
    assert any("self-healed" in e.text for e in events)


def test_double_escape_and_hold_to_talk_detectors():
    stops: list[str] = []
    esc = DoubleEscapeDetector("ESC", lambda: stops.append("stop"), window=0.45)
    esc.press("ESC", now=1.0)
    assert stops == []
    esc.press("ESC", now=1.2)
    assert stops == ["stop"]
    # Slow second press does not trigger
    esc.press("ESC", now=2.0)
    esc.press("ESC", now=3.0)
    assert stops == ["stop"]

    voice_events: list[str] = []
    ptt = HoldToTalk(
        ["ctrl", "alt"],
        on_start=lambda: voice_events.append("start"),
        on_stop=lambda: voice_events.append("stop"),
        hold_threshold=0.35,
    )
    ptt.press("ctrl", now=0.0)
    ptt.press("alt", now=0.05)
    assert ptt.poll(now=0.2) is False
    assert ptt.poll(now=0.5) is True
    assert voice_events == ["start"]
    ptt.release("alt", now=1.1)
    assert voice_events == ["start", "stop"]


def test_computer_cursor_speed_and_to_logical():
    c = Computer(cursor_speed="slow")
    assert c.move_duration == CURSOR_SPEEDS["slow"]
    c.cursor_speed = "instant"
    assert c.move_duration == 0.0
    assert c.to_logical(100, 50) == (100, 50)


def test_voice_speaker_and_transcriber_api():
    sp = Speaker(backend="none")
    assert sp.resolved_backend() == "none"
    assert sp.speak("hello") is False

    @dataclass
    class FakeResp:
        status_code: int = 200
        text: str = '{"text": "open spotify"}'

        def json(self):
            return {"text": "open spotify"}

    class FakeSession:
        def post(self, url, **kwargs):
            return FakeResp()

    tr = Transcriber(Config(openai_api_key="sk-test"), session=FakeSession())
    assert tr.transcribe_wav(b"RIFF....") == "open spotify"


def test_api_guide_and_mcp_tool_registered(tmp_path):
    tool_names = [t["name"] for t in mcp.TOOLS]
    assert "imit8_guide" in tool_names

    comp = FakeComputer(scale=1.0)
    client = ScriptedClient([_tool_call("answer", {"text": "Click Save [POINT:50,60:Save]"})])
    agent = Agent(
        config=Config(verify_done=False),
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "db.sqlite"),
    )
    out = api.guide("where is save?", agent=agent)
    assert out["mode"] == "guide"
    assert out["answer"] == "Click Save"
    assert len(out["annotations"]) >= 2


def test_studio_backend_state_settings_annotate_and_steer(tmp_path):
    store = FlowStore(tmp_path / "flows.sqlite")
    backend = StudioBackend(
        config=Config(api_key=""),
        flows=store,
        schedules=ScheduleStore(tmp_path / "sched.sqlite"),
    )
    assert store.all_flows() == []  # demo flows must never pollute real FlowStore
    state = backend.state_dict()
    assert len(state["flows"]) == 3  # display-only sample flows shown when DB is empty
    assert all("trace" not in f for f in state["flows"])
    assert state["flows"][0]["ax_target_count"] >= 1
    assert "imit8_guide" in state["mcp_tools"]

    updated = backend.update_settings(
        {"mode": "guide", "cursor_speed": "slow", "overlay_theme": "neon"}
    )
    assert updated["mode"] == "guide"
    assert updated["cursor_speed"] == "slow"
    assert updated["overlay_theme"] == "neon"

    snap = backend.handle_annotate({"kind": "inline", "text": "Look here [POINT:120,240:Mask]"})
    assert snap["pointer"]["visible"] is True
    assert snap["pointer"]["label"] == "Mask"

    steered = backend.handle_steer("use dark theme instead")
    assert any(e["kind"] == "steer" for e in steered["events"])


def test_replay_recovery_preserves_executed_prefix_in_saved_trace(tmp_path):
    class FailingKeyComputer(FakeComputer):
        def key(self, keys):
            if keys == "broken_key":
                raise RuntimeError("key failed")
            super().key(keys)

    comp = FailingKeyComputer()
    client = ScriptedClient(
        [
            _tool_call("key", {"keys": "enter"}),
            _tool_call("done", {"success": True, "summary": "recovered"}),
        ]
    )
    store = FlowStore(tmp_path / "flows.sqlite")
    flow = store.record_run(
        "prep and submit",
        status="success",
        steps=2,
        duration=1.0,
        trace=[
            {"name": "click", "arguments": {"x": 10, "y": 20}},
            {"name": "key", "arguments": {"keys": "broken_key"}},
        ],
    )
    agent = Agent(
        config=Config(api_key="k", verify_done=False),
        computer=comp,
        client=client,
        store=store,
    )
    res = agent.replay(flow, self_heal=True)
    assert res.status == "success"
    saved = store.find("prep and submit")
    assert saved is not None
    assert [a["name"] for a in saved.trace] == ["click", "key"]
    assert saved.trace[0]["arguments"] == {"x": 10, "y": 20}
    assert saved.trace[1]["arguments"] == {"keys": "enter"}


def test_semantic_click_picks_nearest_duplicate_control(tmp_path):
    comp = FakeComputer()
    store = FlowStore(tmp_path / "flows.sqlite")
    flow = store.record_run(
        "delete second row",
        status="success",
        steps=1,
        duration=0.5,
        trace=[
            {
                "name": "click_at",
                "arguments": {"x": 100, "y": 400, "role": "AXButton", "label": "Delete"},
            }
        ],
    )
    pressed: list[tuple[int, int]] = []

    class FakeEl(Element):
        def press(self) -> bool:
            pressed.append((self.x, self.y))
            return True

    live = [
        FakeEl(index=0, role="AXButton", label="Delete", x=100, y=100),
        FakeEl(index=1, role="AXButton", label="Delete", x=102, y=405),
    ]
    agent = Agent(
        config=Config(api_key="k"),
        computer=comp,
        client=ScriptedClient([]),
        store=store,
    )
    res = agent.replay(flow, elements_fn=lambda: ("App", live))
    assert res.status == "success"
    assert pressed == [(102, 405)]


def test_live_steer_during_model_call_discards_stale_done_and_actions(tmp_path):
    comp = FakeComputer()
    agent_holder: list[Agent] = []

    class SteerMidFlightClient(ScriptedClient):
        def complete(self, messages, tools=None, timeout=120.0):
            resp = super().complete(messages, tools=tools, timeout=timeout)
            if len(self.calls) == 1:
                # User redirects while first model request was in flight
                agent_holder[0].steer("press escape instead")
            return resp

    client = SteerMidFlightClient(
        [
            _tool_call("done", {"success": True, "summary": "stale done"}),
            _tool_call("key", {"keys": "escape"}),
            _tool_call("done", {"success": True, "summary": "followed steer"}),
        ]
    )
    agent = Agent(
        config=Config(api_key="k", verify_done=False),
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "flows.sqlite"),
    )
    agent_holder.append(agent)
    res = agent.run("original task")
    assert res.status == "success"
    assert res.summary == "followed steer"
    assert comp.actions == [("key", "escape")]
    saved = agent.store.find("original task")
    assert saved is not None and not saved.replayable


def test_steered_run_does_not_overwrite_existing_flow_trace(tmp_path):
    comp = FakeComputer()
    store = FlowStore(tmp_path / "flows.sqlite")
    orig_trace = [{"name": "key", "arguments": {"keys": "enter"}}]
    store.record_run("export png", status="success", steps=1, duration=0.5, trace=orig_trace)
    client = ScriptedClient(
        [
            _tool_call("key", {"keys": "escape"}),
            _tool_call("done", {"success": True, "summary": "exported webp"}),
        ]
    )
    agent = Agent(
        config=Config(api_key="k", verify_done=False),
        computer=comp,
        client=client,
        store=store,
    )
    # Queue steering after run starts by steering inside screenshot
    steered_once = False
    orig_shot = comp.screenshot

    def shot_and_steer():
        nonlocal steered_once
        if not steered_once:
            steered_once = True
            agent.steer("export webp instead")
        return orig_shot()

    comp.screenshot = shot_and_steer
    res = agent.run("export png")
    assert res.status == "success"
    saved = store.find("export png")
    assert saved is not None and saved.trace == orig_trace


def test_scoped_replay_recovery_keeps_scope_active_and_deduplicates_scope_entry(tmp_path):
    scopes_seen: list[object] = []

    class ScopedFailingComputer(FakeComputer):
        def screenshot(self) -> Screenshot:
            scopes_seen.append(self.scope)
            return super().screenshot()

        def key(self, keys):
            if keys == "broken_key":
                raise RuntimeError("drift")
            super().key(keys)

    comp = ScopedFailingComputer()
    store = FlowStore(tmp_path / "flows.sqlite")
    flow = store.record_run(
        "scoped task",
        status="success",
        steps=2,
        duration=1.0,
        trace=[
            {"name": "_scope", "arguments": {"region": [10, 20, 300, 200], "app": "Figma"}},
            {"name": "click", "arguments": {"x": 50, "y": 60}},
            {"name": "key", "arguments": {"keys": "broken_key"}},
        ],
    )
    client = ScriptedClient(
        [
            _tool_call("click", {"x": 80, "y": 90}),
            _tool_call("done", {"success": True, "summary": "recovered in scope"}),
        ]
    )
    agent = Agent(
        config=Config(api_key="k", verify_done=False),
        computer=comp,
        client=client,
        store=store,
    )
    res = agent.replay(flow, self_heal=True)
    assert res.status == "success"
    assert scopes_seen and scopes_seen[0] is not None
    assert scopes_seen[0].bounds() == (10, 20, 300, 200)
    assert comp.scope is None  # restored in finally
    saved = store.find("scoped task")
    assert saved is not None
    assert [a["name"] for a in saved.trace] == ["_scope", "click", "click"]
