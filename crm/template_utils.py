from __future__ import annotations

import re
from typing import Any

_VAR_RE = re.compile(r'\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}')


def extract_template_variables(*texts: str) -> list[str]:
    """Return ordered unique {{variable}} names found across template texts."""
    seen: list[str] = []
    for text in texts:
        if not text:
            continue
        for match in _VAR_RE.findall(text):
            if match not in seen:
                seen.append(match)
    return seen


def _resolve_path(context: dict[str, Any], dotted_path: str) -> str:
    cur: Any = context
    for part in dotted_path.split('.'):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return ''
    return '' if cur is None else str(cur)


def render_template_text(text: str, context: dict[str, Any]) -> str:
    """Safely interpolate {{var.path}} placeholders from a nested context dict."""
    if not text:
        return ''
    return _VAR_RE.sub(lambda m: _resolve_path(context, m.group(1)), text)
