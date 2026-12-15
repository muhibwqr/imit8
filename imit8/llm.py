"""Thin OpenRouter client (chat completions with vision + tool calls)."""

from __future__ import annotations

import json
from typing import Any

import requests

from .config import Config


class LLMError(RuntimeError):
    pass


TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "click_element",
            "description": (
                "Press element N from the 'Interactive elements' list that "
                "accompanies the screenshot. Always prefer this over click when "
                "the list is present — it acts directly on the element without "
                "moving the pointer."
            ),
            "parameters": {
                "type": "object",
                "properties": {"index": {"type": "integer"}},
                "required": ["index"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click",
            "description": "Click at a point in the screenshot's coordinate space.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                    "clicks": {"type": "integer", "minimum": 1, "maximum": 3},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "Type literal text with the keyboard.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "launch",
            "description": (
                "Open or bring focus to a target: an app name ('Calculator'), a "
                "URL ('https://…'), or a file path. Always prefer this over a "
                "launcher UI like Spotlight."
            ),
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "key",
            "description": "Press a key or chord, e.g. 'enter', 'cmd+space', 'ctrl+shift+t'.",
            "parameters": {
                "type": "object",
                "properties": {"keys": {"type": "string"}},
                "required": ["keys"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "Scroll at a point. Positive amount scrolls up, negative down.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "amount": {"type": "integer"},
                },
                "required": ["x", "y", "amount"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "drag",
            "description": "Drag from one point to another with the left button held.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x1": {"type": "number"},
                    "y1": {"type": "number"},
                    "x2": {"type": "number"},
                    "y2": {"type": "number"},
                },
                "required": ["x1", "y1", "x2", "y2"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "Wait for the screen to settle before looking again.",
            "parameters": {
                "type": "object",
                "properties": {"seconds": {"type": "number", "maximum": 10}},
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch",
            "description": (
                "Fire a planned sequence of actions back-to-back in a single step. "
                "Use it for fast-moving screens (games, live UIs) where acting once "
                "per screenshot is too slow, or to chain obvious steps without "
                "re-checking. Each action is an object like {\"name\": \"key\", "
                "\"keys\": \"space\"} or {\"name\": \"wait\", \"seconds\": 0.4} — "
                "any of click, type_text, key, scroll, drag, wait, launch."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "actions": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["actions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "annotate",
            "description": (
                "Draw a live visual overlay on the user's screen without moving their mouse: "
                "'point' glides the buddy cursor to (x, y) with a label, 'circle' rings a UI "
                "element, 'box' highlights a rectangle (x,y)-(x2,y2), 'arrow' draws an arrow "
                "from (x,y) to (x2,y2), 'path' draws a freehand sketch/polyline through `points` "
                "([[x,y], ...]), 'note' places a sticky note at (x,y), 'callout' displays floating "
                "on-screen text, and 'clear' clears the overlay."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": [
                            "point",
                            "circle",
                            "box",
                            "arrow",
                            "path",
                            "note",
                            "callout",
                            "clear",
                        ],
                    },
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "x2": {"type": "number"},
                    "y2": {"type": "number"},
                    "radius": {"type": "number"},
                    "points": {
                        "type": "array",
                        "items": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 2,
                            "maxItems": 2,
                        },
                        "description": "List of [x, y] points for kind='path' freehand drawing.",
                    },
                    "label": {"type": "string"},
                    "color": {"type": "string"},
                    "bg_color": {"type": "string"},
                    "text_color": {"type": "string"},
                    "ttl": {"type": "number"},
                },
                "required": ["kind"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "done",
            "description": "The task is complete (or impossible). Always end with this.",
            "parameters": {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "summary": {"type": "string"},
                },
                "required": ["success", "summary"],
            },
        },
    },
]

GUIDE_TOOLS: list[dict[str, Any]] = [
    next(t for t in TOOLS if t["function"]["name"] == "annotate"),
    {
        "type": "function",
        "function": {
            "name": "answer",
            "description": (
                "Finish answering the user's question about their screen. Shows an on-screen "
                "callout and optionally speaks the reply. Embed [POINT:x,y:label] or "
                "[CIRCLE:x,y,r:label] tags or call annotate first to point at UI elements."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "speak": {"type": "boolean"},
                    "theme": {
                        "type": "string",
                        "enum": ["midnight", "neon", "amber", "paper"],
                    },
                    "text_color": {"type": "string"},
                    "bg_color": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
]


class OpenRouterClient:
    def __init__(self, config: Config, session: requests.Session | None = None) -> None:
        self.config = config
        self.session = session or requests.Session()

    def complete(
        self,
        messages: list[dict[str, Any]],
        timeout: float = 120.0,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not self.config.api_key:
            raise LLMError("No OpenRouter API key. Set OPENROUTER_API_KEY or run `imit8 config`.")
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/imit8-agent/imit8",
            "X-Title": "imit8",
            **self.config.extra_headers,
        }
        active_tools = TOOLS if tools is None else tools
        body: dict[str, Any] = {
            "model": self.config.effective_model,
            "messages": messages,
            "temperature": 0,
        }
        if active_tools:
            body["tools"] = active_tools
            body["tool_choice"] = "required"
            body["parallel_tool_calls"] = bool(self.config.parallel_tool_calls)
        effort = "" if self.config.model_speed == "fastest" else self.config.reasoning_effort
        if effort:
            body["reasoning"] = {"effort": effort}
        resp = self.session.post(
            f"{self.config.base_url}/chat/completions",
            headers=headers,
            data=json.dumps(body),
            timeout=timeout,
        )
        if resp.status_code >= 400:
            raise LLMError(f"OpenRouter {resp.status_code}: {resp.text[:400]}")
        payload = resp.json()
        if "choices" not in payload:
            raise LLMError(f"Unexpected OpenRouter response: {payload}")
        return payload["choices"][0]["message"]

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Convenience alias used by MonitorEngine (supports tools=[] for JSON vision replies)."""
        return self.complete(messages, timeout=timeout, tools=tools)
