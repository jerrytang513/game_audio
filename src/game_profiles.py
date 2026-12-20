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


MODEL_PRESETS: list[tuple[str, str, str, str]] = [
    # (UI label, model_id, effort, deep_effort)
    ("Neon Medium (推荐)", "gemini-4-neon", "medium", "high"),
    ("Neon Low (快+稳)", "gemini-4-neon", "low", "medium"),
    ("Neon High (深度)", "gemini-4-neon", "high", "xhigh"),
    ("Helium Medium (省)", "gemini-helium", "medium", "high"),
    ("Helium Low (极速)", "gemini-helium", "low", "medium"),
]

VALID_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")


def format_model_short_name(model_id: str) -> str:
    """Return a concise UI-friendly short name for an Antigravity CLI model ID."""
    low = (model_id or "").strip().lower()
    if "neon" in low:
        return "Neon"
    if "helium" in low:
        return "Helium"
    if "carbon" in low:
        return "Carbon"
    if "hydrogen" in low:
        return "Hydrogen"
    return (model_id or "AI").strip() or "AI"


def match_model_preset_label(model_id: str, effort: str) -> str:
    """Match a `(model_id, effort)` pair to a `MODEL_PRESETS` label or build a clean custom label."""
    norm_model = (model_id or "").strip().lower()
    norm_effort = (effort or "").strip().lower()
    for label, preset_model, preset_effort, _deep in MODEL_PRESETS:
        if preset_model.lower() == norm_model and preset_effort.lower() == norm_effort:
            return label
    short = format_model_short_name(model_id)
    eff_title = norm_effort.upper() if norm_effort == "xhigh" else norm_effort.capitalize()
    return f"{short} {eff_title}".strip()


def _load_app_state(history_root: Path) -> dict[str, Any]:
    state_path = history_root / "app_state.json"
    if not state_path.exists():
        return {}
    try:
        with state_path.open("r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _save_app_state(history_root: Path, updates: dict[str, Any]) -> None:
    """Atomically merge `updates` into `history/app_state.json` (Python 3.9+ compatible)."""
    history_root.mkdir(parents=True, exist_ok=True)
    state = _load_app_state(history_root)
    state.update(updates)
    state_path = history_root / "app_state.json"
    tmp_path = history_root / f".app_state.json.tmp.{os.getpid()}.{threading.get_ident()}"
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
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


def load_last_active_game(
    history_root: Path,
    available_ids: list[str],
    default_id: str,
) -> str:
    """Restore last selected game mode from `history/app_state.json` if valid."""
    data = _load_app_state(history_root)
    saved = str(data.get("active_game", "")).strip()
    if saved in available_ids:
        return saved
    if default_id in available_ids:
        return default_id
    return available_ids[0] if available_ids else "vic3"


def save_last_active_game(history_root: Path, game_id: str) -> None:
    """Atomically persist the active game mode while preserving other app_state keys."""
    _save_app_state(history_root, {"active_game": game_id})


def load_saved_model_selection(
    history_root: Path,
    default_model: str,
    default_effort: str,
    default_deep_effort: str,
) -> tuple[str, str, str]:
    """Restore saved `(model, effort, deep_effort)` from `history/app_state.json` if valid."""
    data = _load_app_state(history_root)
    model = str(data.get("model", "")).strip() or default_model
    effort = str(data.get("effort", "")).strip().lower()
    if effort not in VALID_EFFORTS:
        effort = default_effort
    deep_effort = str(data.get("deep_effort", "")).strip().lower()
    if deep_effort not in VALID_EFFORTS:
        deep_effort = default_deep_effort
    return model, effort, deep_effort


def save_model_selection(
    history_root: Path,
    model: str,
    effort: str,
    deep_effort: str,
) -> None:
    """Atomically persist selected `(model, effort, deep_effort)` in `history/app_state.json`."""
    _save_app_state(
        history_root,
        {
            "model": str(model).strip(),
            "effort": str(effort).strip().lower(),
            "deep_effort": str(deep_effort).strip().lower(),
        },
    )


def load_saved_monitor_index(
    history_root: Path,
    default_value: int | str = "auto",
) -> int | str:
    """Restore saved screenshot monitor choice (`'auto'` or 1-based int) from `app_state.json`."""
    data = _load_app_state(history_root)
    raw = data.get("monitor_index")
    if raw is None:
        return default_value
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    s = str(raw).strip().lower()
    if s in ("auto", "0", "primary", "game"):
        return "auto"
    try:
        idx = int(s)
        return idx if idx >= 1 else default_value
    except ValueError:
        return default_value


def save_monitor_index(history_root: Path, monitor_index: int | str) -> None:
    """Atomically persist screenshot monitor choice while preserving other app_state keys."""
    val: int | str = (
        monitor_index
        if isinstance(monitor_index, int) and not isinstance(monitor_index, bool) and monitor_index >= 1
        else "auto"
    )
    _save_app_state(history_root, {"monitor_index": val})


def load_saved_overlay_enabled(history_root: Path, default_enabled: bool = True) -> bool:
    """Restore persisted in-game overlay toggle from `app_state.json`."""
    data = _load_app_state(history_root)
    raw = data.get("overlay_enabled")
    if isinstance(raw, bool):
        return raw
    return bool(default_enabled)


def save_overlay_enabled(history_root: Path, enabled: bool) -> None:
    """Atomically persist in-game overlay enabled state."""
    _save_app_state(history_root, {"overlay_enabled": bool(enabled)})


def load_saved_overlay_anchor(
    history_root: Path,
    game_id: str,
) -> tuple[float, float] | None:
    """Restore per-game relative overlay anchor `(rx, ry)`, or None to use game default."""
    data = _load_app_state(history_root)
    anchors = data.get("overlay_anchors")
    if not isinstance(anchors, dict):
        return None
    entry = anchors.get(game_id)
    if isinstance(entry, (list, tuple)) and len(entry) == 2:
        try:
            rx = float(entry[0])
            ry = float(entry[1])
            if 0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0:
                return (rx, ry)
        except (TypeError, ValueError):
            return None
    return None


def save_overlay_anchor(
    history_root: Path,
    game_id: str,
    rx: float | None,
    ry: float | None,
) -> None:
    """Persist (or clear when None) per-game relative overlay anchor in `app_state.json`."""
    data = _load_app_state(history_root)
    anchors = data.get("overlay_anchors")
    updated = dict(anchors) if isinstance(anchors, dict) else {}
    if rx is None or ry is None:
        updated.pop(game_id, None)
    else:
        updated[game_id] = [round(float(rx), 4), round(float(ry), 4)]
    _save_app_state(history_root, {"overlay_anchors": updated})


def load_saved_input_device(
    history_root: Path,
    default_value: int | str | None = None,
) -> int | str | None:
    """Restore saved microphone preference (`None`/`'auto'` or saved device name) from `app_state.json`."""
    data = _load_app_state(history_root)
    if "input_device" not in data:
        return default_value
    raw = data.get("input_device")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    text = str(raw).strip()
    if not text or text.lower() == "auto":
        return None
    return text


def save_input_device(history_root: Path, device_pref: int | str | None) -> None:
    """Atomically persist microphone preference (`None` for auto/system default, or device name)."""
    val: int | str | None
    if device_pref is None or isinstance(device_pref, bool):
        val = None
    elif isinstance(device_pref, int):
        val = device_pref if device_pref >= 0 else None
    else:
        text = str(device_pref).strip()
        val = None if (not text or text.lower() == "auto") else text
    _save_app_state(history_root, {"input_device": val})


