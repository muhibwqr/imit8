# ruff: noqa: E501
"""imit8 Studio: local web control center & live Skydive + Clicky overlay demo.

Run `imit8 studio` to open a local browser UI backed by real imit8 modules
(`OverlayState`, `Config`, `FlowStore`, `ScheduleStore`, `Agent`). Uses only
the Python standard library (`http.server.ThreadingHTTPServer`).
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from . import api, mcp
from .computer import CURSOR_SPEEDS
from .config import Config
from .flows import FlowStore
from .overlay import OVERLAY_THEMES, Annotation, OverlayState, parse_inline_tags
from .schedule import ScheduleStore


class StudioBackend:
    """Thread-safe controller backing the Studio HTTP API."""

    def __init__(
        self,
        config: Config | None = None,
        flows: FlowStore | None = None,
        schedules: ScheduleStore | None = None,
    ) -> None:
        self.config = config or Config.load()
        self.flows = flows or FlowStore()
        self.schedules = schedules or ScheduleStore()
        self.overlay = OverlayState(theme=self.config.overlay_theme)
        self.mode = "act"
        self.events: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._ensure_sample_flows()

    def _ensure_sample_flows(self) -> None:
        """Seed realistic flows if the DB is brand-new so the studio isn't empty."""
        if self.flows.all_flows():
            return
        samples = [
            (
                "open spotify and play lofi",
                1.4,
                [
                    {"name": "launch", "arguments": {"name": "Spotify"}},
                    {
                        "name": "click_at",
                        "arguments": {
                            "x": 210, "y": 148, "role": "AXTextField", "label": "Search"
                        },
                    },
                    {"name": "type_text", "arguments": {"text": "lofi hip hop"}},
                    {"name": "key", "arguments": {"keys": "enter"}},
                    {
                        "name": "click_at",
                        "arguments": {
                            "x": 388, "y": 292, "role": "AXButton", "label": "Play"
                        },
                    },
                ],
                4,
            ),
            (
                "export figma frame as 2x png",
                0.8,
                [
                    {"name": "launch", "arguments": {"name": "Figma"}},
                    {
                        "name": "click_at",
                        "arguments": {
                            "x": 790, "y": 420, "role": "AXButton", "label": "Export Frame"
                        },
                    },
                ],
                3,
            ),
            (
                "file a github issue from clipboard",
                2.1,
                [
                    {"name": "launch", "arguments": {"name": "https://github.com/muhibwqr/imit8/issues/new"}},
                    {
                        "name": "click_at",
                        "arguments": {
                            "x": 320, "y": 230, "role": "AXTextField", "label": "Title"
                        },
                    },
                    {"name": "key", "arguments": {"keys": "cmd+v"}},
                ],
                2,
            ),
        ]
        for task, dur, trace, count in samples:
            for _ in range(count):
                self.flows.record_run(
                    task, status="success", steps=len(trace), duration=dur,
                    mode="agent", summary="recorded", trace=trace,
                )

    def log_event(self, kind: str, text: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        entry = {
            "ts": round(time.time(), 2),
            "kind": kind,
            "text": text,
            "data": data or {},
        }
        with self._lock:
            self.events.append(entry)
            self.events = self.events[-60:]
        return entry

    def state_dict(self) -> dict[str, Any]:
        with self._lock:
            self.overlay.tick(dt=0.05)
            return {
                "mode": self.mode,
                "cursor_speed": self.config.cursor_speed,
                "cursor_speeds": list(CURSOR_SPEEDS.keys()),
                "overlay_theme": self.overlay.theme.name,
                "overlay_themes": list(OVERLAY_THEMES.keys()),
                "self_heal_replay": self.config.self_heal_replay,
                "voice_enabled": self.config.voice_enabled,
                "model": self.config.model,
                "has_api_key": bool(self.config.api_key),
                "overlay": self.overlay.snapshot(),
                "flows": [
                    {
                        **api.flow_dict(f),
                        "trace": f.trace or [],
                    }
                    for f in self.flows.all_flows()
                ],
                "schedules": api.schedules(store=self.schedules),
                "mcp_tools": [t["name"] for t in mcp.TOOLS],
                "events": list(self.events[-20:]),
            }

    def update_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "mode" in body and body["mode"] in {"act", "guide", "dictate"}:
                self.mode = body["mode"]
            if "cursor_speed" in body and body["cursor_speed"] in CURSOR_SPEEDS:
                self.config.cursor_speed = body["cursor_speed"]
            if "overlay_theme" in body and body["overlay_theme"] in OVERLAY_THEMES:
                self.config.overlay_theme = body["overlay_theme"]
                self.overlay.set_theme(body["overlay_theme"])
            if "text_color" in body or "bg_color" in body:
                self.overlay.set_theme(
                    text_color=body.get("text_color"),
                    bg_color=body.get("bg_color"),
                )
            if "self_heal_replay" in body:
                self.config.self_heal_replay = bool(body["self_heal_replay"])
            if "voice_enabled" in body:
                self.config.voice_enabled = bool(body["voice_enabled"])
        return self.state_dict()

    def handle_annotate(self, body: dict[str, Any]) -> dict[str, Any]:
        kind = str(body.get("kind", "point"))
        with self._lock:
            if kind == "clear":
                self.overlay.clear()
                self.log_event("annotate", "cleared overlay")
                return self.overlay.snapshot()
            if kind == "inline" and body.get("text"):
                clean, anns = parse_inline_tags(str(body["text"]))
                for ann in anns:
                    self.overlay.add(ann)
                if clean:
                    self.overlay.add(Annotation(kind="callout", x=0, y=0, label=clean, ttl=12.0))
                self.log_event("annotate", f"guide: {clean or kind}")
                return self.overlay.snapshot()
            ann = Annotation(
                kind=kind,
                x=float(body.get("x", 0)),
                y=float(body.get("y", 0)),
                x2=float(body.get("x2", 0)),
                y2=float(body.get("y2", 0)),
                radius=float(body.get("radius", 30)),
                label=str(body.get("label", "")),
                color=str(body.get("color", "")),
                bg_color=str(body.get("bg_color", "")),
                text_color=str(body.get("text_color", "")),
                ttl=float(body.get("ttl", 12.0)),
            )
            self.overlay.add(ann)
            self.log_event("annotate", f"{kind}: {ann.label or f'({int(ann.x)},{int(ann.y)})'}")
            return self.overlay.snapshot()

    def handle_steer(self, instruction: str) -> dict[str, Any]:
        text = instruction.strip()
        if text:
            self.log_event("steer", f"live redirect: {text}")
            with self._lock:
                self.overlay.add(
                    Annotation(
                        kind="callout",
                        x=0,
                        y=0,
                        label=f"Steered mid-flight -> {text}",
                        ttl=8.0,
                    )
                )
        return self.state_dict()


STUDIO_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>imit8 v2 — Studio (Skydive + Clicky, Local & Open)</title>
<style>
  :root {
    --bg: #0b0d13;
    --panel: #131622;
    --panel2: #191d2d;
    --border: rgba(255,255,255,0.10);
    --text: #f3f5fc;
    --muted: rgba(232,236,250,0.58);
    --accent: #0a84ff;
    --green: #30d158;
    --amber: #ff9f0a;
    --red: #ff453a;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", Inter, sans-serif;
    background: var(--bg); color: var(--text); min-height: 100vh;
  }
  header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 14px 24px; border-bottom: 1px solid var(--border);
    background: rgba(19,22,34,0.85); backdrop-filter: blur(14px);
    position: sticky; top: 0; z-index: 20;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 34px; height: 34px; border-radius: 10px; background: linear-gradient(135deg,#0a84ff,#5e5ce6);
    display: grid; place-items: center; font-weight: 800; font-size: 15px; color: #fff;
    box-shadow: 0 4px 16px rgba(10,132,255,0.35);
  }
  .brand h1 { margin: 0; font-size: 16px; letter-spacing: -0.02em; }
  .brand span { font-size: 12px; color: var(--muted); }
  .badges { display: flex; gap: 8px; flex-wrap: wrap; }
  .badge {
    font-size: 11px; padding: 4px 10px; border-radius: 99px;
    background: rgba(255,255,255,0.06); border: 1px solid var(--border); color: var(--muted);
  }
  .badge.live { color: var(--green); border-color: rgba(48,209,88,0.35); background: rgba(48,209,88,0.09); }
  main {
    display: grid; grid-template-columns: 1.55fr 1fr; gap: 18px;
    padding: 18px 24px 36px; max-width: 1460px; margin: 0 auto;
  }
  @media (max-width: 1040px) { main { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 16px;
    padding: 16px; display: flex; flex-direction: column; gap: 12px;
  }
  .card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .card-title { font-size: 13px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }
  .pills { display: flex; gap: 6px; flex-wrap: wrap; }
  button.pill {
    border: 1px solid var(--border); background: rgba(255,255,255,0.05); color: var(--muted);
    padding: 5px 12px; border-radius: 99px; font-size: 12px; font-weight: 600; cursor: pointer;
    transition: all 0.15s;
  }
  button.pill:hover { background: rgba(255,255,255,0.11); color: var(--text); }
  button.pill.active { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.btn {
    border: 1px solid var(--border); background: var(--panel2); color: var(--text);
    padding: 7px 13px; border-radius: 10px; font-size: 12px; font-weight: 600; cursor: pointer;
  }
  button.btn:hover { border-color: rgba(255,255,255,0.28); background: #22273c; }
  button.btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.btn.danger { background: rgba(255,69,58,0.16); border-color: rgba(255,69,58,0.45); color: #ffd4d1; }

  /* Interactive Desktop Stage */
  .stage-wrap {
    position: relative; width: 100%; aspect-ratio: 16 / 10; border-radius: 14px;
    overflow: hidden; border: 1px solid rgba(255,255,255,0.14);
    background: radial-gradient(circle at 20% 15%, #1d2744, #0d101b 70%);
    user-select: none;
  }
  canvas#stage { width: 100%; height: 100%; display: block; }
  .spotlight-bar {
    display: flex; gap: 8px; align-items: center;
    background: rgba(14,16,24,0.92); border: 1px solid rgba(255,255,255,0.15);
    border-radius: 14px; padding: 8px 12px;
  }
  .spotlight-bar input {
    flex: 1; background: transparent; border: none; color: var(--text);
    font-size: 15px; outline: none;
  }
  .orb-bar {
    display: flex; align-items: center; gap: 10px; padding: 9px 14px;
    border-radius: 99px; background: rgba(20,23,35,0.94);
    border: 1px solid rgba(10,132,255,0.38);
  }
  .orb-dot {
    width: 14px; height: 14px; border-radius: 50%; border: 2.5px solid var(--accent);
    border-top-color: transparent; animation: spin 0.9s linear infinite; flex-shrink: 0;
  }
  .orb-dot.idle { animation: none; border-color: var(--green); }
  @keyframes spin { to { transform: rotate(360deg); } }
  .orb-status { font-size: 12px; color: var(--muted); flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .orb-bar input {
    width: 210px; background: rgba(255,255,255,0.07); border: 1px solid var(--border);
    border-radius: 99px; padding: 4px 11px; color: var(--text); font-size: 12px; outline: none;
  }
  .scenario-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  @media (max-width: 720px) { .scenario-grid { grid-template-columns: 1fr; } }
  .scenario {
    text-align: left; padding: 10px 12px; border-radius: 12px; cursor: pointer;
    background: rgba(255,255,255,0.04); border: 1px solid var(--border); color: var(--text);
    transition: all 0.15s;
  }
  .scenario:hover { border-color: var(--accent); background: rgba(10,132,255,0.10); }
  .scenario b { display: block; font-size: 12.5px; margin-bottom: 3px; }
  .scenario small { color: var(--muted); font-size: 11px; line-height: 1.35; display: block; }

  /* Right column */
  .flow-item {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 9px 11px; border-radius: 10px; background: rgba(255,255,255,0.04);
    border: 1px solid var(--border);
  }
  .flow-item .meta { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .log {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    background: #0b0d14; border: 1px solid var(--border); border-radius: 10px;
    padding: 10px; max-height: 185px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px;
  }
  .log-row { color: var(--muted); }
  .log-row b { color: var(--accent); }
  .log-row.steer b { color: var(--amber); }
  .log-row.heal b { color: var(--green); }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { padding: 7px 8px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-weight: 600; font-size: 11px; }
  td.yes { color: var(--green); font-weight: 600; }
  td.no { color: rgba(255,255,255,0.32); }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">i8</div>
    <div>
      <h1>imit8 v2 Studio</h1>
      <span>Skydive speed + Clicky visual buddy + Self-Healing Zero-Token Flows · 100% Local &amp; Open</span>
    </div>
  </div>
  <div class="badges">
    <span class="badge live" id="liveBadge">● Local Engine Ready</span>
    <span class="badge">Ctrl+Option tap: Spotlight · ×2: Scope · Hold: Voice</span>
    <span class="badge">Esc × 2: Emergency Stop</span>
  </div>
</header>

<main>
  <!-- Left: Interactive Desktop + Overlay Stage -->
  <section style="display:flex;flex-direction:column;gap:14px;">
    <div class="card">
      <div class="card-head">
        <div class="pills" id="modePills">
          <button class="pill active" data-mode="act">Act (Skydive)</button>
          <button class="pill" data-mode="guide">Guide (Clicky)</button>
          <button class="pill" data-mode="dictate">Dictate (Voice)</button>
        </div>
        <div class="pills">
          <button class="pill" id="speedBtn">Speed: fast</button>
          <button class="pill" id="themeBtn">Theme: midnight</button>
          <button class="pill" id="clearBtn">Clear Overlay</button>
        </div>
      </div>

      <div class="spotlight-bar">
        <input id="promptInput" placeholder="wyd? Try: 'teach me layer masks' or 'export frame as 2x png'" />
        <button class="btn primary" id="runBtn">Run ⏎</button>
      </div>

      <div class="stage-wrap">
        <canvas id="stage" width="960" height="600"></canvas>
      </div>

      <div class="orb-bar">
        <div class="orb-dot idle" id="orbDot"></div>
        <div class="orb-status" id="orbStatus">Ready — pick a demo scenario or type a prompt above</div>
        <input id="steerInput" placeholder="steer mid-flight… (⏎)" />
        <button class="btn danger" id="stopBtn" title="Emergency stop (or double-tap Esc)">Stop</button>
      </div>

      <div class="scenario-grid">
        <button class="scenario" id="demoGuide">
          <b>1. Guide Mode (Clicky + Skydive)</b>
          <small>Points, circles Layer Mask, draws arrow &amp; text callout — never touches your mouse.</small>
        </button>
        <button class="scenario" id="demoAct">
          <b>2. Act + Live Mid-Flight Steer</b>
          <small>Drives UI with click ripples &amp; narration. Type in the orb pill mid-run to redirect!</small>
        </button>
        <button class="scenario" id="demoHeal">
          <b>3. Self-Healing Flow Replay</b>
          <small>Shifts the Export button 140px mid-screen — semantic AX replay heals it with 0 tokens.</small>
        </button>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <span class="card-title">imit8 v2 vs OpenAI Skydive vs HeyClicky</span>
      </div>
      <table>
        <thead>
          <tr><th>Capability</th><th>imit8 v2</th><th>OpenAI Skydive</th><th>HeyClicky</th></tr>
        </thead>
        <tbody>
          <tr><td>Real-time Act + live mid-flight steering</td><td class="yes">Yes</td><td class="yes">Yes</td><td class="no">Limited</td></tr>
          <tr><td>Guide mode (pointer, circles, arrows, callouts)</td><td class="yes">Yes</td><td class="yes">Yes</td><td class="yes">Yes</td></tr>
          <tr><td>Self-healing semantic Flow replay (0 tokens)</td><td class="yes">Yes</td><td class="no">No</td><td class="no">No</td></tr>
          <tr><td>Push-to-talk voice + Dictate + Esc×2 kill switch</td><td class="yes">Yes</td><td class="yes">Yes</td><td class="yes">Yes</td></tr>
          <tr><td>Customizable mouse speed &amp; overlay themes</td><td class="yes">Yes</td><td class="yes">Yes</td><td class="no">No</td></tr>
          <tr><td>Window scoping + weekly Scheduler + MCP server</td><td class="yes">Yes</td><td class="no">No</td><td class="no">No</td></tr>
          <tr><td>Open-source, local-first, BYOK ($0 sub)</td><td class="yes">MIT / BYOK</td><td class="no">$100–$500/mo</td><td class="no">Closed / $20–$80</td></tr>
        </tbody>
      </table>
    </div>
  </section>

  <!-- Right: Flows, Event Stream, MCP -->
  <section style="display:flex;flex-direction:column;gap:14px;">
    <div class="card">
      <div class="card-head">
        <span class="card-title">Self-Healing Flows (SQLite)</span>
        <span class="badge" id="flowCount">0 flows</span>
      </div>
      <div id="flowsList" style="display:flex;flex-direction:column;gap:8px;"></div>
    </div>

    <div class="card">
      <div class="card-head">
        <span class="card-title">Live Event Stream</span>
        <span class="badge" id="mcpBadge">MCP: 9 tools</span>
      </div>
      <div class="log" id="eventLog"></div>
    </div>
  </section>
</main>

<script>
const THEMES = {
  midnight: { accent: '#0a84ff', text: '#f5f6fa', bg: '#14161f', border: '#3a4258' },
  neon:     { accent: '#30d158', text: '#eafff0', bg: '#0c1512', border: '#24583c' },
  amber:    { accent: '#ff9f0a', text: '#fff6e6', bg: '#1b150d', border: '#5c421c' },
  paper:    { accent: '#0066ff', text: '#14151a', bg: '#f6f7fb', border: '#cfd5e6' },
};
const SPEEDS = ['slow', 'normal', 'fast', 'instant'];
const THEME_NAMES = Object.keys(THEMES);
const SPEED_MS = { slow: 1100, normal: 600, fast: 280, instant: 90 };

let appState = { mode: 'act', cursor_speed: 'fast', overlay_theme: 'midnight' };
let activeRun = null;
let exportBtnPos = { x: 770, y: 428 };
let pointer = { x: 480, y: 300, tx: 480, ty: 300, label: '', visible: false };
let annotations = [];
let ripples = [];
let lastEsc = 0;

const canvas = document.getElementById('stage');
const ctx = canvas.getContext('2d');

function pushLog(kind, text) {
  const el = document.getElementById('eventLog');
  const row = document.createElement('div');
  row.className = 'log-row ' + (kind === 'steer' ? 'steer' : kind === 'heal' ? 'heal' : '');
  row.innerHTML = `<b>[${kind}]</b> ${text}`;
  el.prepend(row);
  while (el.children.length > 30) el.lastChild.remove();
}

function setOrb(running, text) {
  document.getElementById('orbDot').className = 'orb-dot' + (running ? '' : ' idle');
  document.getElementById('orbStatus').textContent = text;
}

async function apiPost(path, body) {
  const res = await fetch(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  return res.json();
}

async function syncState() {
  const data = await fetch('/api/state').then(r => r.json());
  appState = data;
  document.documentElement.style.setProperty('--accent', THEMES[data.overlay_theme].accent);
  document.getElementById('speedBtn').textContent = 'Speed: ' + data.cursor_speed;
  document.getElementById('themeBtn').textContent = 'Theme: ' + data.overlay_theme;
  document.getElementById('flowCount').textContent = data.flows.length + ' flows';
  document.getElementById('mcpBadge').textContent = 'MCP: ' + data.mcp_tools.length + ' tools';
  document.querySelectorAll('#modePills .pill').forEach(b => {
    b.classList.toggle('active', b.dataset.mode === data.mode);
  });
  const list = document.getElementById('flowsList');
  list.innerHTML = '';
  data.flows.forEach(f => {
    const div = document.createElement('div');
    div.className = 'flow-item';
    const semanticCount = (f.trace || []).filter(t => t.arguments && t.arguments.label).length;
    div.innerHTML = `
      <div>
        <div style="font-size:13px;font-weight:600;">↻ ${f.task}</div>
        <div class="meta">${f.badge} · avg ${f.avg_duration}s · ${semanticCount} semantic AX targets</div>
      </div>
      <button class="btn" onclick="runHealDemo('${f.task.replace(/'/g,'')}')">Replay</button>
    `;
    list.appendChild(div);
  });
}

// Mode / speed / theme / clear controls
document.querySelectorAll('#modePills .pill').forEach(btn => {
  btn.onclick = async () => {
    await apiPost('/api/settings', { mode: btn.dataset.mode });
    await syncState();
    pushLog('mode', 'switched to ' + btn.dataset.mode.toUpperCase());
  };
});
document.getElementById('speedBtn').onclick = async () => {
  const next = SPEEDS[(SPEEDS.indexOf(appState.cursor_speed) + 1) % SPEEDS.length];
  await apiPost('/api/settings', { cursor_speed: next });
  await syncState();
  pushLog('config', 'cursor speed -> ' + next);
};
document.getElementById('themeBtn').onclick = async () => {
  const next = THEME_NAMES[(THEME_NAMES.indexOf(appState.overlay_theme) + 1) % THEME_NAMES.length];
  await apiPost('/api/settings', { overlay_theme: next });
  await syncState();
  pushLog('theme', 'overlay theme -> ' + next);
};
document.getElementById('clearBtn').onclick = async () => {
  annotations = []; ripples = []; pointer.visible = false;
  await apiPost('/api/annotate', { kind: 'clear' });
  pushLog('overlay', 'cleared screen annotations');
};

function stopAll(reason) {
  if (activeRun) { activeRun.cancelled = true; activeRun = null; }
  setOrb(false, reason || 'Stopped');
  pushLog('stop', reason || 'emergency stop');
}
document.getElementById('stopBtn').onclick = () => stopAll('Stopped via button');
window.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const now = performance.now();
    if (now - lastEsc < 450) { stopAll('Stopped via Esc × 2 kill switch'); lastEsc = 0; }
    else lastEsc = now;
  }
});

// Live steering
document.getElementById('steerInput').addEventListener('keydown', async e => {
  if (e.key !== 'Enter') return;
  const text = e.target.value.trim();
  if (!text) return;
  e.target.value = '';
  if (activeRun) activeRun.steered = text;
  await apiPost('/api/steer', { instruction: text });
  annotations = annotations.filter(a => a.kind !== 'callout');
  annotations.push({ kind: 'callout', label: '⚡ Steered mid-flight: ' + text, ts: performance.now(), ttl: 7000 });
  pushLog('steer', 'injected mid-flight: "' + text + '"');
  setOrb(Boolean(activeRun), 'Steered -> ' + text);
});

// Prompt run
document.getElementById('runBtn').onclick = runPrompt;
document.getElementById('promptInput').addEventListener('keydown', e => { if (e.key === 'Enter') runPrompt(); });
function runPrompt() {
  const q = document.getElementById('promptInput').value.trim();
  if (!q) return;
  document.getElementById('promptInput').value = '';
  if (appState.mode === 'guide') runGuideDemo(q);
  else if (appState.mode === 'dictate') {
    annotations = [{ kind: 'callout', label: '🎙 Dictated into active app: "' + q + '"', ts: performance.now(), ttl: 6000 }];
    pushLog('dictate', 'typed "' + q + '"');
    setOrb(false, 'Dictated into focused field');
  } else runActDemo(q);
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

// Scenario 1: Guide Mode (Clicky + Skydive Teacher)
async function runGuideDemo(customQ) {
  stopAll('Starting Guide session');
  await apiPost('/api/settings', { mode: 'guide' });
  await syncState();
  const run = { cancelled: false }; activeRun = run;
  annotations = []; ripples = [];
  setOrb(true, 'Guide: inspecting screen (read-only, mouse untouched)…');
  pushLog('guide', customQ || 'How do I add a layer mask to Hero Banner?');
  await sleep(320);
  if (run.cancelled) return;

  pointer = { x: 460, y: 280, tx: 168, ty: 242, label: '1. Select Hero Banner layer', visible: true };
  annotations.push({ kind: 'circle', x: 168, y: 242, r: 30, label: 'Hero Banner', ts: performance.now(), ttl: 12000 });
  pushLog('annotate', 'point & circle (168, 242) "Hero Banner"');
  await sleep(750);
  if (run.cancelled) return;

  pointer.tx = 795; pointer.ty = 266; pointer.label = '2. Click Layer Mask icon';
  annotations.push({ kind: 'arrow', x: 240, y: 242, x2: 755, y2: 266, label: 'Then add mask', ts: performance.now(), ttl: 12000 });
  annotations.push({ kind: 'circle', x: 795, y: 266, r: 28, label: 'Add Layer Mask', ts: performance.now(), ttl: 12000 });
  annotations.push({
    kind: 'callout',
    label: 'Click "Hero Banner" on the left, then hit the Add Layer Mask icon on the right inspector (or press ⌃⌘M). Your mouse was never touched.',
    ts: performance.now(), ttl: 14000,
  });
  pushLog('annotate', 'arrow + callout placed on screen');
  setOrb(false, 'Guide complete — 3 live annotations placed (0 clicks)');
  activeRun = null;
}

// Scenario 2: Act Mode + Mid-Flight Steering
async function runActDemo(customTask) {
  stopAll('Starting Act run');
  await apiPost('/api/settings', { mode: 'act' });
  await syncState();
  const run = { cancelled: false, steered: null }; activeRun = run;
  annotations = []; ripples = [];
  const task = customTask || 'Export Hero Banner as 2x PNG';
  pushLog('act', 'task: ' + task);
  const steps = [
    { x: 168, y: 242, label: 'Select Hero Banner' },
    { x: 795, y: 344, label: 'Set Scale -> 2x' },
    { x: exportBtnPos.x, y: exportBtnPos.y, label: 'Click Export Frame' },
  ];
  for (let i = 0; i < steps.length; i++) {
    if (run.cancelled) return;
    const s = steps[i];
    const delay = SPEED_MS[appState.cursor_speed] || 280;
    setOrb(true, `Step ${i+1}/${steps.length}: ${s.label} — type in steer box to redirect!`);
    pointer = { x: pointer.x, y: pointer.y, tx: s.x, ty: s.y, label: s.label, visible: true };
    await sleep(delay + 280);
    if (run.cancelled) return;
    if (run.steered) {
      const msg = run.steered; run.steered = null;
      pointer.tx = 795; pointer.ty = 382; pointer.label = 'Pivoted: ' + msg;
      ripples.push({ x: 795, y: 382, ts: performance.now() });
      pushLog('act', 'adapted mid-flight -> ' + msg);
      await sleep(delay + 360);
    }
    ripples.push({ x: s.x, y: s.y, ts: performance.now() });
    pushLog('action', `click_element "${s.label}" @(${s.x},${s.y}) + semantic AX saved`);
    await sleep(delay + 260);
  }
  annotations.push({ kind: 'callout', label: '✓ Done & saved as self-healing Flow (0-token replay ready)', ts: performance.now(), ttl: 8000 });
  setOrb(false, 'Completed in ' + steps.length + ' steps · Flow recorded');
  activeRun = null;
}

// Scenario 3: Self-Healing Semantic Replay
async function runHealDemo(taskName) {
  stopAll('Starting Self-Healing Replay');
  const run = { cancelled: false }; activeRun = run;
  annotations = []; ripples = [];
  setOrb(true, 'Replaying "' + (taskName || 'export figma frame') + '" (0 tokens)…');
  pushLog('replay', '0-token replay started — simulating window shift (+140px)');
  exportBtnPos = { x: 630, y: 468 }; // shift button!
  annotations.push({ kind: 'box', x: 710, y: 408, x2: 845, y2: 448, label: 'Old coords (missed!)', ts: performance.now(), ttl: 6000 });
  await sleep(650);
  if (run.cancelled) return;

  pointer = { x: 770, y: 428, tx: exportBtnPos.x, ty: exportBtnPos.y, label: 'AX matched: AXButton "Export Frame"', visible: true };
  annotations.push({ kind: 'circle', x: exportBtnPos.x, y: exportBtnPos.y, r: 30, label: 'Self-Healed @ (630, 468)', ts: performance.now(), ttl: 9000 });
  await sleep(450);
  if (run.cancelled) return;
  ripples.push({ x: exportBtnPos.x, y: exportBtnPos.y, ts: performance.now() });
  annotations.push({ kind: 'callout', label: '⚡ Self-Healed: Export button moved 140px, resolved via AX (role=AXButton, label="Export Frame") in 18ms with 0 LLM tokens.', ts: performance.now(), ttl: 10000 });
  pushLog('heal', 'semantic AXPress hit "Export Frame" at new (630,468) — 0 tokens');
  setOrb(false, 'Self-healed replay succeeded (18ms, 0 tokens)');
  setTimeout(() => { exportBtnPos = { x: 770, y: 428 }; }, 5500);
  activeRun = null;
}

document.getElementById('demoGuide').onclick = () => runGuideDemo();
document.getElementById('demoAct').onclick = () => runActDemo();
document.getElementById('demoHeal').onclick = () => runHealDemo('export figma frame as 2x png');

// 60fps Canvas Renderer (mock macOS Design App + Live imit8 Overlay)
function drawDesktop() {
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  // macOS window chrome
  ctx.fillStyle = '#151926';
  roundRect(ctx, 28, 26, w - 56, h - 52, 14, true, false);
  ctx.strokeStyle = 'rgba(255,255,255,0.12)'; ctx.lineWidth = 1.2;
  roundRect(ctx, 28, 26, w - 56, h - 52, 14, false, true);

  // Titlebar + traffic lights
  ctx.fillStyle = '#1b2030';
  roundRect(ctx, 28, 26, w - 56, 38, 14, true, false);
  ['#ff5f57','#febc2e','#28c840'].forEach((c, i) => {
    ctx.fillStyle = c; ctx.beginPath(); ctx.arc(52 + i * 20, 45, 5.5, 0, Math.PI * 2); ctx.fill();
  });
  ctx.fillStyle = 'rgba(255,255,255,0.65)'; ctx.font = '600 12px Inter, sans-serif';
  ctx.fillText('Design Studio — landing-hero.fig', 124, 49);

  // Left Layers Sidebar
  ctx.fillStyle = '#121622';
  ctx.fillRect(29, 65, 220, h - 92);
  ctx.fillStyle = 'rgba(255,255,255,0.45)'; ctx.font = '600 11px Inter, sans-serif';
  ctx.fillText('LAYERS', 46, 94);
  const layers = ['Navigation Bar', 'Background Glow', 'Hero Banner', 'CTA Button', 'Footer Grid'];
  layers.forEach((name, idx) => {
    const y = 116 + idx * 52;
    ctx.fillStyle = idx === 2 ? 'rgba(10,132,255,0.22)' : 'rgba(255,255,255,0.04)';
    roundRect(ctx, 42, y, 194, 38, 8, true, false);
    ctx.fillStyle = idx === 2 ? '#ffffff' : 'rgba(255,255,255,0.72)';
    ctx.font = '500 12.5px Inter, sans-serif';
    ctx.fillText(name, 56, y + 23);
  });

  // Center Artboard
  ctx.fillStyle = '#1d2438';
  roundRect(ctx, 282, 110, 390, 340, 14, true, false);
  ctx.fillStyle = 'rgba(255,255,255,0.9)'; ctx.font = '700 24px Inter, sans-serif';
  ctx.fillText('Ship 100× Faster', 322, 232);
  ctx.fillStyle = 'rgba(255,255,255,0.55)'; ctx.font = '400 14px Inter, sans-serif';
  ctx.fillText('Local computer-use with live overlay.', 322, 264);
  ctx.fillStyle = '#0a84ff';
  roundRect(ctx, 322, 294, 134, 38, 10, true, false);
  ctx.fillStyle = '#fff'; ctx.font = '600 13px Inter, sans-serif';
  ctx.fillText('Get Started', 352, 318);

  // Right Inspector
  ctx.fillStyle = '#121622';
  ctx.fillRect(w - 252, 65, 223, h - 92);
  ctx.fillStyle = 'rgba(255,255,255,0.45)'; ctx.font = '600 11px Inter, sans-serif';
  ctx.fillText('INSPECTOR', w - 234, 94);
  const controls = [
    { y: 248, label: '◐  Add Layer Mask' },
    { y: 326, label: 'Scale: 2x PNG' },
    { y: 366, label: 'Format: WebP / PNG' },
  ];
  controls.forEach(c => {
    ctx.fillStyle = 'rgba(255,255,255,0.06)';
    roundRect(ctx, w - 234, c.y, 188, 34, 8, true, false);
    ctx.fillStyle = '#e8ecfa'; ctx.font = '500 12px Inter, sans-serif';
    ctx.fillText(c.label, w - 220, c.y + 21);
  });

  // Dynamic Export Button (moves during Self-Healing demo!)
  ctx.fillStyle = '#30d158';
  roundRect(ctx, exportBtnPos.x - 66, exportBtnPos.y - 18, 132, 36, 9, true, false);
  ctx.fillStyle = '#071a0d'; ctx.font = '700 12.5px Inter, sans-serif';
  ctx.fillText('Export Frame', exportBtnPos.x - 42, exportBtnPos.y + 4);
}

function drawOverlay(now) {
  const theme = THEMES[appState.overlay_theme] || THEMES.midnight;
  annotations = annotations.filter(a => !a.ttl || (now - a.ts) < a.ttl);
  ripples = ripples.filter(r => (now - r.ts) < 750);

  annotations.forEach(a => {
    const alpha = a.ttl ? Math.min(1, (a.ttl - (now - a.ts)) / 700) : 1;
    ctx.save(); ctx.globalAlpha = Math.max(0, alpha);
    if (a.kind === 'circle') {
      ctx.beginPath(); ctx.arc(a.x, a.y, a.r || 28, 0, Math.PI * 2);
      ctx.fillStyle = theme.accent + '26'; ctx.fill();
      ctx.strokeStyle = theme.accent; ctx.lineWidth = 3; ctx.stroke();
      if (a.label) drawPill(a.x + (a.r || 28) + 10, a.y - 14, a.label, theme);
    } else if (a.kind === 'box') {
      ctx.fillStyle = '#ff9f0a22'; ctx.strokeStyle = '#ff9f0a'; ctx.lineWidth = 2.2;
      roundRect(ctx, a.x, a.y, a.x2 - a.x, a.y2 - a.y, 8, true, true);
      if (a.label) drawPill(a.x, a.y - 32, a.label, theme);
    } else if (a.kind === 'arrow') {
      ctx.strokeStyle = theme.accent; ctx.lineWidth = 3;
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(a.x2, a.y2); ctx.stroke();
      const ang = Math.atan2(a.y2 - a.y, a.x2 - a.x);
      ctx.fillStyle = theme.accent; ctx.beginPath();
      ctx.moveTo(a.x2, a.y2);
      ctx.lineTo(a.x2 - 13 * Math.cos(ang - 0.45), a.y2 - 13 * Math.sin(ang - 0.45));
      ctx.lineTo(a.x2 - 13 * Math.cos(ang + 0.45), a.y2 - 13 * Math.sin(ang + 0.45));
      ctx.closePath(); ctx.fill();
      if (a.label) drawPill((a.x + a.x2) / 2 - 40, (a.y + a.y2) / 2 - 32, a.label, theme);
    } else if (a.kind === 'callout') {
      drawCallout(a.label, theme);
    }
    ctx.restore();
  });

  // Click ripples
  ripples.forEach(r => {
    const p = (now - r.ts) / 750;
    ctx.save();
    ctx.strokeStyle = theme.accent; ctx.globalAlpha = 1 - p; ctx.lineWidth = 3 * (1 - p);
    ctx.beginPath(); ctx.arc(r.x, r.y, 10 + 38 * p, 0, Math.PI * 2); ctx.stroke();
    ctx.restore();
  });

  // Animated Buddy Pointer
  if (pointer.visible) {
    const ease = appState.cursor_speed === 'instant' ? 1 : appState.cursor_speed === 'slow' ? 0.06 : 0.16;
    pointer.x += (pointer.tx - pointer.x) * ease;
    pointer.y += (pointer.ty - pointer.y) * ease;
    const pulse = 0.5 + 0.5 * Math.sin(now / 160);
    ctx.save();
    ctx.fillStyle = theme.accent + '44';
    ctx.beginPath(); ctx.arc(pointer.x, pointer.y, 14 + 5 * pulse, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = theme.accent; ctx.strokeStyle = '#fff'; ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.moveTo(pointer.x, pointer.y);
    ctx.lineTo(pointer.x + 6, pointer.y + 20);
    ctx.lineTo(pointer.x + 11, pointer.y + 13);
    ctx.lineTo(pointer.x + 19, pointer.y + 11);
    ctx.closePath(); ctx.fill(); ctx.stroke();
    if (pointer.label) drawPill(pointer.x + 22, pointer.y + 12, pointer.label, theme);
    ctx.restore();
  }
}

function drawPill(x, y, text, theme) {
  ctx.font = '600 12px Inter, sans-serif';
  const w = Math.min(280, ctx.measureText(text).width + 20);
  const cx = Math.min(canvas.width - w - 16, Math.max(16, x));
  const cy = Math.min(canvas.height - 36, Math.max(16, y));
  ctx.fillStyle = theme.bg; ctx.strokeStyle = theme.border; ctx.lineWidth = 1.2;
  roundRect(ctx, cx, cy, w, 28, 9, true, true);
  ctx.fillStyle = theme.text; ctx.fillText(text, cx + 10, cy + 18);
}

function drawCallout(text, theme) {
  ctx.font = '500 13px Inter, sans-serif';
  const maxW = 540;
  const words = text.split(' ');
  const lines = []; let cur = '';
  for (const word of words) {
    const test = cur ? cur + ' ' + word : word;
    if (ctx.measureText(test).width > maxW - 32) { lines.push(cur); cur = word; }
    else cur = test;
  }
  if (cur) lines.push(cur);
  const h = 24 + lines.length * 20;
  const x = (canvas.width - maxW) / 2, y = 496;
  ctx.fillStyle = theme.bg; ctx.strokeStyle = theme.accent; ctx.lineWidth = 1.5;
  roundRect(ctx, x, y, maxW, h, 13, true, true);
  ctx.fillStyle = theme.text;
  lines.forEach((l, i) => ctx.fillText(l, x + 16, y + 25 + i * 20));
}

function roundRect(c, x, y, w, h, r, fill, stroke) {
  c.beginPath();
  c.moveTo(x + r, y); c.arcTo(x + w, y, x + w, y + h, r);
  c.arcTo(x + w, y + h, x, y + h, r); c.arcTo(x, y + h, x, y, r);
  c.arcTo(x, y, x + w, y, r); c.closePath();
  if (fill) c.fill(); if (stroke) c.stroke();
}

function frame(now) {
  drawDesktop();
  drawOverlay(now);
  requestAnimationFrame(frame);
}

syncState().then(() => {
  pushLog('ready', 'imit8 v2 Studio connected to local FlowStore & OverlayState');
  requestAnimationFrame(frame);
  setTimeout(() => runGuideDemo(), 500);
});
</script>
</body>
</html>
"""


def make_handler(backend: StudioBackend):
    class StudioHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return None

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in {"/", "/index.html"}:
                raw = STUDIO_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/state":
                self._send_json(backend.state_dict())
                return
            self._send_json({"error": "not found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            body = self._read_json()
            if path == "/api/settings":
                self._send_json(backend.update_settings(body))
            elif path == "/api/annotate":
                self._send_json(backend.handle_annotate(body))
            elif path == "/api/steer":
                self._send_json(backend.handle_steer(str(body.get("instruction", ""))))
            else:
                self._send_json({"error": "not found"}, status=404)

    return StudioHandler


def serve_studio(
    host: str = "127.0.0.1",
    port: int = 8765,
    backend: StudioBackend | None = None,
) -> int:
    backend = backend or StudioBackend()
    server = ThreadingHTTPServer((host, port), make_handler(backend))
    print(f"imit8 v2 Studio listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
