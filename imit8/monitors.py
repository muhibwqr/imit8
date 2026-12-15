"""Background screen & app monitors for imit8.

Tell imit8 to watch an app or your screen ("monitor Slack for deploy alerts",
"watch Linear for urgent issues") and it polls in the background, skips
unchanged frames with 0 LLM tokens, and records timestamped alerts that surface
instantly when you press Caps Lock (or your custom keybind).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .computer import Computer
from .config import HOME_DIR, Config
from .llm import OpenRouterClient

DEFAULT_MONITORS_DB = HOME_DIR / "monitors.sqlite"

MONITOR_SYSTEM_PROMPT = (
    "You are imit8's background screen monitor. You are given a screenshot of "
    "the user's desktop or target app and a condition to watch for. "
    "Reply ONLY with a compact JSON object: "
    '{"matched": true|false, "summary": "short <=12 word alert", '
    '"details": "1-2 sentence context"}. '
    "Set matched=true ONLY if the condition is clearly visible on screen right now."
)

_MONITOR_RE = re.compile(
    r"^\s*(?:monitor|watch)\s+(?:(?P<app>[A-Za-z0-9 ._-]+?)\s+for\s+)?(?P<cond>.+?)\s*$",
    re.IGNORECASE,
)


def parse_monitor_request(text: str) -> tuple[str, str] | None:
    """Parse 'monitor Slack for deploy alerts' -> ('Slack', 'deploy alerts').

    Returns None if *text* is not a monitor creation request.
    """
    m = _MONITOR_RE.match(text or "")
    if not m:
        return None
    app = (m.group("app") or "").strip()
    cond = (m.group("cond") or "").strip()
    if not cond:
        return None
    if app.lower() in {"screen", "my screen", "desktop", "everything", "updates"}:
        app = ""
    return app, cond


@dataclass
class Monitor:
    id: int
    name: str
    target_app: str
    condition: str
    interval_seconds: int = 30
    enabled: bool = True
    last_checked: float = 0.0
    last_summary: str = ""
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MonitorAlert:
    id: int
    monitor_id: int
    monitor_name: str
    target_app: str
    summary: str
    details: str = ""
    created_at: float = 0.0
    seen: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MonitorStore:
    """SQLite persistence for background monitors and their alerts."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_MONITORS_DB
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS monitors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    target_app TEXT NOT NULL DEFAULT '',
                    condition TEXT NOT NULL,
                    interval_seconds INTEGER NOT NULL DEFAULT 30,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_checked REAL NOT NULL DEFAULT 0,
                    last_summary TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS monitor_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    monitor_id INTEGER NOT NULL,
                    monitor_name TEXT NOT NULL,
                    target_app TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    seen INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(monitor_id) REFERENCES monitors(id) ON DELETE CASCADE
                )
                """
            )

    @staticmethod
    def _row_to_monitor(row: sqlite3.Row) -> Monitor:
        return Monitor(
            id=int(row["id"]),
            name=str(row["name"]),
            target_app=str(row["target_app"]),
            condition=str(row["condition"]),
            interval_seconds=int(row["interval_seconds"]),
            enabled=bool(row["enabled"]),
            last_checked=float(row["last_checked"]),
            last_summary=str(row["last_summary"]),
            created_at=float(row["created_at"]),
        )

    @staticmethod
    def _row_to_alert(row: sqlite3.Row) -> MonitorAlert:
        return MonitorAlert(
            id=int(row["id"]),
            monitor_id=int(row["monitor_id"]),
            monitor_name=str(row["monitor_name"]),
            target_app=str(row["target_app"]),
            summary=str(row["summary"]),
            details=str(row["details"]),
            created_at=float(row["created_at"]),
            seen=bool(row["seen"]),
        )

    def add(
        self,
        condition: str,
        target_app: str = "",
        name: str = "",
        interval_seconds: int = 30,
    ) -> Monitor:
        now = time.time()
        clean_app = target_app.strip()
        clean_cond = condition.strip()
        label = name.strip() or (f"{clean_app}: {clean_cond}" if clean_app else clean_cond)
        interval = max(5, int(interval_seconds))
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO monitors
                    (name, target_app, condition, interval_seconds, enabled, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (label, clean_app, clean_cond, interval, now),
            )
            mid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM monitors WHERE id = ?", (mid,)).fetchone()
        return self._row_to_monitor(row)

    def list(self, enabled_only: bool = False) -> list[Monitor]:
        q = "SELECT * FROM monitors"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY id DESC"
        with self._connect() as conn:
            rows = conn.execute(q).fetchall()
        return [self._row_to_monitor(r) for r in rows]

    def get(self, monitor_id: int) -> Monitor | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
        return self._row_to_monitor(row) if row else None

    def toggle(self, monitor_id: int, enabled: bool) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE monitors SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, monitor_id),
            )
        return cur.rowcount > 0

    def delete(self, monitor_id: int) -> bool:
        with self._connect() as conn:
            conn.execute("DELETE FROM monitor_alerts WHERE monitor_id = ?", (monitor_id,))
            cur = conn.execute("DELETE FROM monitors WHERE id = ?", (monitor_id,))
        return cur.rowcount > 0

    def mark_checked(self, monitor_id: int, summary: str = "", now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._connect() as conn:
            if summary:
                conn.execute(
                    "UPDATE monitors SET last_checked = ?, last_summary = ? WHERE id = ?",
                    (ts, summary, monitor_id),
                )
            else:
                conn.execute(
                    "UPDATE monitors SET last_checked = ? WHERE id = ?",
                    (ts, monitor_id),
                )

    def record_alert(
        self,
        monitor: Monitor,
        summary: str,
        details: str = "",
        now: float | None = None,
    ) -> MonitorAlert:
        ts = time.time() if now is None else now
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO monitor_alerts
                    (monitor_id, monitor_name, target_app, summary, details, created_at, seen)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (monitor.id, monitor.name, monitor.target_app, summary, details, ts),
            )
            aid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM monitor_alerts WHERE id = ?", (aid,)).fetchone()
        self.mark_checked(monitor.id, summary=summary, now=ts)
        return self._row_to_alert(row)

    def unread_alerts(self, limit: int = 20) -> list[MonitorAlert]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM monitor_alerts WHERE seen = 0 ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_alert(r) for r in rows]

    def recent_alerts(self, limit: int = 20) -> list[MonitorAlert]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM monitor_alerts ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_alert(r) for r in rows]

    def mark_seen(self, alert_ids: list[int] | None = None) -> int:
        with self._connect() as conn:
            if alert_ids is None:
                cur = conn.execute("UPDATE monitor_alerts SET seen = 1 WHERE seen = 0")
            else:
                if not alert_ids:
                    return 0
                placeholders = ",".join("?" for _ in alert_ids)
                cur = conn.execute(
                    f"UPDATE monitor_alerts SET seen = 1 WHERE id IN ({placeholders})",
                    alert_ids,
                )
        return cur.rowcount


def _parse_json_reply(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if m:
            try:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return {"matched": False, "summary": "", "details": ""}


class MonitorEngine:
    """Background daemon that evaluates enabled monitors and emits alerts."""

    def __init__(
        self,
        store: MonitorStore | None = None,
        config: Config | None = None,
        computer: Computer | None = None,
        client: OpenRouterClient | None = None,
        on_alert: Callable[[MonitorAlert], None] | None = None,
    ) -> None:
        self.store = store or MonitorStore()
        self.config = config or Config.load()
        self.computer = computer or Computer()
        self.client = client
        self.on_alert = on_alert
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_hashes: dict[int, str] = {}

    def _get_client(self) -> OpenRouterClient:
        if self.client is not None:
            return self.client
        model = self.config.monitor_model or self.config.model
        cfg = Config(
            api_key=self.config.api_key,
            model=model,
            base_url=self.config.base_url,
            timeout=self.config.timeout,
        )
        return OpenRouterClient(cfg)

    def check_monitor(self, monitor: Monitor, force: bool = False) -> MonitorAlert | None:
        """Evaluate a single monitor once. Skips unchanged frames unless force=True."""
        shot = self.computer.screenshot()
        digest = hashlib.sha256(shot.image).hexdigest()
        if not force and self._last_hashes.get(monitor.id) == digest:
            self.store.mark_checked(monitor.id)
            return None
        self._last_hashes[monitor.id] = digest

        target_hint = f"Target app: {monitor.target_app}. " if monitor.target_app else ""
        messages = [
            {"role": "system", "content": MONITOR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"{target_hint}Watch condition: {monitor.condition}",
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": shot.data_url()},
                    },
                ],
            },
        ]
        client = self._get_client()
        reply = client.chat(messages, tools=[])
        content = (reply.get("content") or "").strip()
        parsed = _parse_json_reply(content)
        if not parsed.get("matched"):
            self.store.mark_checked(monitor.id)
            return None

        summary = str(parsed.get("summary") or monitor.name).strip()
        details = str(parsed.get("details") or "").strip()
        if summary == monitor.last_summary and not force:
            self.store.mark_checked(monitor.id)
            return None

        alert = self.store.record_alert(monitor, summary=summary, details=details)
        if self.on_alert is not None:
            try:
                self.on_alert(alert)
            except Exception:  # noqa: BLE001 - UI callback must not kill worker
                pass
        return alert

    def tick(self, now: float | None = None) -> list[MonitorAlert]:
        ts = time.time() if now is None else now
        fired: list[MonitorAlert] = []
        for mon in self.store.list(enabled_only=True):
            if ts - mon.last_checked < mon.interval_seconds:
                continue
            try:
                alert = self.check_monitor(mon)
                if alert is not None:
                    fired.append(alert)
            except Exception:  # noqa: BLE001 - keep monitoring loop alive
                self.store.mark_checked(mon.id, now=ts)
        return fired

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="imit8-monitors")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self.config.api_key:
                self.tick()
            self._stop.wait(5.0)
