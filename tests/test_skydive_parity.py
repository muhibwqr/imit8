"""Tests for full Skydive-parity features: Turbo speed, Memory, TakeoverGuard, Drawing, CLI."""

from __future__ import annotations

import json

from imit8.agent import Agent, Event, TakeoverGuard
from imit8.cli import build_parser
from imit8.computer import CURSOR_SPEEDS, Screenshot
from imit8.config import Config
from imit8.flows import FlowStore
from imit8.memory import MemoryStore
from imit8.overlay import Annotation


class FakeComputer:
    def __init__(self) -> None:
        self.scope = None
        self.actions: list[tuple] = []
        self._pos = (100, 100)

    def screenshot(self) -> Screenshot:
        return Screenshot(image=b"fake-jpg", width=1000, height=600)

    def cursor_position(self) -> tuple[int, int]:
        return self._pos

    def to_logical(self, x: float, y: float) -> tuple[int, int]:
        return int(x * 2), int(y * 2)

    def click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
        self.actions.append(("click", x, y))
        self._pos = (x, y)

    def type_text(self, text: str) -> None:
        self.actions.append(("type_text", text))

    def key(self, keys: str) -> None:
        self.actions.append(("key", keys))


class FakeClient:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.seen_messages: list[list[dict]] = []

    def complete(self, messages, timeout=120.0, tools=None):
        self.seen_messages.append(list(messages))
        return self.responses.pop(0)


def test_turbo_model_speed_and_action_speeds():
    cfg = Config(model_speed="default", screenshot_width=1280, jpeg_quality=80)
    assert cfg.effective_model == "openai/gpt-6.3-astra"
    assert cfg.effective_screenshot_width == 1280
    assert cfg.effective_jpeg_quality == 80

    fast = Config(model_speed="fastest", screenshot_width=1280, jpeg_quality=80)
    assert fast.effective_model == "google/gemini-3.8-flash"
    assert fast.effective_screenshot_width == 1024
    assert fast.effective_jpeg_quality == 65

    assert set(["deliberate", "balanced", "fast", "instant"]).issubset(CURSOR_SPEEDS)


def test_memory_store_crud_and_prompt_injection(tmp_path):
    mem = MemoryStore(tmp_path / "memory.json")
    e1 = mem.add("Use Apple Mail for email")
    e1_dup = mem.add("use apple mail for email")
    assert e1.id == e1_dup.id
    e2 = mem.add("Prefer dark mode in all apps")
    assert len(mem.list()) == 2
    block = mem.format_for_prompt()
    assert "Use Apple Mail for email" in block
    assert mem.delete(e2.id) is True
    assert len(mem.list()) == 1
    assert mem.reset() == 1
    assert mem.list() == []


def test_takeover_guard_pauses_and_resumes():
    guard = TakeoverGuard(threshold_px=35.0, idle_resume_seconds=0.5, poll_interval=0.1)
    guard.record_agent_pos((100, 100))
    assert not guard.user_took_over((110, 110))
    assert guard.user_took_over((300, 300))

    # Simulate user moving mouse then holding still until idle_resume_seconds elapses
    positions = iter([(300, 300), (350, 310), (350, 310), (350, 310), (350, 310), (350, 310)])
    now = [0.0]
    events: list[Event] = []

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    paused = guard.wait_if_taken_over(
        lambda: next(positions, (350, 310)),
        lambda: False,
        on_event=events.append,
        sleep_fn=fake_sleep,
        clock=lambda: now[0],
    )
    assert paused is True
    assert any("took over" in e.text for e in events)
    assert any("resuming" in e.text for e in events)
    assert guard.expected_pos == (350, 310)


def test_parallel_multi_action_execution_and_custom_instructions(tmp_path):
    comp = FakeComputer()
    mem = MemoryStore(tmp_path / "mem.json")
    mem.add("Always use Vim keybindings")
    cfg = Config(
        api_key="sk-test",
        verify_done=False,
        custom_instructions="Use Apple Mail for email",
        takeover_pause=False,
    )
    client = FakeClient(
        [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {"name": "click", "arguments": json.dumps({"x": 50, "y": 60})},
                    },
                    {
                        "id": "c2",
                        "function": {
                            "name": "type_text",
                            "arguments": json.dumps({"text": "hello"}),
                        },
                    },
                    {
                        "id": "c3",
                        "function": {
                            "name": "key",
                            "arguments": json.dumps({"keys": "enter"}),
                        },
                    },
                ],
            },
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "c4",
                        "function": {
                            "name": "done",
                            "arguments": json.dumps({"success": True, "summary": "sent"}),
                        },
                    }
                ],
            },
        ]
    )
    agent = Agent(
        config=cfg,
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "flows.db"),
        memory=mem,
    )
    res = agent.run("say hello")
    assert res.status == "success"
    assert comp.actions == [("click", 50, 60), ("type_text", "hello"), ("key", "enter")]
    sys_msg = client.seen_messages[0][0]["content"]
    assert "Use Apple Mail for email" in sys_msg
    assert "Always use Vim keybindings" in sys_msg


def test_freehand_path_and_sticky_note_annotations(tmp_path):
    comp = FakeComputer()
    agent = Agent(
        config=Config(api_key="sk-test"),
        computer=comp,
        store=FlowStore(tmp_path / "flows.db"),
        memory=MemoryStore(tmp_path / "mem.json"),
    )
    seen: list[Event] = []
    payload = agent._emit_annotation(
        {"kind": "path", "points": [[10, 20], [30, 40], [50, 60]], "label": "sketch"},
        seen.append,
    )
    assert payload is not None
    assert payload["points"] == [[20.0, 40.0], [60.0, 80.0], [100.0, 120.0]]
    note = Annotation(kind="note", x=100, y=100, label="Check PR #42")
    assert note.to_dict()["kind"] == "note"


def test_parallel_done_verify_flushes_remaining_tool_calls(tmp_path):
    comp = FakeComputer()
    client = FakeClient(
        [
            {
                "tool_calls": [
                    {
                        "id": "d1",
                        "function": {
                            "name": "done",
                            "arguments": json.dumps({"success": True, "summary": "all set"}),
                        },
                    },
                    {
                        "id": "k2",
                        "function": {"name": "key", "arguments": json.dumps({"keys": "enter"})},
                    },
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "d2",
                        "function": {
                            "name": "done",
                            "arguments": json.dumps({"success": True, "summary": "verified"}),
                        },
                    }
                ]
            },
        ]
    )
    agent = Agent(
        config=Config(api_key="sk-test", verify_done=True),
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "flows.db"),
        memory=MemoryStore(tmp_path / "mem.json"),
    )
    res = agent.run("verify parallel done")
    assert res.status == "success"
    second_call_msgs = client.seen_messages[1]
    tool_ids = [m["tool_call_id"] for m in second_call_msgs if m.get("role") == "tool"]
    assert tool_ids == ["d1", "k2"]
    assert comp.actions == []


def test_takeover_guard_checks_click_element_and_batch_on_fresh_run(tmp_path):
    class CursorComputer(FakeComputer):
        def __init__(self) -> None:
            super().__init__()
            self.pos = (100, 100)

        def cursor_position(self) -> tuple[int, int]:
            return self.pos

    comp = CursorComputer()
    # User moves mouse >35px away while first model request is in flight
    class MoveMouseClient(FakeClient):
        def complete(self, messages, tools=None, timeout=120.0):
            if len(self.seen_messages) == 0:
                comp.pos = (400, 400)
            return super().complete(messages, tools=tools, timeout=timeout)

    client = MoveMouseClient(
        [
            {
                "tool_calls": [
                    {
                        "id": "b1",
                        "function": {
                            "name": "batch",
                            "arguments": json.dumps(
                                {"actions": [{"name": "key", "keys": "enter"}]}
                            ),
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "d1",
                        "function": {
                            "name": "done",
                            "arguments": json.dumps({"success": True, "summary": "done"}),
                        },
                    }
                ]
            },
        ]
    )
    agent = Agent(
        config=Config(api_key="sk-test", verify_done=False, takeover_pause=True),
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "flows.db"),
        memory=MemoryStore(tmp_path / "mem.json"),
    )
    agent.takeover = TakeoverGuard(threshold_px=35.0, idle_resume_seconds=0.01, poll_interval=0.005)
    events: list[Event] = []
    res = agent.run("batch with takeover", on_event=events.append)
    assert res.status == "success"
    assert any(e.kind == "info" and "paused" in e.text for e in events)
    assert any(e.kind == "info" and "resuming" in e.text for e in events)


def test_batch_trailing_key_does_not_mask_user_mouse_movement(tmp_path):
    class MovingCursorComputer(FakeComputer):
        def __init__(self) -> None:
            super().__init__()
            self.pos = (100, 100)

        def cursor_position(self) -> tuple[int, int]:
            return self.pos

        def key(self, keys: str) -> None:
            super().key(keys)
            # Simulate user moving the mouse during a non-pointer batch sub-action
            self.pos = (500, 500)

    comp = MovingCursorComputer()
    client = FakeClient(
        [
            {
                "tool_calls": [
                    {
                        "id": "b1",
                        "function": {
                            "name": "batch",
                            "arguments": json.dumps(
                                {"actions": [{"name": "key", "keys": "enter"}]}
                            ),
                        },
                    },
                    {
                        "id": "c2",
                        "function": {
                            "name": "click",
                            "arguments": json.dumps({"x": 10, "y": 10}),
                        },
                    },
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "d1",
                        "function": {
                            "name": "done",
                            "arguments": json.dumps({"success": True, "summary": "done"}),
                        },
                    }
                ]
            },
        ]
    )
    agent = Agent(
        config=Config(api_key="sk-test", verify_done=False, takeover_pause=True),
        computer=comp,
        client=client,
        store=FlowStore(tmp_path / "flows.db"),
        memory=MemoryStore(tmp_path / "mem.json"),
    )
    agent.takeover = TakeoverGuard(threshold_px=35.0, idle_resume_seconds=0.01, poll_interval=0.005)
    events: list[Event] = []
    res = agent.run("batch then click", on_event=events.append)
    assert res.status == "success"
    assert any(e.kind == "info" and "paused" in e.text for e in events)


def test_cli_parses_memory_doctor_and_model_speed():
    parser = build_parser()
    assert parser.parse_args(["doctor"]).command == "doctor"
    assert parser.parse_args(["memory", "reset"]).memory_action == "reset"
    cfg_args = parser.parse_args(
        ["config", "--model-speed", "fastest", "--instructions", "Use Apple Mail"]
    )
    assert cfg_args.model_speed == "fastest"
    assert cfg_args.instructions == "Use Apple Mail"
