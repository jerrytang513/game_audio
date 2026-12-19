"""Configuration loader and defaults for Victoria 3 Voice Assistant."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = APP_ROOT / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "agy": {
        "executable": "agy",
        "model": "gemini-helium",
        "effort": "low",
        "mode": "auto",
        "extra_args": [],
        "turn_timeout_seconds": 60,
        "system_prompt": (
            "你是《维多利亚 3》(Victoria 3) 的实时游戏语音助手。"
            "玩家正在大屏幕上玩游戏，请用极其简短、直接、可执行的中文回答："
            "通常 1 到 3 句话，总字数尽量不超过 80 字，直接说去哪里点、怎么操作或核心原因，"
            "不要客套话、不要分大段长篇大论。如果消息中附带了截图文件路径，"
            "请先用文件读取工具查看该截图，再结合当前游戏画面给出精准操作建议。"
        ),
    },
    "voice": {
        "enabled": True,
        "engine": "vosk",
        "vosk_model_dir": "models/vosk-model-small-cn-0.22",
        "vosk_model_url": "https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip",
        "whisper_model_size": "small",
        "sample_rate": 16000,
        "input_device": None,
        "start_keywords": ["开始", "开始提问", "开始录音"],
        "stop_keywords": ["结束", "发送", "问完了", "说完了"],
        "screenshot_keywords": ["截图", "截屏", "看屏幕", "看画面"],
        "beep_feedback": True,
        "max_record_seconds": 30,
    },
    "screenshot": {
        "monitor_index": 1,
        "save_dir": "screenshots",
        "max_width": 1920,
        "max_history": 20,
    },
    "hotkeys": {
        "toggle_record": "f9",
        "take_screenshot": "f10",
        "toggle_listen": "f8",
    },
    "ui": {
        "window_width": 460,
        "window_height": 740,
        "always_on_top": False,
        "tts_enabled": False,
        "font_size": 14,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(path: Path | str | None = None) -> dict[str, Any]:
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not config_path.exists():
        return copy.deepcopy(DEFAULT_CONFIG)
    with config_path.open("r", encoding="utf-8") as f:
        user_cfg = json.load(f)
    return _deep_merge(DEFAULT_CONFIG, user_cfg)


def resolve_path(relative_or_abs: str, base: Path = APP_ROOT) -> Path:
    p = Path(relative_or_abs)
    return p if p.is_absolute() else (base / p).resolve()
