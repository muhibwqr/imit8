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
                        "ax_target_count": sum(
                            1
                            for step in (f.trace or [])
                            if isinstance(step.get("arguments"), dict)
                            and step["arguments"].get("label")
                        ),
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
<title>imit8 v2</title>
<style>
  :root {
    --bg: #090b10;
    --surface: #11141d;
    --surface2: #171b27;
    --border: rgba(255,255,255,0.08);
    --border-hi: rgba(255,255,255,0.16);
    --text: #f4f6fb;
    --muted: rgba(226,232,248,0.52);
    --accent: #0a84ff;
    --green: #30d158;
    --amber: #ff9f0a;
    --red: #ff453a;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Inter", sans-serif;
    background: var(--bg); color: var(--text); min-height: 100vh;
    -webkit-font-smoothing: antialiased;
  }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    height: 54px; padding: 0 22px; border-bottom: 1px solid var(--border);
    background: rgba(13,16,24,0.86); backdrop-filter: blur(18px);
    position: sticky; top: 0; z-index: 20;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .logo {
    width: 28px; height: 28px; border-radius: 8px;
    background: linear-gradient(135deg,#0a84ff,#5e5ce6);
    display: grid; place-items: center; font-weight: 800; font-size: 13px; color: #fff;
    box-shadow: 0 2px 12px rgba(10,132,255,0.32);
  }
  .brand h1 { margin: 0; font-size: 15px; font-weight: 600; letter-spacing: -0.02em; }
  .vtag {
    font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 99px;
    background: rgba(255,255,255,0.07); color: var(--muted);
  }
  .seg {
    display: inline-flex; padding: 3px; border-radius: 99px;
    background: rgba(255,255,255,0.05); border: 1px solid var(--border);
  }
  .seg button {
    border: none; background: transparent; color: var(--muted);
    padding: 5px 14px; border-radius: 99px; font-size: 12px; font-weight: 600;
    cursor: pointer; transition: all 0.16s;
  }
  .seg button:hover { color: var(--text); }
  .seg button.active { background: var(--accent); color: #fff; box-shadow: 0 1px 8px rgba(10,132,255,0.35); }
  .controls { display: flex; align-items: center; gap: 8px; }
  .chip-btn {
    border: 1px solid var(--border); background: rgba(255,255,255,0.04); color: var(--muted);
    padding: 5px 11px; border-radius: 99px; font-size: 11.5px; font-weight: 500;
    cursor: pointer; transition: all 0.15s;
  }
  .chip-btn:hover { color: var(--text); border-color: var(--border-hi); background: rgba(255,255,255,0.08); }
  .live-dot {
    width: 7px; height: 7px; border-radius: 50%; background: var(--green);
    box-shadow: 0 0 8px rgba(48,209,88,0.65); margin-left: 4px;
  }

  main {
    display: grid; grid-template-columns: 1.65fr 0.85fr; gap: 16px;
    padding: 16px 22px 24px; max-width: 1420px; margin: 0 auto;
  }
  @media (max-width: 1020px) { main { grid-template-columns: 1fr; } }

  .stage-card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 18px;
    padding: 14px; display: flex; flex-direction: column; gap: 11px;
  }
  .stage-wrap {
    position: relative; width: 100%; aspect-ratio: 16 / 10; border-radius: 13px;
    overflow: hidden; border: 1px solid rgba(255,255,255,0.10);
    background: #0b0e17; user-select: none;
  }
  canvas#stage { width: 100%; height: 100%; display: block; }

  .bar-row { display: flex; gap: 10px; align-items: center; }
  .spotlight {
    flex: 1; display: flex; align-items: center; gap: 8px;
    background: #0c0f17; border: 1px solid var(--border); border-radius: 12px;
    padding: 7px 8px 7px 14px; transition: border-color 0.15s;
  }
  .spotlight:focus-within { border-color: var(--accent); }
  .spotlight input {
    flex: 1; background: transparent; border: none; color: var(--text);
    font-size: 13.5px; outline: none;
  }
  .spotlight input::placeholder { color: rgba(226,232,248,0.36); }
  .btn {
    border: 1px solid var(--border); background: var(--surface2); color: var(--text);
    padding: 6px 12px; border-radius: 9px; font-size: 12px; font-weight: 600;
    cursor: pointer; transition: all 0.15s; white-space: nowrap;
  }
  .btn:hover { border-color: var(--border-hi); background: #202638; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn.primary:hover { filter: brightness(1.08); }
  .btn.danger { background: rgba(255,69,58,0.12); border-color: rgba(255,69,58,0.35); color: #ffb3ae; }
  .btn.danger:hover { background: rgba(255,69,58,0.22); }

  .orb {
    display: flex; align-items: center; gap: 10px; padding: 7px 10px 7px 13px;
    border-radius: 99px; background: #0c0f17; border: 1px solid var(--border);
  }
  .orb-dot {
    width: 11px; height: 11px; border-radius: 50%; border: 2px solid var(--accent);
    border-top-color: transparent; animation: spin 0.85s linear infinite; flex-shrink: 0;
  }
  .orb-dot.idle { animation: none; border-color: var(--green); }
  @keyframes spin { to { transform: rotate(360deg); } }
  .orb-status {
    font-size: 12px; color: var(--muted); flex: 1;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .orb input {
    width: 190px; background: rgba(255,255,255,0.05); border: 1px solid var(--border);
    border-radius: 99px; padding: 4px 11px; color: var(--text); font-size: 11.5px; outline: none;
  }
  .orb input:focus { border-color: var(--accent); }

  .demos { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  .demo-btn {
    display: flex; align-items: center; justify-content: space-between;
    padding: 9px 12px; border-radius: 11px; cursor: pointer;
    background: rgba(255,255,255,0.03); border: 1px solid var(--border);
    color: var(--text); font-size: 12px; font-weight: 600; transition: all 0.15s;
  }
  .demo-btn span { font-size: 11px; font-weight: 500; color: var(--muted); }
  .demo-btn:hover { border-color: var(--accent); background: rgba(10,132,255,0.09); }

  .rail { display: flex; flex-direction: column; gap: 14px; }
  .panel {
    background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
    padding: 14px; display: flex; flex-direction: column; gap: 10px;
  }
  .panel-head { display: flex; align-items: center; justify-content: space-between; }
  .panel-title { font-size: 11.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.07em; color: var(--muted); }
  .count { font-size: 11px; color: var(--muted); }
  .flow {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 9px 11px; border-radius: 11px; background: rgba(255,255,255,0.025);
    border: 1px solid var(--border);
  }
  .flow-name { font-size: 12.5px; font-weight: 600; color: var(--text); }
  .flow-meta { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .log {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px;
    background: #0b0d14; border: 1px solid var(--border); border-radius: 10px;
    padding: 10px; height: 220px; overflow-y: auto; display: flex; flex-direction: column; gap: 5px;
  }
  .log-row { color: var(--muted); line-height: 1.4; }
  .log-row b { color: var(--accent); font-weight: 600; }
  .log-row.steer b { color: var(--amber); }
  .log-row.heal b { color: var(--green); }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">i8</div>
    <h1>imit8</h1>
    <span class="vtag">v2</span>
  </div>
  <div class="seg" id="modePills">
    <button class="active" data-mode="act">Act</button>
    <button data-mode="guide">Guide</button>
    <button data-mode="dictate">Dictate</button>
  </div>
  <div class="controls">
    <button class="chip-btn" id="speedBtn">Speed · fast</button>
    <button class="chip-btn" id="themeBtn">Theme · midnight</button>
    <button class="chip-btn" id="clearBtn">Clear</button>
    <span class="live-dot" title="Local Engine Ready"></span>
  </div>
</header>

<main>
  <section class="stage-card">
    <div class="stage-wrap">
      <canvas id="stage" width="960" height="600"></canvas>
    </div>

    <div class="bar-row">
      <div class="spotlight">
        <input id="promptInput" placeholder="wyd? Ask Guide to point, or tell Act what to do…" />
        <button class="btn primary" id="runBtn">Run ⏎</button>
      </div>
    </div>

    <div class="orb">
      <div class="orb-dot idle" id="orbDot"></div>
      <div class="orb-status" id="orbStatus">Ready</div>
      <input id="steerInput" placeholder="steer mid-flight… (⏎)" />
      <button class="btn danger" id="stopBtn" title="Esc × 2 to stop">Stop</button>
    </div>

    <div class="demos">
      <button class="demo-btn" id="demoGuide">1. Guide Mode <span>0 clicks</span></button>
      <button class="demo-btn" id="demoAct">2. Act + Steer <span>live redirect</span></button>
      <button class="demo-btn" id="demoHeal">3. Self-Healing <span>0 tokens</span></button>
    </div>
  </section>

  <aside class="rail">
    <div class="panel">
      <div class="panel-head">
        <span class="panel-title">Self-Healing Flows</span>
        <span class="count" id="flowCount">0 flows</span>
      </div>
      <div id="flowsList" style="display:flex;flex-direction:column;gap:7px;"></div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <span class="panel-title">Live Activity</span>
        <span class="count" id="mcpBadge">MCP · 9 tools</span>
      </div>
      <div class="log" id="eventLog"></div>
    </div>
  </aside>
</main>

<script>
const THEMES = {
  midnight: { accent: '#0a84ff', text: '#f5f6fa', bg: 'rgba(17,20,30,0.94)', border: 'rgba(255,255,255,0.16)' },
  neon:     { accent: '#30d158', text: '#eafff0', bg: 'rgba(11,22,17,0.94)', border: 'rgba(48,209,88,0.38)' },
  amber:    { accent: '#ff9f0a', text: '#fff6e6', bg: 'rgba(26,20,12,0.94)', border: 'rgba(255,159,10,0.38)' },
  paper:    { accent: '#0066ff', text: '#14151a', bg: 'rgba(248,249,253,0.96)', border: 'rgba(20,24,38,0.16)' },
};
const SPEEDS = ['slow', 'normal', 'fast', 'instant'];
const THEME_NAMES = Object.keys(THEMES);
const SPEED_MS = { slow: 1100, normal: 620, fast: 300, instant: 100 };

let appState = { mode: 'guide', cursor_speed: 'fast', overlay_theme: 'midnight' };
let activeRun = null;
let exportBtnPos = { x: 778, y: 444 };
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
  row.innerHTML = `<b>${kind}</b>  ${text}`;
  el.prepend(row);
  while (el.children.length > 24) el.lastChild.remove();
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
  document.getElementById('speedBtn').textContent = 'Speed · ' + data.cursor_speed;
  document.getElementById('themeBtn').textContent = 'Theme · ' + data.overlay_theme;
  document.getElementById('flowCount').textContent = data.flows.length + ' saved';
  document.getElementById('mcpBadge').textContent = 'MCP · ' + data.mcp_tools.length + ' tools';
  document.querySelectorAll('#modePills button').forEach(b => {
    b.classList.toggle('active', b.dataset.mode === data.mode);
  });
  const list = document.getElementById('flowsList');
  list.innerHTML = '';
  data.flows.slice(0, 4).forEach(f => {
    const div = document.createElement('div');
    div.className = 'flow';
    const axCount = f.ax_target_count || 0;
    const info = document.createElement('div');
    const nameEl = document.createElement('div');
    nameEl.className = 'flow-name';
    nameEl.textContent = '↻ ' + f.task;
    const metaEl = document.createElement('div');
    metaEl.className = 'flow-meta';
    metaEl.textContent = `${f.badge} · ${f.avg_duration}s · ${axCount} AX targets`;
    info.appendChild(nameEl);
    info.appendChild(metaEl);
    const btn = document.createElement('button');
    btn.className = 'btn';
    btn.textContent = 'Replay';
    btn.addEventListener('click', () => runHealDemo(f.task));
    div.appendChild(info);
    div.appendChild(btn);
    list.appendChild(div);
  });
}

document.querySelectorAll('#modePills button').forEach(btn => {
  btn.onclick = async () => {
    await apiPost('/api/settings', { mode: btn.dataset.mode });
    await syncState();
    pushLog('mode', btn.dataset.mode);
  };
});
document.getElementById('speedBtn').onclick = async () => {
  const next = SPEEDS[(SPEEDS.indexOf(appState.cursor_speed) + 1) % SPEEDS.length];
  await apiPost('/api/settings', { cursor_speed: next });
  await syncState();
  pushLog('speed', next);
};
document.getElementById('themeBtn').onclick = async () => {
  const next = THEME_NAMES[(THEME_NAMES.indexOf(appState.overlay_theme) + 1) % THEME_NAMES.length];
  await apiPost('/api/settings', { overlay_theme: next });
  await syncState();
  pushLog('theme', next);
};
document.getElementById('clearBtn').onclick = async () => {
  annotations = []; ripples = []; pointer.visible = false;
  await apiPost('/api/annotate', { kind: 'clear' });
  pushLog('clear', 'overlay cleared');
};

function stopAll(reason) {
  if (activeRun) { activeRun.cancelled = true; activeRun = null; }
  setOrb(false, reason || 'Stopped');
}
document.getElementById('stopBtn').onclick = () => { stopAll('Stopped'); pushLog('stop', 'stopped by user'); };
window.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const now = performance.now();
    if (now - lastEsc < 450) { stopAll('Stopped via Esc × 2'); pushLog('stop', 'Esc × 2 emergency stop'); lastEsc = 0; }
    else lastEsc = now;
  }
});

document.getElementById('steerInput').addEventListener('keydown', async e => {
  if (e.key !== 'Enter') return;
  const text = e.target.value.trim();
  if (!text) return;
  e.target.value = '';
  if (activeRun) activeRun.steered = text;
  await apiPost('/api/steer', { instruction: text });
  annotations = annotations.filter(a => a.kind !== 'callout');
  annotations.push({ kind: 'callout', label: 'Steered mid-flight → ' + text, ts: performance.now(), ttl: 7000 });
  pushLog('steer', '"' + text + '"');
  setOrb(Boolean(activeRun), 'Steered → ' + text);
});

document.getElementById('runBtn').onclick = runPrompt;
document.getElementById('promptInput').addEventListener('keydown', e => { if (e.key === 'Enter') runPrompt(); });
function runPrompt() {
  const q = document.getElementById('promptInput').value.trim();
  if (!q) return;
  document.getElementById('promptInput').value = '';
  if (appState.mode === 'guide') runGuideDemo(q);
  else if (appState.mode === 'dictate') {
    annotations = [{ kind: 'callout', label: 'Dictated into active app: "' + q + '"', ts: performance.now(), ttl: 6000 }];
    pushLog('dictate', '"' + q + '"');
    setOrb(false, 'Dictated into focused field');
  } else runActDemo(q);
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function runGuideDemo(customQ) {
  stopAll('Guide inspecting screen…');
  await apiPost('/api/settings', { mode: 'guide' });
  await syncState();
  const run = { cancelled: false }; activeRun = run;
  annotations = []; ripples = [];
  setOrb(true, 'Guide: pointing & drawing (0 clicks)…');
  pushLog('guide', customQ || 'How do I add a layer mask?');
  await sleep(320);
  if (run.cancelled) return;

  pointer = { x: 480, y: 290, tx: 148, ty: 266, label: '1. Select Hero Banner', visible: true };
  annotations.push({ kind: 'circle', x: 148, y: 266, r: 28, label: '1. Hero Banner', labelPos: 'top', ts: performance.now(), ttl: 14000 });
  pushLog('annotate', 'circle "Hero Banner"');
  await sleep(820);
  if (run.cancelled) return;

  pointer.tx = 778; pointer.ty = 266; pointer.label = '2. Add Layer Mask';
  annotations.push({ kind: 'curve', x: 178, y: 244, cx: 470, cy: 132, x2: 744, y2: 248, label: 'Then add mask', ts: performance.now(), ttl: 14000 });
  annotations.push({ kind: 'circle', x: 778, y: 266, r: 28, label: '2. Layer Mask', labelPos: 'top', ts: performance.now(), ttl: 14000 });
  annotations.push({
    kind: 'callout',
    label: 'Select Hero Banner on the left, then click Add Layer Mask in the Inspector (⌃⌘M). Mouse untouched.',
    ts: performance.now(), ttl: 16000,
  });
  pushLog('annotate', 'arrow + callout placed');
  setOrb(false, 'Guide complete — 3 live annotations (0 clicks)');
  activeRun = null;
}

async function runActDemo(customTask) {
  stopAll('Act starting…');
  await apiPost('/api/settings', { mode: 'act' });
  await syncState();
  const run = { cancelled: false, steered: null }; activeRun = run;
  annotations = []; ripples = [];
  const task = customTask || 'Export Hero Banner as 2x PNG';
  pushLog('act', task);
  const steps = [
    { x: 148, y: 266, label: 'Select Hero Banner' },
    { x: 778, y: 334, label: 'Set Scale → 2x PNG' },
    { x: exportBtnPos.x, y: exportBtnPos.y, label: 'Click Export Frame' },
  ];
  for (let i = 0; i < steps.length; i++) {
    if (run.cancelled) return;
    const s = steps[i];
    const delay = SPEED_MS[appState.cursor_speed] || 300;
    setOrb(true, `Step ${i+1}/${steps.length}: ${s.label}`);
    pointer = { x: pointer.x, y: pointer.y, tx: s.x, ty: s.y, label: s.label, visible: true };
    await sleep(delay + 340);
    if (run.cancelled) return;
    if (run.steered) {
      const msg = run.steered; run.steered = null;
      pointer.tx = 778; pointer.ty = 378; pointer.label = 'Pivoted: ' + msg;
      ripples.push({ x: 778, y: 378, ts: performance.now() });
      pushLog('act', 'pivoted → ' + msg);
      await sleep(delay + 400);
    }
    ripples.push({ x: s.x, y: s.y, ts: performance.now() });
    pushLog('click', `"${s.label}" + AX saved`);
    await sleep(delay + 280);
  }
  annotations.push({ kind: 'callout', label: 'Done — saved as self-healing Flow (0-token replay ready)', ts: performance.now(), ttl: 8000 });
  setOrb(false, 'Done in ' + steps.length + ' steps · Flow saved');
  activeRun = null;
}

async function runHealDemo(taskName) {
  stopAll('Replaying flow…');
  const run = { cancelled: false }; activeRun = run;
  annotations = []; ripples = [];
  setOrb(true, 'Replaying "' + (taskName || 'export figma frame') + '" (0 tokens)…');
  pushLog('replay', 'window shifted +140px');
  exportBtnPos = { x: 632, y: 472 };
  annotations.push({ kind: 'box', x: 712, y: 426, x2: 844, y2: 462, label: 'Old coords (missed)', ts: performance.now(), ttl: 7000 });
  await sleep(650);
  if (run.cancelled) return;

  pointer = { x: 778, y: 444, tx: exportBtnPos.x, ty: exportBtnPos.y, label: 'AX matched: Export Frame', visible: true };
  annotations.push({ kind: 'circle', x: exportBtnPos.x, y: exportBtnPos.y, r: 28, label: 'Healed @ (632, 472)', labelPos: 'top', ts: performance.now(), ttl: 9500 });
  await sleep(500);
  if (run.cancelled) return;
  ripples.push({ x: exportBtnPos.x, y: exportBtnPos.y, ts: performance.now() });
  annotations.push({ kind: 'callout', label: 'Self-Healed: Export button moved 140px — resolved via AXButton "Export Frame" in 18ms (0 tokens).', ts: performance.now(), ttl: 10000 });
  pushLog('heal', 'AXPress "Export Frame" @ (632,472) · 18ms · 0 tokens');
  setOrb(false, 'Self-healed in 18ms (0 tokens)');
  setTimeout(() => { exportBtnPos = { x: 778, y: 444 }; }, 6000);
  activeRun = null;
}

document.getElementById('demoGuide').onclick = () => runGuideDemo();
document.getElementById('demoAct').onclick = () => runActDemo();
document.getElementById('demoHeal').onclick = () => runHealDemo('export figma frame as 2x png');

function drawDesktop() {
  const w = canvas.width, h = canvas.height;
  // macOS Sonoma-inspired deep wallpaper gradient
  const grad = ctx.createLinearGradient(0, 0, w, h);
  grad.addColorStop(0, '#121a36');
  grad.addColorStop(0.55, '#0d1122');
  grad.addColorStop(1, '#18132a');
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, w, h);

  // macOS Menu Bar
  ctx.fillStyle = 'rgba(10,12,20,0.72)';
  ctx.fillRect(0, 0, w, 26);
  ctx.fillStyle = 'rgba(255,255,255,0.88)';
  ctx.font = '600 11.5px -apple-system, Inter, sans-serif';
  ctx.fillText('   Design Studio', 16, 17);
  ctx.fillStyle = 'rgba(255,255,255,0.52)';
  ctx.font = '500 11px -apple-system, Inter, sans-serif';
  ctx.fillText('File    Edit    View    Layer    Export', 136, 17);
  ctx.fillText('imit8 · Ready     12:30 PM', w - 156, 17);

  // macOS App Window
  ctx.save();
  ctx.shadowColor = 'rgba(0,0,0,0.45)'; ctx.shadowBlur = 28; ctx.shadowOffsetY = 12;
  ctx.fillStyle = '#141824';
  roundRect(ctx, 30, 44, w - 60, h - 72, 14, true, false);
  ctx.restore();
  ctx.strokeStyle = 'rgba(255,255,255,0.11)'; ctx.lineWidth = 1;
  roundRect(ctx, 30, 44, w - 60, h - 72, 14, false, true);

  // Titlebar
  ctx.fillStyle = '#191e2e';
  roundRect(ctx, 30, 44, w - 60, 36, 14, true, false);
  ctx.fillRect(30, 66, w - 60, 14);
  ['#ff5f57','#febc2e','#28c840'].forEach((c, i) => {
    ctx.fillStyle = c; ctx.beginPath(); ctx.arc(52 + i * 18, 62, 5, 0, Math.PI * 2); ctx.fill();
  });
  ctx.fillStyle = 'rgba(255,255,255,0.62)'; ctx.font = '500 11.5px -apple-system, Inter, sans-serif';
  ctx.fillText('landing-hero.fig — Design Studio', w / 2 - 92, 66);

  // Left Layers Sidebar
  ctx.fillStyle = '#111521';
  ctx.fillRect(31, 80, 212, h - 109);
  ctx.fillStyle = 'rgba(255,255,255,0.38)'; ctx.font = '600 10px Inter, sans-serif';
  ctx.fillText('LAYERS', 48, 108);
  const layers = ['Navigation Bar', 'Background Glow', 'Hero Banner', 'CTA Button', 'Footer Grid'];
  layers.forEach((name, idx) => {
    const y = 132 + idx * 54;
    ctx.fillStyle = idx === 2 ? 'rgba(10,132,255,0.20)' : 'rgba(255,255,255,0.03)';
    roundRect(ctx, 44, y, 186, 38, 8, true, false);
    if (idx === 2) {
      ctx.strokeStyle = 'rgba(10,132,255,0.45)'; ctx.lineWidth = 1;
      roundRect(ctx, 44, y, 186, 38, 8, false, true);
    }
    ctx.fillStyle = idx === 2 ? '#ffffff' : 'rgba(255,255,255,0.68)';
    ctx.font = '500 12px -apple-system, Inter, sans-serif';
    ctx.fillText(name, 58, y + 23);
  });

  // Center Artboard
  ctx.fillStyle = '#1b2236';
  roundRect(ctx, 274, 154, 412, 286, 14, true, false);
  ctx.strokeStyle = 'rgba(255,255,255,0.07)'; ctx.lineWidth = 1;
  roundRect(ctx, 274, 154, 412, 286, 14, false, true);
  ctx.fillStyle = 'rgba(255,255,255,0.92)'; ctx.font = '700 26px -apple-system, Inter, sans-serif';
  ctx.fillText('Ship 100× Faster', 316, 266);
  ctx.fillStyle = 'rgba(255,255,255,0.52)'; ctx.font = '400 13.5px -apple-system, Inter, sans-serif';
  ctx.fillText('Local computer-use with live overlay.', 316, 296);
  ctx.fillStyle = '#0a84ff';
  roundRect(ctx, 316, 324, 128, 36, 9, true, false);
  ctx.fillStyle = '#fff'; ctx.font = '600 12.5px -apple-system, Inter, sans-serif';
  ctx.fillText('Get Started', 345, 347);

  // Right Inspector
  ctx.fillStyle = '#111521';
  ctx.fillRect(w - 246, 80, 215, h - 109);
  ctx.fillStyle = 'rgba(255,255,255,0.38)'; ctx.font = '600 10px Inter, sans-serif';
  ctx.fillText('INSPECTOR', w - 228, 108);
  const controls = [
    { y: 248, label: '◐  Add Layer Mask' },
    { y: 316, label: 'Scale · 2x PNG' },
    { y: 360, label: 'Format · WebP / PNG' },
  ];
  controls.forEach(c => {
    ctx.fillStyle = 'rgba(255,255,255,0.05)';
    roundRect(ctx, w - 228, c.y, 180, 34, 8, true, false);
    ctx.fillStyle = '#e8ecfa'; ctx.font = '500 12px -apple-system, Inter, sans-serif';
    ctx.fillText(c.label, w - 214, c.y + 21);
  });

  // Dynamic Export Button
  ctx.fillStyle = '#30d158';
  roundRect(ctx, exportBtnPos.x - 66, exportBtnPos.y - 18, 132, 36, 9, true, false);
  ctx.fillStyle = '#061a0c'; ctx.font = '700 12.5px -apple-system, Inter, sans-serif';
  ctx.fillText('Export Frame', exportBtnPos.x - 41, exportBtnPos.y + 4);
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
      ctx.fillStyle = theme.accent + '24'; ctx.fill();
      ctx.strokeStyle = theme.accent; ctx.lineWidth = 2.6; ctx.stroke();
      if (a.label) drawPill(a.x - 52, a.y - (a.r || 28) - 34, a.label, theme);
    } else if (a.kind === 'box') {
      ctx.fillStyle = '#ff9f0a1c'; ctx.strokeStyle = '#ff9f0a'; ctx.lineWidth = 2;
      roundRect(ctx, a.x, a.y, a.x2 - a.x, a.y2 - a.y, 8, true, true);
      if (a.label) drawPill(a.x, a.y - 34, a.label, theme);
    } else if (a.kind === 'curve') {
      ctx.strokeStyle = theme.accent; ctx.lineWidth = 2.6;
      ctx.beginPath(); ctx.moveTo(a.x, a.y);
      ctx.quadraticCurveTo(a.cx, a.cy, a.x2, a.y2); ctx.stroke();
      const ang = Math.atan2(a.y2 - a.cy, a.x2 - a.cx);
      ctx.fillStyle = theme.accent; ctx.beginPath();
      ctx.moveTo(a.x2, a.y2);
      ctx.lineTo(a.x2 - 12 * Math.cos(ang - 0.42), a.y2 - 12 * Math.sin(ang - 0.42));
      ctx.lineTo(a.x2 - 12 * Math.cos(ang + 0.42), a.y2 - 12 * Math.sin(ang + 0.42));
      ctx.closePath(); ctx.fill();
      if (a.label) drawPill(a.cx - 48, a.cy + 10, a.label, theme);
    } else if (a.kind === 'callout') {
      drawCallout(a.label, theme);
    }
    ctx.restore();
  });

  ripples.forEach(r => {
    const p = (now - r.ts) / 750;
    ctx.save();
    ctx.strokeStyle = theme.accent; ctx.globalAlpha = 1 - p; ctx.lineWidth = 2.8 * (1 - p);
    ctx.beginPath(); ctx.arc(r.x, r.y, 10 + 38 * p, 0, Math.PI * 2); ctx.stroke();
    ctx.restore();
  });

  if (pointer.visible) {
    const ease = appState.cursor_speed === 'instant' ? 1 : appState.cursor_speed === 'slow' ? 0.06 : 0.16;
    pointer.x += (pointer.tx - pointer.x) * ease;
    pointer.y += (pointer.ty - pointer.y) * ease;
    const pulse = 0.5 + 0.5 * Math.sin(now / 170);
    ctx.save();
    ctx.fillStyle = theme.accent + '38';
    ctx.beginPath(); ctx.arc(pointer.x, pointer.y, 13 + 5 * pulse, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = theme.accent; ctx.strokeStyle = '#fff'; ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.moveTo(pointer.x, pointer.y);
    ctx.lineTo(pointer.x + 6, pointer.y + 19);
    ctx.lineTo(pointer.x + 11, pointer.y + 12);
    ctx.lineTo(pointer.x + 18, pointer.y + 10);
    ctx.closePath(); ctx.fill(); ctx.stroke();
    if (pointer.label) drawPill(pointer.x - 10, pointer.y + 26, pointer.label, theme);
    ctx.restore();
  }
}

function drawPill(x, y, text, theme) {
  ctx.font = '600 11.5px -apple-system, Inter, sans-serif';
  const w = Math.min(260, ctx.measureText(text).width + 20);
  const cx = Math.min(canvas.width - w - 20, Math.max(20, x));
  const cy = Math.min(canvas.height - 34, Math.max(32, y));
  ctx.save();
  ctx.shadowColor = 'rgba(0,0,0,0.35)'; ctx.shadowBlur = 10; ctx.shadowOffsetY = 3;
  ctx.fillStyle = theme.bg; ctx.strokeStyle = theme.border; ctx.lineWidth = 1.1;
  roundRect(ctx, cx, cy, w, 26, 8, true, true);
  ctx.restore();
  ctx.fillStyle = theme.text; ctx.fillText(text, cx + 10, cy + 17);
}

function drawCallout(text, theme) {
  ctx.font = '500 12.5px -apple-system, Inter, sans-serif';
  const maxW = 560;
  const words = text.split(' ');
  const lines = []; let cur = '';
  for (const word of words) {
    const test = cur ? cur + ' ' + word : word;
    if (ctx.measureText(test).width > maxW - 32) { lines.push(cur); cur = word; }
    else cur = test;
  }
  if (cur) lines.push(cur);
  const h = 22 + lines.length * 19;
  const x = (canvas.width - maxW) / 2, y = 510;
  ctx.save();
  ctx.shadowColor = 'rgba(0,0,0,0.45)'; ctx.shadowBlur = 16; ctx.shadowOffsetY = 4;
  ctx.fillStyle = theme.bg; ctx.strokeStyle = theme.accent; ctx.lineWidth = 1.4;
  roundRect(ctx, x, y, maxW, h, 12, true, true);
  ctx.restore();
  ctx.fillStyle = theme.text;
  lines.forEach((l, i) => ctx.fillText(l, x + 16, y + 23 + i * 19));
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
  pushLog('ready', 'local FlowStore & OverlayState connected');
  requestAnimationFrame(frame);
  setTimeout(() => runGuideDemo(), 450);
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
