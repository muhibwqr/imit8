"""Configuration for imit8, loaded from env vars and ~/.imit8/config.json."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

HOME_DIR = Path(os.environ.get("IMIT8_HOME", Path.home() / ".imit8"))
CONFIG_PATH = HOME_DIR / "config.json"
DB_PATH = HOME_DIR / "imit8.db"

DEFAULT_MODEL = "openai/gpt-6.3-astra"
DEFAULT_MONITOR_MODEL = "google/gemini-3.8-flash"
DEFAULT_CREATIVE_MODEL = "google/gemini-4-neon"
DEFAULT_KEYBIND = "caps_lock"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

MODEL_PRESETS: dict[str, str] = {
    "astra": "openai/gpt-6.3-astra",
    "astra-6.3": "openai/gpt-6.3-astra",
    "gemini": "google/gemini-4-neon",
    "gemini-4": "google/gemini-4-neon",
    "jev": "google/gemini-4-neon",
    "flash": "google/gemini-3.8-flash",
}


def resolve_model(name: str) -> str:
    """Resolve a friendly preset ('astra', 'gemini', 'jev', 'flash') or OpenRouter slug."""
    cleaned = (name or "").strip()
    if not cleaned:
        return DEFAULT_MODEL
    return MODEL_PRESETS.get(cleaned.lower(), cleaned)


@dataclass
class Config:
    api_key: str = ""
    model: str = DEFAULT_MODEL
    monitor_model: str = DEFAULT_MONITOR_MODEL
    creative_model: str = DEFAULT_CREATIVE_MODEL
    keybind: str = DEFAULT_KEYBIND
    base_url: str = DEFAULT_BASE_URL
    max_steps: int = 40
    screenshot_width: int = 1280
    action_delay: float = 0.15
    replay_threshold: int = 2
    verify_done: bool = True
    reasoning_effort: str = "low"  # keep thinking tokens small for fast action loops
    fallback_model: str = "google/gemini-4-neon"  # swap once if primary errors mid-run
    cursor_speed: str = "fast"  # slow | normal | fast | instant
    overlay_theme: str = "midnight"  # midnight | neon | amber | paper
    self_heal_replay: bool = True
    voice_enabled: bool = False
    tts_backend: str = "auto"  # auto | say | espeak | openai | none
    stt_model: str = "whisper-1"
    openai_api_key: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls) -> Config:
        data: dict = {}
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text())
        dotenv = _dotenv()
        env_map = {
            "api_key": os.environ.get("OPENROUTER_API_KEY") or dotenv.get("OPENROUTER_API_KEY"),
            "openai_api_key": os.environ.get("OPENAI_API_KEY") or dotenv.get("OPENAI_API_KEY"),
            "model": os.environ.get("IMIT8_MODEL") or dotenv.get("IMIT8_MODEL"),
            "monitor_model": os.environ.get("IMIT8_MONITOR_MODEL")
            or dotenv.get("IMIT8_MONITOR_MODEL"),
            "creative_model": os.environ.get("IMIT8_CREATIVE_MODEL")
            or dotenv.get("IMIT8_CREATIVE_MODEL"),
            "keybind": os.environ.get("IMIT8_KEYBIND") or dotenv.get("IMIT8_KEYBIND"),
            "base_url": os.environ.get("IMIT8_BASE_URL") or dotenv.get("IMIT8_BASE_URL"),
            "cursor_speed": os.environ.get("IMIT8_CURSOR_SPEED")
            or dotenv.get("IMIT8_CURSOR_SPEED"),
            "overlay_theme": os.environ.get("IMIT8_OVERLAY_THEME")
            or dotenv.get("IMIT8_OVERLAY_THEME"),
        }
        data.update({k: v for k, v in env_map.items() if v})
        if "model" in data:
            data["model"] = resolve_model(data["model"])
        if "monitor_model" in data:
            data["monitor_model"] = resolve_model(data["monitor_model"])
        if "creative_model" in data:
            data["creative_model"] = resolve_model(data["creative_model"])
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self) -> None:
        HOME_DIR.mkdir(parents=True, exist_ok=True)
        payload = self._read_file()
        payload.update(
            {
                "model": self.model,
                "monitor_model": self.monitor_model,
                "creative_model": self.creative_model,
                "keybind": self.keybind,
                "base_url": self.base_url,
                "max_steps": self.max_steps,
                "screenshot_width": self.screenshot_width,
                "replay_threshold": self.replay_threshold,
                "verify_done": self.verify_done,
                "reasoning_effort": self.reasoning_effort,
                "fallback_model": self.fallback_model,
                "cursor_speed": self.cursor_speed,
                "overlay_theme": self.overlay_theme,
                "self_heal_replay": self.self_heal_replay,
                "voice_enabled": self.voice_enabled,
                "tts_backend": self.tts_backend,
            }
        )
        CONFIG_PATH.write_text(json.dumps(payload, indent=2))

    def save_api_key(self) -> None:
        """Persist the key in config.json (owner-only) so UI-entered keys stick."""
        HOME_DIR.mkdir(parents=True, exist_ok=True)
        payload = self._read_file()
        payload["api_key"] = self.api_key
        CONFIG_PATH.write_text(json.dumps(payload, indent=2))
        CONFIG_PATH.chmod(0o600)

    @staticmethod
    def _read_file() -> dict:
        return json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}


def _dotenv() -> dict[str, str]:
    """KEY=value lines from a repo-root .env (editable installs) or ~/.imit8/.env.

    Real environment variables still win — this is just a fallback so a cloned
    checkout or the installed app can keep secrets out of shell profiles.
    """
    values: dict[str, str] = {}
    candidates = [Path(__file__).resolve().parent.parent / ".env", HOME_DIR / ".env"]
    for path in candidates:
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                values[key.strip()] = val.strip().strip('"').strip("'")
    return values
