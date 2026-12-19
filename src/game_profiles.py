"""Game mode profiles (Victoria 3, Stellaris, Civilization VI) with dedicated AI prompts & local data."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import resolve_path


@dataclass(frozen=True)
class GameProfile:
    """Configuration bundle for one strategy game mode and its dedicated AI advisor."""

    game_id: str
    display_name: str
    short_label: str
    knowledge_dir: Path
    history_dir: Path
    system_prompt: str
    whisper_initial_prompt: str
    example_session_hint: str
    model: str | None = None
    effort: str | None = None


def build_game_profiles(cfg: dict[str, Any]) -> dict[str, GameProfile]:
    """Build ordered mapping of game_id -> GameProfile from merged config."""
    games_cfg = cfg.get("games") or {}
    base_history_dir = resolve_path(str(cfg.get("history", {}).get("save_dir", "history")))
    fallback_prompt = str(cfg.get("agy", {}).get("system_prompt", ""))
    fallback_kb = str(cfg.get("agy", {}).get("knowledge_dir") or cfg.get("agy", {}).get("knowledge_path") or "knowledge/vic3")

    profiles: dict[str, GameProfile] = {}
    for game_id, raw in games_cfg.items():
        if not isinstance(raw, dict):
            continue
        gid = str(game_id).strip()
        if not gid:
            continue
        kb_dir = resolve_path(str(raw.get("knowledge_dir") or fallback_kb))
        hist_sub = str(raw.get("history_subdir") or gid).strip() or gid
        hist_dir = (base_history_dir / hist_sub).resolve()
        profiles[gid] = GameProfile(
            game_id=gid,
            display_name=str(raw.get("display_name") or gid),
            short_label=str(raw.get("short_label") or raw.get("display_name") or gid),
            knowledge_dir=kb_dir,
            history_dir=hist_dir,
            system_prompt=str(raw.get("system_prompt") or fallback_prompt),
            whisper_initial_prompt=str(raw.get("whisper_initial_prompt") or ""),
            example_session_hint=str(raw.get("example_session_hint") or "默认开局"),
            model=str(raw["model"]).strip() if raw.get("model") else None,
            effort=str(raw["effort"]).strip() if raw.get("effort") else None,
        )

    return profiles


def load_last_active_game(
    history_root: Path,
    available_ids: list[str],
    default_id: str,
) -> str:
    """Restore last selected game mode from `history/app_state.json` if valid."""
    state_path = history_root / "app_state.json"
    if state_path.exists():
        try:
            with state_path.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                saved = str(data.get("active_game", "")).strip()
                if saved in available_ids:
                    return saved
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    if default_id in available_ids:
        return default_id
    return available_ids[0] if available_ids else "vic3"


def save_last_active_game(history_root: Path, game_id: str) -> None:
    """Atomically persist the active game mode (Python 3.9+ compatible)."""
    history_root.mkdir(parents=True, exist_ok=True)
    state_path = history_root / "app_state.json"
    tmp_path = history_root / f".app_state.json.tmp.{os.getpid()}.{threading.get_ident()}"
    payload = json.dumps({"active_game": game_id}, ensure_ascii=False, indent=2) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
        os.replace(tmp_path, state_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
