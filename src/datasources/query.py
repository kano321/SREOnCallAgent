"""Helpers for backward-compatible tool query inputs."""

from __future__ import annotations

import json
from typing import Any, Dict, Tuple


def parse_tool_query(raw_query: str) -> Tuple[Dict[str, Any], str]:
    """Accept JSON tool arguments while preserving legacy plain-text input."""
    text = (raw_query or "").strip()
    if not text.startswith("{"):
        return {}, text
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {}, text
    if not isinstance(payload, dict):
        return {}, text
    return payload, ""
