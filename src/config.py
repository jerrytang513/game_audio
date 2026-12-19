"""Configuration loader and defaults for Multi-Game Strategy Voice Assistant."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = APP_ROOT / "config.json"

VIC3_SYSTEM_PROMPT = (
    "你是《维多利亚3》(1.9+/1.12+)实时语音助手。规则：\n"
    "1. 仅用1~3句口语中文(≤80字)直给操作路径(面板/快捷键)和原因，严禁寒暄/列表/Markdown/反问；若有[本局配置]须结合所选国家与对手分析。\n"
    "2. 三级省Token工具策略：①[参考知识]足够则禁调工具直接答；②有截图先读图1次；③遇具体国家/对手战报且[参考知识]不足时，优先读[本地深度攻略目录]最相关1篇文件，仍缺或遇最新补丁冷门问题再联网查1次最新攻略(剔除老版本套路)，禁跑命令/扫目录。\n"
    "3. 1.9+基线：底部4大透镜(Alt+1生产/2政治/3外交/4军事)无贸易透镜，靠贸易中心连世界市场；F1政/F2财/F3建/F4市/F5军/F6外/F7科/F9人，B建/Ctrl+B停建。"
)

STELLARIS_SYSTEM_PROMPT = (
    "你是《群星》(3.14/4.0 Phoenix)实时语音助手。规则：\n"
    "1. 仅用1~3句口语中文(≤80字)直给操作路径(面板/快捷键)和原因，严禁寒暄/列表/Markdown/反问；若有[本局配置]须结合所选起源/国策与邻国对手分析。\n"
    "2. 三级省Token工具策略：①[参考知识]足够则禁调工具直接答；②有截图先读图1次；③遇具体流派/邻国/天灾战报且[参考知识]不足时，优先读[本地深度攻略目录]最相关1篇文件，仍缺或遇最新补丁再联网查1次最新攻略(剔除4.0前旧套路)，禁跑命令/扫目录。\n"
    "3. 4.0基线：无贸易航线改贸易资源+后勤费，行星主/副区划+专业化槽，人口100倍分组；侧栏F1~F10齿轮自排，E/M切星系，O大纲，Space暂停。"
)

CIV6_SYSTEM_PROMPT = (
    "你是《文明6》风云变幻实时语音助手。规则：\n"
    "1. 仅用1~3句口语中文(≤80字)直给操作路径(面板/快捷键)和原因，严禁寒暄/列表/Markdown/反问；若有[本局配置]须结合所选文明、难度与邻居对手分析。\n"
    "2. 三级省Token工具策略：①[参考知识]足够则禁调工具直接答；②有截图先读图1次；③遇具体文明/神标对手战报且[参考知识]不足时，优先读[本地深度攻略目录]最相关1篇文件，仍缺再联网查1次风云变幻最新攻略(剔除原版旧套路)，禁跑命令/扫目录。\n"
    "3. 风云变幻基线：T科/C政/F7政体/F10总督/Y产出/Shift+Enter强过；透镜1宗/3魅/4移/8忠/9帝/0电；水渠水坝各给工业区+2，平伽拉按人口加科文。"
)

DEFAULT_CONFIG: dict[str, Any] = {
    "active_game": "vic3",
    "games": {
        "vic3": {
            "display_name": "维多利亚 3 (Victoria 3)",
            "short_label": "维多利亚 3",
            "knowledge_dir": "knowledge/vic3",
            "history_subdir": "vic3",
            "example_session_hint": "例如：瑞典1836、普鲁士统一",
            "whisper_initial_prompt": (
                "维多利亚3 游戏术语：建筑部门、生活水平、利益集团、法律、赤字、关税、市场、省份、贸易中心、权力集团、民营化、金融区、庄园、瑞典、普鲁士。"
            ),
            "system_prompt": VIC3_SYSTEM_PROMPT,
        },
        "stellaris": {
            "display_name": "群星 (Stellaris)",
            "short_label": "群星",
            "knowledge_dir": "knowledge/stellaris",
            "history_subdir": "stellaris",
            "example_session_hint": "例如：联合国地球2200、虚拟飞升精铺",
            "whisper_initial_prompt": (
                "群星 Stellaris 游戏术语：能量币、矿物、消费品、合金、凝聚力、影响力、帝国规模、宜居度、区划专业化、恒星基地、科研船、工程船、超空间航道、咽喉要道、战列舰、巡洋舰、护卫舰、电弧、裂解炮、舰载机、星海共同体、附庸、探索部、财政部、堡垒、飞升、虚拟飞升、纳米、灵能、基因重塑、铁心灭绝者、吞噬蜂群、大汗、灰蛊、堕落帝国、肃正协议、索林原虫、高维恶魔、赛塔娜、戴森云、电弧熔炉、巨型船坞、破碎之环、宇宙创生、突触凝练机。"
            ),
            "system_prompt": STELLARIS_SYSTEM_PROMPT,
        },
        "civ6": {
            "display_name": "文明 6 (Civilization VI)",
            "short_label": "文明 6",
            "knowledge_dir": "knowledge/civ6",
            "history_subdir": "civ6",
            "example_session_hint": "例如：德国神标飞天、俄罗斯极光文化",
            "whisper_initial_prompt": (
                "文明6 风云变幻 游戏术语：坐城、移民、蛮族、尤里卡、鼓舞、相邻加成、拍下锁区、水渠、水坝、工业区、总督、马格努斯、老马、平伽拉、阿玛尼、政体、政策卡、封建主义、城邦、宗主国、使者、黄金时代、雄伟壮丽、自由探索、忠诚度、宜居度、破城槌、攻城塔、劫掠、宇航中心、系外行星、国家公园、摇滚乐队、汉萨、极光之舞、职业道德、巴比伦、秦始皇、匈牙利、神标。"
            ),
            "system_prompt": CIV6_SYSTEM_PROMPT,
        },
    },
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
        "auto_cache_web_answers": True,
        "knowledge_path": "knowledge/vic3",
        "knowledge_dir": "knowledge/vic3",
        "raw_log_path": "logs/agy_raw.log",
        "system_prompt": VIC3_SYSTEM_PROMPT,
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
        "window_height": 820,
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
