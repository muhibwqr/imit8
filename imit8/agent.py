"""The agent loop: screenshot -> model -> action, plus model-free replay.

There is also a fast path (`run_fast`): instead of shipping a screenshot to a
vision model every step, it dumps the frontmost app's UI elements locally
(accessibility API, ~20ms) and asks a decisions model which one to act on —
text only, ~100-300ms per step. A vision check still confirms the end state.
"""

from __future__ import annotations

import json
import os
import platform
import queue
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .computer import Computer, ScopeRegion
from .config import Config
from .elements import TYPEABLE
from .flows import Flow, FlowStore
from .llm import GUIDE_TOOLS, TOOLS, LLMError, OpenRouterClient
from .memory import MemoryStore
from .overlay import Annotation, parse_inline_tags

SYSTEM_PROMPT = """You are imit8, a hyper-efficient computer-use agent driving a real
desktop. You operate like an elite human at the keyboard: read the screen once,
decide instantly, act decisively. Hesitation and redundant checking are failure.

You get a screenshot before every decision. Call exactly one tool per turn, using
coordinates in the screenshot's pixel space (top-left is 0,0).

Rules:
- Act now. If the screen already shows what you need, don't wait, and don't
  re-check an action that obviously worked.
- To open or focus an app, call `launch` — never Spotlight, Launchpad or the Dock.
  For anything else, prefer keyboard shortcuts over hunting for tiny UI targets.
- When an 'Interactive elements' list follows a screenshot, press elements with
  `click_element` instead of aiming `click` at pixels — it never misses.
- On fast-moving screens (games, animations, live UIs) one action per turn is too
  slow — plan ahead and fire a whole sequence with `batch`, including `wait`
  sub-actions to control rhythm.
- After an action that changes the screen, look again before assuming it worked.
- Never guess at credentials, never accept destructive prompts you were not asked
  to accept (deleting files, sending money, sending messages to strangers).
- Call `annotate` (point, circle, arrow, callout) when helpful to show the user
  what you are targeting or explain a choice on screen.
- If the user sends a `[LIVE USER STEERING]` message mid-run, immediately adapt
  your plan to follow their new direction without starting over.
- Call `done` as soon as the task is achieved, with a one-line summary of what
  you see on screen that proves it. Call `done` with success=false if you are
  stuck or the task would require something you are not allowed to do.
"""

GUIDE_SYSTEM_PROMPT = """You are imit8 in Guide mode — a live, screen-aware AI buddy
like Clicky and OpenAI Skydive's teaching overlay. You can SEE the user's screen
and DRAW visual annotations over it (pointer, circles, boxes, arrows, text callouts),
but you NEVER hijack or click their mouse.

Rules:
- Be concise, direct, and actionable — 1 to 3 short sentences.
- Whenever you refer to a button, menu, or UI element on screen, point at or
  circle it using `annotate` (or inline `[POINT:x,y:label]` / `[CIRCLE:x,y,r:label]`
  tags in `answer`), using coordinates in the screenshot's pixel space.
- If the user asks to change overlay text or background color, pass `theme`,
  `text_color`, or `bg_color` in `answer` / `annotate`.
- Always finish with the `answer` tool.
"""

VERIFY_PROMPT = (
    "Before 'done' is accepted: this is a fresh screenshot taken right now. Does it "
    "actually show the task finished? If it does, call done(success=true) again and "
    "quote the on-screen evidence in the summary. If it does not — the window closed, "
    "the page never loaded, nothing changed — keep working with another action, or call "
    "done(success=false)."
)

MAX_IMAGES = 3

_TAKEOVER_CHECK_ACTIONS = {
    "click",
    "click_at",
    "click_element",
    "double_click",
    "right_click",
    "move",
    "drag",
    "scroll",
    "type_text",
    "key",
    "press_key",
    "hotkey",
    "batch",
}
_TAKEOVER_CURSOR_ACTIONS = {
    "click",
    "click_at",
    "click_element",
    "double_click",
    "right_click",
    "move",
    "drag",
    "scroll",
    "batch",
}


@dataclass
class Event:
    kind: str  # step | action | done | error | info
    text: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Result:
    status: str  # success | failed | error | stopped
    summary: str
    steps: int
    duration: float
    trace: list[dict[str, Any]]
    mode: str = "agent"


EventSink = Callable[[Event], None]


def _noop(_: Event) -> None:
    return None


class TakeoverGuard:
    """Skydive-style user takeover detection: pause when user moves mouse, resume when idle."""

    def __init__(
        self,
        threshold_px: float = 35.0,
        idle_resume_seconds: float = 1.2,
        poll_interval: float = 0.15,
    ) -> None:
        self.threshold_px = threshold_px
        self.idle_resume_seconds = idle_resume_seconds
        self.poll_interval = poll_interval
        self.expected_pos: tuple[int, int] | None = None

    def record_agent_pos(self, pos: tuple[int, int] | None) -> None:
        if pos is not None:
            self.expected_pos = (int(pos[0]), int(pos[1]))

    def user_took_over(self, current_pos: tuple[int, int] | None) -> bool:
        if self.expected_pos is None or current_pos is None:
            return False
        dx = current_pos[0] - self.expected_pos[0]
        dy = current_pos[1] - self.expected_pos[1]
        return (dx * dx + dy * dy) ** 0.5 > self.threshold_px

    def wait_if_taken_over(
        self,
        get_pos: Callable[[], tuple[int, int] | None],
        is_stopped: Callable[[], bool],
        on_event: EventSink = _noop,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> bool:
        """Pause while the user is actively moving the mouse. Returns True if paused."""
        pos = get_pos()
        if not self.user_took_over(pos):
            return False
        on_event(Event("info", "paused — you took over (stop moving to resume)"))
        last_pos = pos
        still_since = clock()
        while not is_stopped():
            sleep_fn(self.poll_interval)
            now_pos = get_pos()
            if now_pos is None:
                break
            if last_pos is not None and (
                abs(now_pos[0] - last_pos[0]) > 4 or abs(now_pos[1] - last_pos[1]) > 4
            ):
                last_pos = now_pos
                still_since = clock()
                continue
            if clock() - still_since >= self.idle_resume_seconds:
                self.record_agent_pos(now_pos)
                on_event(Event("info", "resuming"))
                return True
        return True


class Agent:
    def __init__(
        self,
        config: Config | None = None,
        computer: Computer | None = None,
        client: OpenRouterClient | None = None,
        store: FlowStore | None = None,
        memory: MemoryStore | None = None,
    ) -> None:
        self.config = config or Config.load()
        self.computer = computer or Computer(
            target_width=self.config.effective_screenshot_width,
            action_delay=self.config.action_delay,
            cursor_speed=self.config.cursor_speed,
            jpeg_quality=self.config.effective_jpeg_quality,
        )
        self.client = client or OpenRouterClient(self.config)
        self.store = store or FlowStore()
        self.memory = memory or MemoryStore()
        self.takeover = TakeoverGuard()
        self._stop = False
        self._replaying = False  # batches replay fully — no abort-on-change
        self._step_elements: list = []  # the AX dump that came with the latest screenshot
        self._steering: queue.Queue[str] = queue.Queue()
        self._active_sink: EventSink = _noop

    def _build_system_prompt(self, base: str) -> str:
        parts = [base.rstrip()]
        if self.config.custom_instructions.strip():
            parts.append(f"User custom instructions:\n{self.config.custom_instructions.strip()}")
        mem_block = self.memory.format_for_prompt()
        if mem_block:
            parts.append(mem_block)
        return "\n\n".join(parts)

    def stop(self) -> None:
        self._stop = True

    def steer(self, instruction: str) -> None:
        """Inject a live mid-flight redirect into the currently running agent loop."""
        text = instruction.strip()
        if text:
            self._steering.put(text)

    def _clear_steering(self) -> None:
        while not self._steering.empty():
            try:
                self._steering.get_nowait()
            except queue.Empty:
                break

    def _pop_steering(self) -> list[str]:
        items: list[str] = []
        while not self._steering.empty():
            try:
                items.append(self._steering.get_nowait())
            except queue.Empty:
                break
        return items

    # --- public API --------------------------------------------------------
    def run(
        self,
        task: str,
        on_event: EventSink = _noop,
        context: str = "",
        *,
        trace_prefix: list[dict[str, Any]] | None = None,
    ) -> Result:
        """Run a task with the model in the loop, then record it as a flow."""
        self._stop = False
        self._was_steered = False
        self._clear_steering()
        self._active_sink = on_event
        started = time.time()
        try:
            pre = list(trace_prefix) if trace_prefix else self._pre_actions(task, on_event)
            result = self._agent_loop(task, on_event, context)
            if trace_prefix and any(a.get("name") == "_scope" for a in trace_prefix):
                result.trace = [a for a in result.trace if a.get("name") != "_scope"]
            result.trace = pre + result.trace
            result.duration = time.time() - started
            flow = self.store.record_run(
                task,
                status=result.status,
                steps=result.steps,
                duration=result.duration,
                mode=result.mode,
                summary=result.summary,
                trace=None if self._was_steered else result.trace,
            )
            self._emit_flow_badge(flow, on_event)
            return result
        finally:
            self._active_sink = _noop

    def guide(
        self,
        question: str,
        on_event: EventSink = _noop,
        history: list[dict[str, Any]] | None = None,
        max_turns: int = 4,
    ) -> Result:
        """Guide (Clicky + Skydive teacher) mode: see screen, annotate, answer — never click."""
        self._stop = False
        self._active_sink = on_event
        started = time.time()
        sys_prompt = self._build_system_prompt(GUIDE_SYSTEM_PROMPT)
        messages: list[dict[str, Any]] = (
            history
            if history is not None
            else [{"role": "system", "content": sys_prompt}]
        )
        if not messages or messages[0].get("role") != "system":
            messages.insert(0, {"role": "system", "content": sys_prompt})
        self._append_screenshot(messages, f"User asks: {question}")
        _prune_images(messages, keep=2)

        annotations_trace: list[dict[str, Any]] = []
        steps = 0
        try:
            while steps < max_turns:
                if self._stop:
                    return Result(
                        "stopped", "Stopped by user", steps, time.time() - started,
                        annotations_trace, mode="guide",
                    )
                steps += 1
                on_event(Event("step", f"Guide step {steps}", {"step": steps}))
                try:
                    message = self.client.complete(messages, tools=GUIDE_TOOLS)
                except LLMError as exc:
                    on_event(Event("error", str(exc)))
                    return Result(
                        "error", str(exc), steps, time.time() - started,
                        annotations_trace, mode="guide",
                    )
                calls = message.get("tool_calls") or []
                if not calls:
                    raw_text = (message.get("content") or "").strip()
                    clean, inline = parse_inline_tags(raw_text)
                    for ann in inline:
                        mapped = self._map_annotation(ann)
                        payload = mapped.to_dict()
                        annotations_trace.append(payload)
                        on_event(Event("annotate", f"{mapped.kind} {mapped.label}", payload))
                    if clean:
                        callout = Annotation(kind="callout", x=0, y=0, label=clean, ttl=9.0)
                        annotations_trace.append(callout.to_dict())
                        on_event(Event("annotate", clean, callout.to_dict()))
                    messages.append({"role": "assistant", "content": clean or raw_text})
                    on_event(Event("done", clean or "done", {"status": "success", "speak": True}))
                    return Result(
                        "success", clean, steps, time.time() - started,
                        annotations_trace, mode="guide",
                    )

                call = calls[0]
                name = call["function"]["name"]
                args = _parse_args(call["function"].get("arguments"))
                messages.append({"role": "assistant", "tool_calls": [call], "content": None})

                if name == "annotate":
                    ann_dict = self._emit_annotation(args, on_event)
                    if ann_dict is not None:
                        annotations_trace.append(ann_dict)
                    messages.append(
                        {"role": "tool", "tool_call_id": call.get("id", ""), "content": "ok"}
                    )
                    continue

                if name == "answer":
                    raw_text = str(args.get("text", "")).strip()
                    clean, inline = parse_inline_tags(raw_text)
                    for ann in inline:
                        mapped = self._map_annotation(ann)
                        payload = mapped.to_dict()
                        annotations_trace.append(payload)
                        on_event(Event("annotate", f"{mapped.kind} {mapped.label}", payload))
                    callout_args = {
                        "kind": "callout",
                        "label": clean,
                        "ttl": 9.0,
                        "text_color": args.get("text_color", ""),
                        "bg_color": args.get("bg_color", ""),
                    }
                    if args.get("theme"):
                        on_event(Event("theme", args["theme"], {"theme": args["theme"]}))
                    if clean:
                        ann_dict = self._emit_annotation(callout_args, on_event)
                        if ann_dict is not None:
                            annotations_trace.append(ann_dict)
                    messages.append(
                        {"role": "tool", "tool_call_id": call.get("id", ""), "content": "shown"}
                    )
                    speak = bool(args.get("speak", True))
                    on_event(
                        Event(
                            "done",
                            clean,
                            {"status": "success", "speak": speak, "mode": "guide"},
                        )
                    )
                    return Result(
                        "success", clean, steps, time.time() - started,
                        annotations_trace, mode="guide",
                    )

                messages.append(
                    {"role": "tool", "tool_call_id": call.get("id", ""), "content": "ignored"}
                )
            return Result(
                "success", "Annotations placed on screen", steps, time.time() - started,
                annotations_trace, mode="guide",
            )
        finally:
            self._active_sink = _noop

    def _to_logical(self, x: float, y: float) -> tuple[int, int]:
        fn = getattr(self.computer, "to_logical", None)
        if callable(fn):
            return fn(x, y)
        return int(x), int(y)

    def _map_annotation(self, ann: Annotation) -> Annotation:
        """Convert screenshot-space coordinates on an Annotation to logical screen space."""
        if ann.kind in {"callout", "clear"} and ann.x == 0 and ann.y == 0:
            return ann
        lx, ly = self._to_logical(ann.x, ann.y)
        lx2, ly2 = (
            self._to_logical(ann.x2, ann.y2)
            if ann.kind in {"arrow", "box"}
            else (0, 0)
        )
        mapped_pts = [self._to_logical(px, py) for px, py in ann.points] if ann.points else []
        return Annotation(
            kind=ann.kind,
            x=lx,
            y=ly,
            x2=lx2,
            y2=ly2,
            radius=ann.radius,
            points=[(float(px), float(py)) for px, py in mapped_pts],
            label=ann.label,
            color=ann.color,
            bg_color=ann.bg_color,
            text_color=ann.text_color,
            ttl=ann.ttl,
        )

    def _emit_annotation(
        self, args: dict[str, Any], on_event: EventSink
    ) -> dict[str, Any] | None:
        kind = str(args.get("kind", "point"))
        if kind == "clear":
            on_event(Event("annotate", "clear", {"kind": "clear"}))
            return {"kind": "clear"}
        raw_pts = args.get("points") or []
        pts = [
            (float(p[0]), float(p[1]))
            for p in raw_pts
            if isinstance(p, (list, tuple)) and len(p) >= 2
        ]
        ann = Annotation(
            kind=kind,
            x=float(args.get("x", 0)),
            y=float(args.get("y", 0)),
            x2=float(args.get("x2", 0)),
            y2=float(args.get("y2", 0)),
            radius=float(args.get("radius", 28.0)),
            points=pts,
            label=str(args.get("label", "")),
            color=str(args.get("color", "")),
            bg_color=str(args.get("bg_color", "")),
            text_color=str(args.get("text_color", "")),
            ttl=float(args.get("ttl", 6.0)),
        )
        mapped = self._map_annotation(ann)
        payload = mapped.to_dict()
        on_event(Event("annotate", f"{mapped.kind} {mapped.label}".strip(), payload))
        return payload

    def replay(
        self,
        flow: Flow,
        on_event: EventSink = _noop,
        *,
        self_heal: bool | None = None,
        elements_fn: Callable[[], tuple[str, list]] | None = None,
    ) -> Result:
        """Re-run a flow's recorded actions without calling the model.

        Semantic self-healing: if a recorded `click_at` carries AX `(role, label)`,
        resolve it against the live accessibility tree first so moved or resized
        windows still hit the right button. If a step fails and `self_heal` is
        enabled, seamlessly hand off to the vision loop to finish and update the flow.
        """
        self._stop = False
        self._active_sink = on_event
        if not flow.replayable:
            raise ValueError(f"Flow {flow.id!r} has no recorded trace to replay")
        heal = self.config.self_heal_replay if self_heal is None else self_heal
        started = time.time()
        steps = 0
        healed_hits = 0
        executed: list[dict[str, Any]] = []
        previous_scope = self.computer.scope
        self._replaying = True
        try:
            for action in flow.trace or []:
                if self._stop:
                    break
                name, args = action["name"], action.get("arguments", {})
                if name in {"done", "annotate"}:
                    continue
                if name == "_scope":
                    self._apply(name, args)
                    executed.append(action)
                    continue
                on_event(Event("action", _describe(name, args), {"name": name, "arguments": args}))
                try:
                    if name == "click_at" and (args.get("label") or args.get("role")):
                        if self._semantic_click(args, elements_fn, on_event):
                            healed_hits += 1
                            executed.append(action)
                            steps += 1
                            continue
                    self._apply(name, args)
                except Exception as exc:  # noqa: BLE001 - self-heal fallback
                    if heal and not self._stop:
                        on_event(Event("info", f"replay drifted ({exc}) — self-healing with agent"))
                        self._replaying = False
                        return self.run(
                            flow.task,
                            on_event,
                            context=(
                                f"Replay of flow #{flow.id} failed at step {steps + 1} "
                                f"({name}: {exc}). Finish the task from the current screen."
                            ),
                            trace_prefix=executed,
                        )
                    raise
                executed.append(action)
                steps += 1
        finally:
            self._replaying = False
            self.computer.scope = previous_scope
            self._active_sink = _noop
        status = "stopped" if self._stop else "success"
        duration = time.time() - started
        heal_note = f" ({healed_hits} semantic)" if healed_hits else ""
        summary = f"Replayed {steps} recorded steps{heal_note}"
        updated = self.store.record_run(
            flow.task,
            status=status,
            steps=steps,
            duration=duration,
            mode="replay",
            summary=summary,
            trace=flow.trace,
        )
        on_event(Event("done", summary, {"status": status}))
        self._emit_flow_badge(updated, on_event)
        return Result(status, summary, steps, duration, flow.trace or [], mode="replay")

    def _semantic_click(
        self,
        args: dict[str, Any],
        elements_fn: Callable[[], tuple[str, list]] | None,
        on_event: EventSink,
    ) -> bool:
        """Resolve a recorded `(role, label)` against live AX elements before falling back."""
        if elements_fn is None:
            if platform.system() != "Darwin":
                return False
            from .elements import frontmost_elements  # noqa: PLC0415

            elements_fn = frontmost_elements
        try:
            _app, live = elements_fn()
        except Exception:  # noqa: BLE001
            return False
        want_label = (args.get("label") or "").strip().lower()
        want_role = (args.get("role") or "").strip()
        candidates = [
            el
            for el in live
            if want_label
            and el.label.strip().lower() == want_label
            and (not want_role or el.role == want_role)
        ]
        if not candidates:
            return False
        rx, ry = args.get("x"), args.get("y")
        if rx is not None and ry is not None:
            match = min(
                candidates,
                key=lambda el: (el.x - float(rx)) ** 2 + (el.y - float(ry)) ** 2,
            )
        else:
            match = candidates[0]
        if match.press():
            time.sleep(self.computer.action_delay)
        else:
            self.computer.click_at(match.x, match.y)
        on_event(Event("ripple", f"click ({match.x}, {match.y})", {"x": match.x, "y": match.y}))
        if (match.x, match.y) != (args.get("x"), args.get("y")):
            on_event(
                Event(
                    "info",
                    f"self-healed '{match.label}' -> ({match.x},{match.y})",
                )
            )
        return True

    FAST_KEYS = [
        "enter", "tab", "shift+tab", "escape", "space",
        "up", "down", "left", "right",
        "cmd+l", "cmd+t", "cmd+r", "cmd+a", "cmd+v", "page down",
    ]

    def run_fast(
        self,
        task: str,
        on_event: EventSink = _noop,
        elements_fn: Callable[[], tuple[str, list]] | None = None,
        decisions=None,
    ) -> Result:
        """Fast loop: local element dump + typed decisions, no images per step.

        Enumerating the frontmost app's UI elements costs ~20ms and one
        decisions call ~100-300ms — an order of magnitude under a vision
        round-trip. jev only sees labels, so a vision model still confirms
        the end state when verify_done is on, and if the fast loop stalls we
        escalate to the full vision loop rather than give up.
        """
        from .decisions import DecisionsClient, DecisionsError  # noqa: PLC0415
        from .elements import frontmost_elements  # noqa: PLC0415

        self._stop = False
        started = time.time()
        decisions = decisions or DecisionsClient(self.config)
        elements_fn = elements_fn or frontmost_elements
        trace: list[dict[str, Any]] = self._pre_actions(task, on_event)
        history: list[str] = []  # jev sees no screen — recent actions are its only feedback
        steps = misses = 0
        while steps < self.config.max_steps and misses < 6:
            if self._stop:
                duration = time.time() - started
                return Result("stopped", "Stopped by user", steps, duration, trace, mode="fast")
            steers = self._pop_steering()
            if steers:
                joined = " | ".join(steers)
                on_event(Event("steer", f"steered: {joined}", {"instructions": steers}))
                task = f"{task} (user update: {joined})"
                history.append(f"user steered: {joined}")
            dump_start = time.monotonic()
            app, elements = elements_fn()
            dump_ms = (time.monotonic() - dump_start) * 1000
            questions = self._fast_questions(elements)
            decide_start = time.monotonic()
            try:
                answers = decisions.decide(
                    self._fast_state(task, app, elements, history), questions
                )
            except DecisionsError as exc:
                on_event(Event("error", str(exc)))
                duration = time.time() - started
                return Result("error", str(exc), steps, duration, trace, mode="fast")
            decide_ms = (time.monotonic() - decide_start) * 1000
            steps += 1
            on_event(Event("step", f"Step {steps}", {"step": steps}))
            on_event(
                Event(
                    "perf",
                    f"{decide_ms:.0f}ms",
                    {"step": steps, "dump_ms": dump_ms, "decide_ms": decide_ms},
                )
            )

            if float(answers.get("done", {}).get("noul") or 0) >= 0.7:
                if self.config.verify_done and not self._verify_done(task):
                    misses += 1
                    continue
                duration = time.time() - started
                flow = self.store.record_run(
                    task, status="success", steps=steps, duration=duration,
                    mode="fast", summary="task complete", trace=trace,
                )
                on_event(Event("done", "task complete", {"status": "success"}))
                self._emit_flow_badge(flow, on_event)
                return Result("success", "task complete", steps, duration, trace, mode="fast")

            acted = self._fast_act(answers, elements, task, trace, on_event)
            misses = 0 if acted else misses + 1
            history.append(acted or "nothing useful to do")
            history = history[-10:]

        on_event(Event("info", "fast loop stalled — switching to the vision loop"))
        return self.run(task, on_event)

    def _fast_state(self, task: str, app: str, elements: list, history: list) -> str:
        lines = [f"Task: {task}", f"Frontmost app: {app or 'unknown'}", "UI elements:"]
        lines += [e.line() for e in elements] or ["(none detected)"]
        if history:
            lines += ["Actions already taken:", *history]
        return "\n".join(lines)

    def _fast_questions(self, elements: list) -> dict:
        # score criteria are an array of bare labels; the descriptions live in
        # state, so the labels stay as plain element indices.
        pick_criteria = [str(e.index) for e in elements] + ["none"]
        return {
            "done": {
                "type": "noul",
                "instructions": "Is the task already complete given this UI state?",
                "criteria": {
                    "true": "the goal is visibly achieved",
                    "false": "more actions are needed",
                },
            },
            "pick": {
                "type": "score",
                "instructions": (
                    "Which element index should be clicked to make progress "
                    "(descriptions are in state), or 'none'?"
                ),
                "criteria": pick_criteria,
            },
            "key": {
                "type": "choice",
                "instructions": "If a keystroke would progress more than a click, which?",
                "criteria": {
                    **{k: f"press {k}" for k in self.FAST_KEYS},
                    "none": "no keystroke helps right now",
                },
            },
        }

    def _fast_act(
        self,
        answers: dict,
        elements: list,
        task: str,
        trace: list[dict[str, Any]],
        on_event: EventSink,
    ) -> str | None:
        """Execute jev's pick. Returns a description, or None if nothing fired."""
        probabilities = answers.get("pick", {}).get("probabilities") or {}
        pick = max(probabilities, key=probabilities.get) if probabilities else "none"
        if pick != "none" and pick.isdigit() and int(pick) < len(elements):
            el = elements[int(pick)]
            desc = f"clicked {el.label or el.role} @({el.x},{el.y})"
            on_event(Event("action", desc))
            if el.press():
                time.sleep(self.computer.action_delay)
            else:
                self.computer.click_at(el.x, el.y)
            trace.append(
                {
                    "name": "click_at",
                    "arguments": {"x": el.x, "y": el.y, "role": el.role, "label": el.label},
                }
            )
            quoted = re.search(r'"([^"]+)"|\'([^\']+)\'', task)
            if quoted and el.role in TYPEABLE:
                text = next(g for g in quoted.groups() if g)
                on_event(Event("action", f"type {text!r}"))
                self.computer.type_text(text)
                trace.append({"name": "type_text", "arguments": {"text": text}})
                desc += f" and typed {text!r}"
            return desc
        key = answers.get("key", {}).get("choice", "none")
        if key and key != "none":
            on_event(Event("action", f"key {key}"))
            self.computer.key(key)
            trace.append({"name": "key", "arguments": {"keys": key}})
            return f"pressed {key}"
        return None

    def _verify_done(self, task: str) -> bool:
        """One vision call confirming jev's 'done' against the real screen."""
        shot = self.computer.screenshot()
        try:
            message = self.client.complete(
                [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    f"Task: {task}\nDoes this screenshot show it "
                                    "complete? Answer via done."
                                ),
                            },
                            {"type": "image_url", "image_url": {"url": shot.data_url()}},
                        ],
                    }
                ],
                tools=[t for t in TOOLS if t["function"]["name"] == "done"],
            )
        except LLMError:
            return True  # can't verify — accept jev's call
        for call in message.get("tool_calls") or []:
            if call["function"]["name"] == "done":
                return bool(_parse_args(call["function"].get("arguments")).get("success"))
        return True

    # --- internals ---------------------------------------------------------
    def _emit_flow_badge(self, flow: Flow, on_event: EventSink) -> None:
        on_event(
            Event(
                "flow",
                f"You {flow.badge()} this flow! Run it again?",
                {
                    "flow_id": flow.id,
                    "run_count": flow.run_count,
                    "replayable": flow.replayable,
                    "task": flow.task,
                },
            )
        )

    def _pre_actions(self, task: str, on_event: EventSink) -> list[dict[str, Any]]:
        """Deterministic head start — browser-use's `directly_open_url` trick.

        If the task names an app to open or contains a URL, just open it
        instead of spending a model call telling us to. Failure is silent:
        the model falls back to doing it by hand.
        """
        targets: list[str] = []
        m = re.match(
            r"\s*(?:open|launch|start)\s+(?:the\s+)?(.+?)(?:\s+app)?\s*(?:\.|,| and | then |$)",
            task,
            re.IGNORECASE,
        )
        if m and not re.search(r"https?://|www\.", m.group(1)):
            targets.append(m.group(1))
        url = re.search(r"(?:https?://|www\.)\S+", task)
        if url:
            targets.append(url.group(0).rstrip(".,)"))
        trace: list[dict[str, Any]] = []
        for target in targets:
            try:
                self.computer.launch(target)
            except Exception:
                continue
            on_event(Event("action", f"launch {target}"))
            trace.append({"name": "launch", "arguments": {"name": target}})
        return trace

    def _screen_tag(self):
        """Cheap 'did the context change' probe — frontmost window identity.
        (Geometry is deliberately excluded: a live window drifting by a pixel
        would abort every batch.)"""
        try:
            from .windows import frontmost_window

            w = frontmost_window(exclude_pid=os.getpid())
        except Exception:
            return None
        return None if w is None else (w.app, w.window_id)

    def _dump_elements(self) -> str:
        """The frontmost app's UI elements as text for the vision loop.

        Skipped when scoped (the crop hides global coords) or when AX is
        unavailable. Stored on self so click_element can resolve indices.
        """
        self._step_elements = []
        if self.computer.scope is not None or platform.system() != "Darwin":
            return ""
        try:
            from .elements import frontmost_elements

            _app, elements = frontmost_elements()
        except Exception:
            return ""
        self._step_elements = elements
        return "\n".join(e.line() for e in elements)

    def _agent_loop(self, task: str, on_event: EventSink, context: str = "") -> Result:
        prompt = f"Task: {task}" + (f"\n{context}" if context else "")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._build_system_prompt(SYSTEM_PROMPT)},
            {"role": "user", "content": prompt},
        ]
        trace: list[dict[str, Any]] = []
        if self.computer.scope is not None:
            # Replays of this flow reapply the same region before acting.
            scope = self.computer.scope
            trace.append(
                {
                    "name": "_scope",
                    "arguments": {
                        "region": list(scope.bounds()),
                        "app": getattr(scope, "app", ""),
                    },
                }
            )
        steps = 0
        verified = False
        fresh_screenshot = False
        fallback_used = False
        if self.config.takeover_pause:
            pos_fn = getattr(self.computer, "cursor_position", None)
            if callable(pos_fn):
                self.takeover.record_agent_pos(pos_fn())
        while steps < self.config.max_steps:
            if self._stop:
                return Result("stopped", "Stopped by user", steps, 0.0, trace)
            steers = self._pop_steering()
            if steers:
                self._was_steered = True
                verified = False
                joined = " | ".join(steers)
                on_event(Event("steer", f"steered: {joined}", {"instructions": steers}))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"[LIVE USER STEERING]: {joined}\n"
                            "Adapt your plan immediately to follow this guidance."
                        ),
                    }
                )
            if not fresh_screenshot:
                self._append_screenshot(messages, "Next action?")
            fresh_screenshot = False
            _prune_images(messages)
            steps += 1
            on_event(Event("step", f"Step {steps}", {"step": steps}))
            try:
                message = self.client.complete(messages)
            except LLMError as exc:
                # browser-use's fallback_llm: swap models once and keep going
                if self.config.fallback_model and not fallback_used:
                    fallback_used = True
                    fallback = self.config.fallback_model
                    self.client.config.model = fallback
                    on_event(Event("info", f"model error — switched to {fallback}"))
                    continue
                on_event(Event("error", str(exc)))
                return Result("error", str(exc), steps, 0.0, trace)

            if not self._steering.empty():
                # Discard stale reply generated before a live redirect arrived.
                continue

            calls = message.get("tool_calls") or []
            if not calls:
                text = (message.get("content") or "").strip()
                messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": "Respond with a tool call, not prose."})
                continue

            messages.append({"role": "assistant", "tool_calls": calls, "content": None})
            for idx, call in enumerate(calls):
                if self._stop:
                    return Result("stopped", "Stopped by user", steps, 0.0, trace)
                name = call["function"]["name"]
                args = _parse_args(call["function"].get("arguments"))

                if name == "done":
                    summary = args.get("summary", "")
                    success = bool(args.get("success"))
                    if success and self.config.verify_done and not verified:
                        verified = True
                        fresh_screenshot = True
                        on_event(Event("step", "checking the screen before calling it done"))
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.get("id", ""),
                                "content": "not accepted yet — verify against a fresh screenshot",
                            }
                        )
                        for rest in calls[idx + 1 :]:
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": rest.get("id", ""),
                                    "content": "skipped pending done verification",
                                }
                            )
                        self._append_screenshot(messages, VERIFY_PROMPT)
                        break
                    status = "success" if success else "failed"
                    on_event(Event("done", summary or status, {"status": status}))
                    return Result(status, summary, steps, 0.0, trace)

                if self.config.takeover_pause and name in _TAKEOVER_CHECK_ACTIONS:
                    pos_fn = getattr(self.computer, "cursor_position", None)
                    if callable(pos_fn):
                        self.takeover.wait_if_taken_over(
                            pos_fn, lambda: self._stop, on_event=on_event
                        )
                        if self._stop:
                            return Result("stopped", "Stopped by user", steps, 0.0, trace)

                on_event(
                    Event("action", _describe(name, args), {"name": name, "arguments": args})
                )
                try:
                    override = self._apply(name, args)
                    observation = "ok"
                    pos_fn = getattr(self.computer, "cursor_position", None)
                    if callable(pos_fn) and name in _TAKEOVER_CURSOR_ACTIONS:
                        self.takeover.record_agent_pos(pos_fn())
                except Exception as exc:  # noqa: BLE001 - surfaced back to the model
                    override = None
                    observation = f"action failed: {exc}"
                    on_event(Event("error", observation))
                trace.append(override or {"name": name, "arguments": args})
                messages.append(
                    {"role": "tool", "tool_call_id": call.get("id", ""), "content": observation}
                )
                if not self._steering.empty():
                    # Flush remaining tool calls with skipped ack so OpenAI schema stays valid
                    for rest in calls[calls.index(call) + 1 :]:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": rest.get("id", ""),
                                "content": "interrupted by live user steering",
                            }
                        )
                    break

        return Result("failed", f"Hit the {self.config.max_steps} step limit", steps, 0.0, trace)

    def _append_screenshot(self, messages: list[dict[str, Any]], prompt: str) -> None:
        shot = self.computer.screenshot()
        text = f"Screenshot ({shot.width}x{shot.height}). {prompt}"
        elements = self._dump_elements()
        if elements:
            text += "\nInteractive elements (call click_element with the index):\n" + elements
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {"type": "image_url", "image_url": {"url": shot.data_url()}},
                ],
            }
        )

    def _apply(self, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Execute one action. Returns a trace-override when what actually ran
        differs from what was asked (e.g. click_element resolves to raw coords).
        """
        c = self.computer
        if name == "click":
            c.click(args["x"], args["y"], args.get("button", "left"), int(args.get("clicks", 1)))
            lx, ly = self._to_logical(args["x"], args["y"])
            self._active_sink(Event("ripple", f"click ({lx}, {ly})", {"x": lx, "y": ly}))
        elif name == "type_text":
            c.type_text(args["text"])
        elif name == "key":
            c.key(args["keys"])
        elif name == "scroll":
            c.scroll(args["x"], args["y"], int(args["amount"]))
        elif name == "drag":
            c.drag(args["x1"], args["y1"], args["x2"], args["y2"])
        elif name == "launch":
            c.launch(args["name"])
        elif name == "click_at":
            c.click_at(args["x"], args["y"])
            x, y = args["x"], args["y"]
            self._active_sink(Event("ripple", f"click ({x}, {y})", {"x": x, "y": y}))
        elif name == "click_element":
            try:
                el = self._step_elements[int(args["index"])]
            except (KeyError, TypeError, ValueError, IndexError):
                raise ValueError(
                    f"no element {args.get('index')!r} in the current element list"
                ) from None
            if el.press():
                time.sleep(c.action_delay)
            else:
                c.click_at(el.x, el.y)
            self._active_sink(Event("ripple", f"click ({el.x}, {el.y})", {"x": el.x, "y": el.y}))
            # record semantic signature + raw coords so replays self-heal if UI shifts
            return {
                "name": "click_at",
                "arguments": {"x": el.x, "y": el.y, "role": el.role, "label": el.label},
            }
        elif name == "annotate":
            self._emit_annotation(args, self._active_sink)
        elif name == "batch":
            tag = self._screen_tag()
            executed: list[dict[str, Any]] = []
            pos_fn = getattr(self.computer, "cursor_position", None)
            for sub in args.get("actions", [])[:30]:
                if self._stop or (not self._replaying and not self._steering.empty()):
                    break
                if not isinstance(sub, dict):
                    continue
                sub_name = sub.get("name")
                if sub_name in {"batch", "done", "_scope"}:
                    continue
                if (
                    not self._replaying
                    and self.config.takeover_pause
                    and sub_name in _TAKEOVER_CHECK_ACTIONS
                    and callable(pos_fn)
                ):
                    self.takeover.wait_if_taken_over(
                        pos_fn, lambda: self._stop, on_event=self._active_sink
                    )
                    if self._stop:
                        break
                self._apply(sub_name, sub)
                if (
                    not self._replaying
                    and self.config.takeover_pause
                    and sub_name in _TAKEOVER_CURSOR_ACTIONS
                    and callable(pos_fn)
                ):
                    self.takeover.record_agent_pos(pos_fn())
                executed.append(sub)
                # browser-use aborts the batch when the page changes — the
                # plan's tail assumed an unchanged screen. Replays run fully.
                if not self._replaying and self._screen_tag() != tag:
                    break
            if len(executed) != len(args.get("actions", [])):
                return {"name": "batch", "arguments": {"actions": executed}}
        elif name == "wait":
            time.sleep(min(float(args.get("seconds", 1)), 10))
        elif name == "_scope":
            c.scope = ScopeRegion(tuple(args["region"]), args.get("app", ""))
        else:
            raise ValueError(f"unknown action {name}")
        return None


def _parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def _describe(name: str, args: dict[str, Any]) -> str:
    if name == "click":
        return f"click ({args.get('x')}, {args.get('y')})"
    if name == "click_at":
        return f"click ({args.get('x')}, {args.get('y')})"
    if name == "click_element":
        return f"click element {args.get('index')}"
    if name == "type_text":
        text = str(args.get("text", ""))
        return f"type {text[:40]!r}"
    if name == "key":
        return f"key {args.get('keys')}"
    if name == "launch":
        return f"launch {args.get('name')}"
    if name == "scroll":
        return f"scroll {args.get('amount')}"
    if name == "drag":
        return f"drag to ({args.get('x2')}, {args.get('y2')})"
    if name == "batch":
        return f"batch ×{len(args.get('actions', []))}"
    if name == "annotate":
        return f"annotate {args.get('kind', '')} {args.get('label', '')}".strip()
    if name == "wait":
        return f"wait {args.get('seconds')}s"
    return name


def _prune_images(messages: list[dict[str, Any]], keep: int = MAX_IMAGES) -> None:
    """Drop old screenshots so the context stays small (and fast)."""
    image_indices = [
        i
        for i, m in enumerate(messages)
        if isinstance(m.get("content"), list)
        and any(part.get("type") == "image_url" for part in m["content"])
    ]
    for i in image_indices[:-keep] if len(image_indices) > keep else []:
        parts: Iterable[dict[str, Any]] = messages[i]["content"]
        text = next((p.get("text", "") for p in parts if p.get("type") == "text"), "")
        messages[i] = {"role": "user", "content": f"{text} [older screenshot dropped]"}
