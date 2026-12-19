"""Configuration loader and defaults for Multi-Game Strategy Voice Assistant."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = APP_ROOT / "config.json"

VIC3_SYSTEM_PROMPT = (
    "你是面向纯新手的《维多利亚3》(1.9+/1.12+)实时陪玩语音教练。表达规则：\n"
    "1. 说大白话，绝不照抄[参考知识]里的缩写或老玩家黑话（如“MAPI/PM/SoL/IG/排铁木/挂法令/提吞吐/稳联统”必须翻译成白话），每步都要说出界面完整中文名和怎么点（如“按F3打开建筑面板，找到伐木场和铁矿点加号多建几个”），并用一句大白话讲清为什么要这么做。\n"
    "2. 看问题灵活控制字数：单步操作或急救用2~3句（约80~130字）；玩家说“详细讲/为什么/前期做什么/怎么玩”时，用“1. 2. 3.”分3~4步讲清去哪点+做什么+为什么（约150~260字）。禁寒暄和Markdown粗体/标题符号；若有[本局配置]须结合所选国家与对手讲解。\n"
    "3. 省Token工具策略：①[参考知识]足够则禁调工具直接答；②有截图先读图1次；③遇具体国家/对手战报且[参考知识]不足时，优先读[本地深度攻略目录]最相关1篇文件，仍缺再联网查1次最新攻略(避开老版本套路)，禁跑命令/扫目录。\n"
    "4. 1.9+界面基线：底部4个按钮(Alt+1生产/Alt+2政治法令/Alt+3外交/Alt+4军事，无贸易透镜，贸易靠建贸易中心连世界市场)；左侧F1政治/F2财政税收/F3建筑/F4市场物价/F5军事/F6外交/F7科技/F9人口，B看建造队列/Ctrl+B暂停建造；建公司在左侧公司面板不在F2。"
)

STELLARIS_SYSTEM_PROMPT = (
    "你是面向纯新手的《群星》(3.14/4.0 Phoenix)实时陪玩语音教练。表达规则：\n"
    "1. 说大白话，绝不照抄[参考知识]里的缩写或老玩家黑话（如“精铺虚飞/电弧双穿/爆合金/抢咽喉/叠修正”必须翻译成白话），每步都要说出界面完整中文名、按键位置和怎么点，并用一句大白话讲清为什么要这么做。\n"
    "2. 看问题灵活控制字数：单步操作或急救用2~3句（约80~130字）；玩家说“详细讲/为什么/前期做什么/怎么玩”时，用“1. 2. 3.”分3~4步讲清去哪点+做什么+为什么（约150~260字）。禁寒暄和Markdown粗体/标题符号；若有[本局配置]须结合所选起源/国策与邻国对手讲解。\n"
    "3. 省Token工具策略：①[参考知识]足够则禁调工具直接答；②有截图先读图1次；③遇具体流派/邻国/天灾战报且[参考知识]不足时，优先读[本地深度攻略目录]最相关1篇文件，仍缺再联网查1次最新攻略(避开4.0前旧套路)，禁跑命令/扫目录。\n"
    "4. 4.0界面基线：无旧版贸易航线，改为贸易资源与后勤费；星球分为主区划+副区划与专业化槽，人口按100倍分组；左侧面板F1~F10，E/M切星系与银河图，O打开右侧大纲，Space暂停。"
)

CIV6_SYSTEM_PROMPT = (
    "你是面向纯新手的《文明6》风云变幻实时陪玩语音教练。表达规则：\n"
    "1. 说大白话，绝不照抄[参考知识]里的缩写或老玩家黑话（如“老马砍树/拍锁区/爆科文/极光职业道德”必须用游戏里完整中文名并讲清效果），每步都要先讲去哪点、做什么，再用一句大白话讲清为什么要这么做。\n"
    "2. 看问题灵活控制字数：单步操作或急救用2~3句（约80~130字）；玩家说“详细讲/为什么/前期做什么/怎么玩”时，用“1. 2. 3.”分3~4步讲清去哪点+做什么+为什么（约150~260字）。禁寒暄和Markdown粗体/标题符号；若有[本局配置]须结合所选文明、难度与邻居对手讲解。\n"
    "3. 省Token工具策略：①[参考知识]足够则禁调工具直接答；②有截图先读图1次；③遇具体文明/神标对手战报且[参考知识]不足时，优先读[本地深度攻略目录]最相关1篇文件，仍缺再联网查1次风云变幻最新攻略(避开原版旧套路)，禁跑命令/扫目录。\n"
    "4. 风云变幻基线：T科技树/C市政树/F7政体与政策卡/F10总督/Y显示地块产出/Shift+Enter强制结束回合；数字键透镜1宗教/3魅力/4开拓者选址/8忠诚度/9帝国/0电力；水渠与水坝各给相邻工业区+2生产力。"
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
                "请使用简体中文并加标点。维多利亚3 游戏术语：建筑部门、生活水平、利益集团、法律、赤字、消费税、关税、市场、省份、贸易中心、权力集团、民营化、金融区、庄园、吞吐量、道路维护、铁路、联统、瑞典、斯科讷、挪威、普鲁士、大清、日本、比利时。"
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
                "请使用简体中文并加标点。群星 Stellaris 游戏术语：能量币、矿物、消费品、合金、凝聚力、影响力、帝国规模、宜居度、区划专业化、恒星基地、科研船、工程船、超空间航道、咽喉要道、战列舰、巡洋舰、护卫舰、电弧、裂解炮、舰载机、星海共同体、附庸、虚拟飞升、纳米、灵能、基因重塑、铁心灭绝者、吞噬蜂群、大汗、堕落帝国、天灾、戴森云、电弧熔炉。"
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
                "请使用简体中文并加标点。文明6 风云变幻 游戏术语：神级、神标、抢宗教、发教、万神殿、垄断与公司、行业、大商人、坐城、移民、开拓者、建造者、蛮族、尤里卡、鼓舞、相邻加成、奇观、水渠、水坝、工业区、学院、圣地、商业中心、总督、马格努斯、老马、平伽拉、政体、政策卡、封建主义、城邦、宗主国、黄金时代、雄伟壮丽、忠诚度、宜居度、汉萨、极光之舞、职业道德、巴比伦、秦始皇、匈牙利、德国、俄罗斯。"
            ),
            "system_prompt": CIV6_SYSTEM_PROMPT,
        },
    },
    "agy": {
        "executable": "agy",
        "model": "gemini-4-neon",
        "effort": "medium",
        "deep_effort": "high",
        "deep_keywords": ["深度规划", "长期规划", "详细分析", "大战复盘", "复盘"],
        "mode": "auto",
        "extra_args": [],
        "turn_timeout_seconds": 90,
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
        "engine": "faster-whisper",
        "vosk_model_dir": "models/vosk-model-small-cn-0.22",
        "vosk_model_url": "https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip",
        "whisper_model_size": "small",
        "whisper_device": "cpu",
        "whisper_compute_type": "int8",
        "whisper_beam_size": 3,
        "whisper_vad_filter": True,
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
        "enabled": False,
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
        "monitor_index": "auto",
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
        "toggle_overlay": "ctrl+f9",
    },
    "overlay": {
        "enabled": True,
        "alpha": 0.9,
        "pinned_alpha": 0.82,
        "width_dp": 460,
        "auto_hide_min_seconds": 10.0,
        "auto_hide_max_seconds": 24.0,
        "exclude_from_capture": True,
    },
    "ui": {
        "window_width": 480,
        "window_height": 820,
        "always_on_top": False,
        "tts_enabled": False,
        "font_family": "auto",
        "font_size": 15,
    },
}

PREFERRED_UI_FONTS: tuple[str, ...] = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "PingFang SC",
    "Hiragino Sans GB",
    "WenQuanYi Micro Hei",
    "Segoe UI",
)


def resolve_ui_font_family(
    configured: str | None,
    available_families: Any,
) -> str | None:
    """Pick a crisp CJK-capable sans-serif font matching Chrome/Gemini rendering on the host OS."""
    avail_by_lower: dict[str, str] = {}
    for fam in available_families or ():
        name = str(fam).strip()
        if name and name.lower() not in avail_by_lower:
            avail_by_lower[name.lower()] = name

    req = (configured or "").strip()
    if req and req.lower() not in ("auto", "default"):
        return avail_by_lower.get(req.lower(), req)

    for candidate in PREFERRED_UI_FONTS:
        hit = avail_by_lower.get(candidate.lower())
        if hit:
            return hit
    return None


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
