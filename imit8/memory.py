"""Persistent user memory for imit8 (preferences, habits, recurring context).

Stored locally in ~/.imit8/memory.json and injected into Act & Guide prompts,
with one-click reset just like Skydive's "Reset memory".
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import HOME_DIR

DEFAULT_MEMORY_PATH = HOME_DIR / "memory.json"


@dataclass
class MemoryEntry:
    id: int
    text: str
    created_at: float

    def to_dict(self) -> dict:
        return asdict(self)


class MemoryStore:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_MEMORY_PATH

    def _load_raw(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _save_raw(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(items, indent=2))

    def list(self) -> list[MemoryEntry]:
        out: list[MemoryEntry] = []
        for item in self._load_raw():
            if isinstance(item, dict) and item.get("text"):
                out.append(
                    MemoryEntry(
                        id=int(item.get("id", len(out) + 1)),
                        text=str(item["text"]),
                        created_at=float(item.get("created_at", 0.0)),
                    )
                )
        return out

    def add(self, text: str) -> MemoryEntry:
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("memory text cannot be empty")
        items = self._load_raw()
        for existing in items:
            if str(existing.get("text", "")).strip().lower() == cleaned.lower():
                return MemoryEntry(
                    id=int(existing["id"]),
                    text=str(existing["text"]),
                    created_at=float(existing.get("created_at", 0.0)),
                )
        next_id = max((int(i.get("id", 0)) for i in items), default=0) + 1
        entry = MemoryEntry(id=next_id, text=cleaned, created_at=time.time())
        items.append(entry.to_dict())
        self._save_raw(items)
        return entry

    def delete(self, entry_id: int) -> bool:
        items = self._load_raw()
        kept = [i for i in items if int(i.get("id", -1)) != int(entry_id)]
        if len(kept) == len(items):
            return False
        self._save_raw(kept)
        return True

    def reset(self) -> int:
        items = self._load_raw()
        count = len(items)
        self._save_raw([])
        return count

    def format_for_prompt(self, limit: int = 20) -> str:
        entries = self.list()[-limit:]
        if not entries:
            return ""
        lines = [f"- {e.text}" for e in entries]
        return "Remembered user preferences & context:\n" + "\n".join(lines)
