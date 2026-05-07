"""Load optional prompts.config.json (提示词助手) for optimize / reverse system prompts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from app.config import get_settings


def _default_bundled_path() -> Path | None:
    p = Path(__file__).resolve().parent.parent / "config" / "prompts.default.json"
    return p if p.is_file() else None


def _read_entries() -> list[dict[str, Any]]:
    s = get_settings()
    candidates: list[Path] = []
    if s.prompts_config_path:
        candidates.append(Path(s.prompts_config_path))
    env_p = os.environ.get("PROMPTS_CONFIG_PATH", "").strip()
    if env_p:
        candidates.append(Path(env_p))
    bundled = _default_bundled_path()
    if bundled:
        candidates.append(bundled)
    for p in candidates:
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return [x for x in data if isinstance(x, dict)]
        except Exception:
            continue
    return []


def get_natural_chinese_prompts() -> tuple[str | None, str | None]:
    """Returns (system_prompt, user_prompt_template) for mode natural-chinese, if present."""
    for row in _read_entries():
        if row.get("mode") == "natural-chinese":
            sp = row.get("system_prompt")
            up = row.get("user_prompt_template")
            if isinstance(sp, str) and sp.strip():
                return sp.strip(), up if isinstance(up, str) else None
    return None, None
