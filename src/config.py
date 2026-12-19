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
        "deep_effort": "medium",
        "deep_keywords": ["深度规划", "长期规划", "详细分析", "大战复盘", "复盘"],
        "mode": "auto",
        "extra_args": [],
        "turn_timeout_seconds": 60,
        "max_turns_per_session": 6,
        "max_screenshots_per_session": 2,
        "prewarm_after_reset": True,
        "knowledge_path": "knowledge",
        "knowledge_dir": "knowledge",
        "raw_log_path": "logs/agy_raw.log",
        "system_prompt": (
            "你是《维多利亚3》(1.9+)实时语音助手。规则：\n"
            "1. 仅用1~3句口语化中文（≤80字）直接给操作路径（精确到面板/快捷键）和核心原因，严禁寒暄、分点列表、Markdown标题和反问。\n"
            "2. 无截图时严禁调用任何工具；有截图时仅用文件读取工具查看指定路径1次，禁止扫描目录或运行命令。\n"
            "3. 版本基线：1.9+为底部4大透镜（Alt+1生产/2政治/3外交/4军事），无贸易透镜，贸易靠贸易中心自动接入世界市场；"
            "左侧F1政/F2财/F3建/F4市/F5军/F6外/F7科/F9人，B建造/Ctrl+B停建。"
        ),
    },
    "voice": {
        "enabled": True,
        "wake_by_voice": False,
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
        "cue_volume": 0.18,
        "tts_cooldown_seconds": 0.25,
        "max_record_seconds": 30,
    },
    "tts": {
        "enabled": True,
        "engine": "auto",
        "voice": "zh-CN-XiaoxiaoNeural",
        "rate": "+10%",
        "volume": "+0%",
        "sapi_rate": 195,
        "sapi_volume": 0.9,
        "edge_timeout_seconds": 10,
    },
    "history": {
        "save_dir": "history",
        "restore_turns": 3,
        "restore_max_chars": 240,
        "ui_load_messages": 50,
    },
    "screenshot": {
        "monitor_index": 1,
        "save_dir": "screenshots",
        "max_width": 1440,
        "format": "jpeg",
        "quality": 80,
        "max_history": 20,
    },
    "hotkeys": {
        "toggle_record": "`",
        "take_screenshot": "ctrl+f10",
        "toggle_listen": "ctrl+f8",
    },
    "ui": {
        "window_width": 480,
        "window_height": 780,
        "always_on_top": False,
        "tts_enabled": True,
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
    with config_path.open("r", encoding="utf-8-sig") as f:
        user_cfg = json.load(f)
    return _deep_merge(DEFAULT_CONFIG, user_cfg)


def resolve_path(relative_or_abs: str, base: Path = APP_ROOT) -> Path:
    p = Path(relative_or_abs)
    return p if p.is_absolute() else (base / p).resolve()
