"""imit8 command line: `imit8` opens the spotlight, `imit8 run "task"` runs headless."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime

from .agent import Agent, Event
from .config import Config
from .flows import FlowStore
from .schedule import DAYS, ScheduleStore


def _print_event(event: Event) -> None:
    prefix = {
        "action": "→",
        "step": "·",
        "error": "!",
        "done": "✓",
        "flow": "★",
        "perf": "⚡",
    }.get(event.kind, " ")
    print(f" {prefix} {event.text}", flush=True)


def cmd_run(args: argparse.Namespace) -> int:
    agent = Agent()
    result = agent.run(" ".join(args.task), _print_event)
    print(f"\n{result.status}: {result.summary} ({result.steps} steps, {result.duration:.1f}s)")
    return 0 if result.status == "success" else 1


def cmd_fast(args: argparse.Namespace) -> int:
    agent = Agent()
    result = agent.run_fast(" ".join(args.task), _print_event)
    print(f"\n{result.status}: {result.summary} ({result.steps} steps, {result.duration:.1f}s)")
    return 0 if result.status == "success" else 1


def cmd_guide(args: argparse.Namespace) -> int:
    agent = Agent()
    result = agent.guide(" ".join(args.question), _print_event)
    print(f"\n{result.summary} ({len(result.trace)} annotations, {result.duration:.1f}s)")
    return 0 if result.status == "success" else 1


def cmd_studio(args: argparse.Namespace) -> int:
    from .studio import serve_studio  # noqa: PLC0415

    return serve_studio(host=args.host, port=args.port)


def cmd_flows(_: argparse.Namespace) -> int:
    store = FlowStore()
    flows = store.all_flows()
    if not flows:
        print("no flows yet — run something first")
        return 0
    for flow in flows:
        when = (
            datetime.fromtimestamp(flow.last_run_at).strftime("%Y-%m-%d %H:%M")
            if flow.last_run_at
            else "never"
        )
        bolt = "⚡" if flow.replayable else " "
        print(f"{bolt} [{flow.id:>3}] {flow.task}")
        print(f"      {flow.badge()} · last {when} · avg {flow.avg_duration:.1f}s")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    agent = Agent()
    flow = agent.store.get(args.flow_id)
    if flow is None:
        print(f"no flow with id {args.flow_id}", file=sys.stderr)
        return 1
    if not flow.replayable:
        print("flow has no recorded trace; running with the model instead")
        result = agent.run(flow.task, _print_event)
    else:
        result = agent.replay(flow, _print_event)
    print(f"\n{result.status}: {result.summary}")
    return 0 if result.status == "success" else 1


def cmd_forget(args: argparse.Namespace) -> int:
    FlowStore().forget(args.flow_id)
    print(f"forgot flow {args.flow_id}")
    return 0


def _parse_slots(days: list[str], times: list[str]) -> list[tuple[int, int]]:
    weekdays = []
    for day in days:
        key = day.lower()[:3]
        if key not in DAYS:
            raise ValueError(f"unknown day {day!r} (use {', '.join(DAYS)})")
        weekdays.append(DAYS.index(key))
    slots = []
    for stamp in times:
        hour, _, minute = stamp.partition(":")
        minutes = int(hour) * 60 + int(minute or 0)
        slots.extend((weekday, minutes) for weekday in weekdays)
    return slots


def cmd_schedule(args: argparse.Namespace) -> int:
    try:
        if args.once:
            slots, run_at = None, datetime.fromisoformat(args.once).timestamp()
        else:
            if not (args.days and args.at):
                raise ValueError("pass --days and --at for a weekly slot, or --once for a one-off")
            slots, run_at = _parse_slots(args.days, args.at), None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    schedule = ScheduleStore().add(" ".join(args.task), slots=slots, run_at=run_at)
    when = schedule.next_run()
    stamp = datetime.fromtimestamp(when).strftime("%a %d %b %H:%M") if when else "never"
    print(f"[{schedule.id}] {schedule.task}\n      {schedule.describe()} · next {stamp}")
    return 0


def cmd_schedules(_: argparse.Namespace) -> int:
    schedules = ScheduleStore().all()
    if not schedules:
        print("nothing scheduled — `imit8 calendar` opens the grid picker")
        return 0
    for schedule in schedules:
        when = schedule.next_run()
        stamp = datetime.fromtimestamp(when).strftime("%a %d %b %H:%M") if when else "never"
        mark = " " if schedule.enabled else "·"
        print(f"{mark} [{schedule.id:>3}] {schedule.task}")
        print(f"      {schedule.describe()} · next {stamp} · last {schedule.last_status or '—'}")
    return 0


def cmd_unschedule(args: argparse.Namespace) -> int:
    ScheduleStore().remove(args.schedule_id)
    print(f"removed schedule {args.schedule_id}")
    return 0


def cmd_calendar(_: argparse.Namespace) -> int:
    from PySide6.QtWidgets import QApplication

    from .calendar_view import CalendarWindow

    app = QApplication(sys.argv)
    window = CalendarWindow()
    window.show()
    return app.exec()


def cmd_config(args: argparse.Namespace) -> int:
    from .config import resolve_model

    config = Config.load()
    if args.api_key:
        config.api_key = args.api_key
        config.save_api_key()
    if args.model:
        config.model = resolve_model(args.model)
    if args.monitor_model:
        config.monitor_model = resolve_model(args.monitor_model)
    if args.model_speed:
        config.model_speed = args.model_speed
    if args.instructions is not None:
        config.custom_instructions = args.instructions
    if args.keybind:
        config.keybind = args.keybind
    if args.speed:
        config.cursor_speed = args.speed
    if args.theme:
        config.overlay_theme = args.theme
    config.save()
    print(
        f"model: {config.model} (effective: {config.effective_model})\n"
        f"model_speed: {config.model_speed}\nmonitor_model: {config.monitor_model}\n"
        f"keybind: {config.keybind}\nbase_url: {config.base_url}\n"
        f"cursor_speed: {config.cursor_speed}\noverlay_theme: {config.overlay_theme}\n"
        f"takeover_pause: {config.takeover_pause}\n"
        f"custom_instructions: {config.custom_instructions or '(none)'}"
    )
    print("api key: " + ("set" if config.api_key else "missing (set OPENROUTER_API_KEY)"))
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    from .memory import MemoryStore

    store = MemoryStore()
    action = args.memory_action
    if action == "list":
        entries = store.list()
        if not entries:
            print("no saved memories. try: imit8 memory add 'Use Apple Mail for email'")
            return 0
        for e in entries:
            print(f"#{e.id}  {e.text}")
        return 0
    if action == "add":
        entry = store.add(" ".join(args.text))
        print(f"remembered #{entry.id}: {entry.text}")
        return 0
    if action == "delete":
        ok = store.delete(args.entry_id)
        print(f"deleted memory #{args.entry_id}" if ok else f"no memory #{args.entry_id}")
        return 0 if ok else 1
    if action == "reset":
        n = store.reset()
        print(f"cleared {n} memory entr{'y' if n == 1 else 'ies'}")
        return 0
    return 0


def cmd_doctor(_: argparse.Namespace) -> int:
    import platform as plat
    import shutil

    from .computer import Computer
    from .memory import MemoryStore
    from .monitors import MonitorStore

    cfg = Config.load()
    print(f"OS: {plat.system()} {plat.release()} ({plat.machine()})")
    print(f"Model: {cfg.model} | Speed: {cfg.model_speed} (effective: {cfg.effective_model})")
    print(f"Action speed: {cfg.cursor_speed} | Keybind: {cfg.keybind}")
    key_state = "set" if cfg.api_key else "MISSING (run: imit8 config --api-key ...)"
    print(f"OpenRouter key: {key_state}")
    try:
        comp = Computer(
            target_width=cfg.effective_screenshot_width,
            cursor_speed=cfg.cursor_speed,
            jpeg_quality=cfg.effective_jpeg_quality,
        )
        backend = type(comp.pyautogui).__name__
        shot = comp.screenshot()
        print(f"Computer backend: OK ({backend}, capture {shot.width}x{shot.height})")
    except Exception as exc:  # noqa: BLE001
        print(f"Computer backend: ERROR ({exc})")
    if plat.system() == "Darwin":
        try:
            from .elements import frontmost_elements

            app, elems = frontmost_elements()
            print(f"macOS Accessibility: OK (frontmost={app or 'none'}, {len(elems)} elements)")
        except Exception as exc:  # noqa: BLE001
            print(f"macOS Accessibility: NEEDS PERMISSION ({exc})")
            print("  → Open System Settings > Privacy & Security > Accessibility")
    else:
        print(f"xdotool: {shutil.which('xdotool') or 'not found'}")
    print(
        f"Monitors: {len(MonitorStore().list())} configured | "
        f"Memories: {len(MemoryStore().list())} saved"
    )
    return 0


def cmd_monitor(args: argparse.Namespace) -> int:
    from .monitors import MonitorEngine, MonitorStore

    store = MonitorStore()
    action = args.monitor_action
    if action == "add":
        cond = " ".join(args.condition)
        mon = store.add(condition=cond, target_app=args.app or "", interval_seconds=args.interval)
        print(f"added monitor #{mon.id}: {mon.name} (every {mon.interval_seconds}s)")
        return 0
    if action == "list":
        mons = store.list()
        if not mons:
            print("no monitors configured. try: imit8 monitor add --app Slack 'deploy alerts'")
            return 0
        for m in mons:
            flag = "on" if m.enabled else "off"
            app = f"[{m.target_app}] " if m.target_app else ""
            print(f"#{m.id} [{flag}] {app}{m.condition} (every {m.interval_seconds}s)")
        return 0
    if action == "alerts":
        alerts = store.unread_alerts() if not args.all else store.recent_alerts()
        if not alerts:
            print("no monitor alerts.")
            return 0
        for a in alerts:
            tag = "unread" if not a.seen else "read"
            app = f"[{a.target_app}] " if a.target_app else ""
            print(f"#{a.id} ({tag}) {app}{a.summary}")
            if a.details:
                print(f"   {a.details}")
        if args.mark_read:
            store.mark_seen()
        return 0
    if action == "check":
        engine = MonitorEngine(store=store, config=Config.load())
        mon = store.get(args.monitor_id)
        if mon is None:
            print(f"no monitor #{args.monitor_id}")
            return 1
        alert = engine.check_monitor(mon, force=True)
        print(f"ALERT: {alert.summary}" if alert else "no match right now")
        return 0
    if action == "delete":
        ok = store.delete(args.monitor_id)
        print(f"deleted monitor #{args.monitor_id}" if ok else f"no monitor #{args.monitor_id}")
        return 0 if ok else 1
    return 0


def cmd_mcp(_: argparse.Namespace) -> int:
    from .mcp import serve

    return serve()


def cmd_ui(_: argparse.Namespace) -> int:
    from .ui import main as ui_main

    return ui_main()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="imit8", description="a local computer-use agent")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="run a task")
    run.add_argument("task", nargs="+")
    run.set_defaults(func=cmd_run)

    fast = sub.add_parser("fast", help="run via the element + decisions loop (no screenshots)")
    fast.add_argument("task", nargs="+")
    fast.set_defaults(func=cmd_fast)

    guide = sub.add_parser(
        "guide", help="Guide mode (Clicky + Skydive): see screen, annotate, answer — never click"
    )
    guide.add_argument("question", nargs="+")
    guide.set_defaults(func=cmd_guide)

    studio = sub.add_parser(
        "studio", help="launch the local web control center & interactive overlay studio"
    )
    studio.add_argument("--host", default="127.0.0.1")
    studio.add_argument("--port", type=int, default=8765)
    studio.set_defaults(func=cmd_studio)

    flows = sub.add_parser("flows", help="list recorded flows and their run counts")
    flows.set_defaults(func=cmd_flows)

    replay = sub.add_parser("replay", help="replay a recorded flow by id")
    replay.add_argument("flow_id", type=int)
    replay.set_defaults(func=cmd_replay)

    forget = sub.add_parser("forget", help="delete a flow")
    forget.add_argument("flow_id", type=int)
    forget.set_defaults(func=cmd_forget)

    config = sub.add_parser("config", help="show/write config")
    config.add_argument(
        "--api-key", metavar="KEY", help="store an OpenRouter key in ~/.imit8/config.json"
    )
    config.add_argument(
        "--model",
        metavar="MODEL",
        help="primary OpenRouter model or preset (astra, gemini, jev, flash)",
    )
    config.add_argument(
        "--monitor-model",
        metavar="MODEL",
        help="OpenRouter model for background screen monitors",
    )
    config.add_argument(
        "--model-speed",
        choices=["default", "fastest"],
        help="Skydive-style model speed: default (Astra 6.3) or fastest (Flash turbo)",
    )
    config.add_argument(
        "--instructions",
        metavar="TEXT",
        help="custom instructions respected on every Act & Guide turn",
    )
    config.add_argument(
        "--keybind",
        metavar="KEYS",
        help="global trigger keybind (default: caps_lock; e.g. ctrl+option, f18)",
    )
    config.add_argument(
        "--speed",
        choices=["deliberate", "slow", "balanced", "normal", "fast", "instant"],
        help="action / cursor movement speed",
    )
    config.add_argument(
        "--theme", choices=["midnight", "neon", "amber", "paper"], help="overlay color theme"
    )
    config.set_defaults(func=cmd_config)

    mem = sub.add_parser("memory", help="manage persistent user memory (like Skydive Memory)")
    mem_sub = mem.add_subparsers(dest="memory_action", required=True)
    mem_sub.add_parser("list", help="list remembered preferences").set_defaults(func=cmd_memory)
    m_madd = mem_sub.add_parser("add", help="remember a preference or rule")
    m_madd.add_argument("text", nargs="+")
    m_madd.set_defaults(func=cmd_memory)
    m_mdel = mem_sub.add_parser("delete", help="delete a memory entry by id")
    m_mdel.add_argument("entry_id", type=int)
    m_mdel.set_defaults(func=cmd_memory)
    mem_sub.add_parser("reset", help="clear all saved memory").set_defaults(func=cmd_memory)

    doc = sub.add_parser("doctor", help="verify OS permissions, backend, key, and monitors")
    doc.set_defaults(func=cmd_doctor)

    monitor = sub.add_parser("monitor", help="manage background screen & app monitors")
    mon_sub = monitor.add_subparsers(dest="monitor_action", required=True)
    m_add = mon_sub.add_parser("add", help="add a background monitor")
    m_add.add_argument("condition", nargs="+", help="what to watch for")
    m_add.add_argument("--app", default="", help="optional target app (e.g. Slack, Linear)")
    m_add.add_argument("--interval", type=int, default=30, help="poll interval in seconds")
    m_add.set_defaults(func=cmd_monitor)

    m_list = mon_sub.add_parser("list", help="list configured monitors")
    m_list.set_defaults(func=cmd_monitor)

    m_alerts = mon_sub.add_parser("alerts", help="show monitor alerts (same as Caps Lock briefing)")
    m_alerts.add_argument("--all", action="store_true", help="include already-read alerts")
    m_alerts.add_argument("--mark-read", action="store_true", help="mark unread alerts as read")
    m_alerts.set_defaults(func=cmd_monitor)

    m_check = mon_sub.add_parser("check", help="evaluate a monitor immediately")
    m_check.add_argument("monitor_id", type=int)
    m_check.set_defaults(func=cmd_monitor)

    m_del = mon_sub.add_parser("delete", help="delete a monitor by id")
    m_del.add_argument("monitor_id", type=int)
    m_del.set_defaults(func=cmd_monitor)

    schedule = sub.add_parser("schedule", help="run a task on a weekly slot")
    schedule.add_argument("task", nargs="+")
    schedule.add_argument(
        "--days", nargs="+", metavar="DAY", help=f"one or more of {', '.join(DAYS)}"
    )
    schedule.add_argument("--at", nargs="+", metavar="HH:MM", help="one or more times of day")
    schedule.add_argument(
        "--once", metavar="YYYY-MM-DDTHH:MM", help="run once at this local date and time"
    )
    schedule.set_defaults(func=cmd_schedule)

    schedules = sub.add_parser("schedules", help="list scheduled tasks")
    schedules.set_defaults(func=cmd_schedules)

    unschedule = sub.add_parser("unschedule", help="delete a schedule by id")
    unschedule.add_argument("schedule_id", type=int)
    unschedule.set_defaults(func=cmd_unschedule)

    calendar = sub.add_parser("calendar", help="open the drag-to-select week grid")
    calendar.set_defaults(func=cmd_calendar)

    mcp = sub.add_parser("mcp", help="serve the MCP tools on stdio for another agent")
    mcp.set_defaults(func=cmd_mcp)

    ui = sub.add_parser("ui", help="open the spotlight window (default)")
    ui.set_defaults(func=cmd_ui)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        return cmd_ui(args)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
