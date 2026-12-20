"""Secondary-screen dark desktop UI for Multi-Game Strategy Voice Assistant (Vic3 / Stellaris / Civ6)."""

from __future__ import annotations

import queue
import threading
import tkinter.font as tkfont
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import customtkinter as ctk
from PIL import Image

from .agy_client import AgyClientError, AgyStreamClient, MockAgyClient
from .audio_feedback import play_cue
from .config import resolve_path, resolve_ui_font_family
from .game_profiles import (
    MODEL_PRESETS,
    GameProfile,
    build_game_profiles,
    format_model_short_name,
    load_last_active_game,
    load_saved_input_device,
    load_saved_model_selection,
    load_saved_monitor_index,
    load_saved_overlay_anchor,
    load_saved_overlay_enabled,
    match_model_preset_label,
    save_input_device,
    save_last_active_game,
    save_model_selection,
    save_monitor_index,
    save_overlay_anchor,
    save_overlay_enabled,
)
from .history_store import HistoryStore, extract_campaign_setup_candidate
from .hotkeys import GlobalHotkeyManager, format_hotkey_label
from .knowledge_router import KnowledgeRouter
from .overlay_tray import InGameOverlayTray
from .screen_capture import ScreenCapturer
from .voice_engine import AudioInputDevice, VoiceListener, list_input_devices

_MIC_AUTO_LABEL = "自动(系统默认)"
_MIC_NONE_LABEL = "未检测到麦克风"


class Vic3AssistantApp(ctk.CTk):
    """Compact secondary-monitor companion window supporting Victoria 3, Stellaris, and Civilization VI."""

    def __init__(
        self,
        cfg: dict[str, Any],
        mock_mode: bool = False,
        initial_game: str | None = None,
    ) -> None:
        super().__init__()
        self.cfg = cfg
        self.mock_mode = mock_mode
        ui_cfg = cfg["ui"]
        voice_cfg = cfg["voice"]
        shot_cfg = cfg["screenshot"]
        hist_cfg = cfg.get("history", {})
        hk_cfg = cfg["hotkeys"]
        overlay_cfg = cfg.get("overlay", {})

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        # Multi-game profiles
        self.profiles: dict[str, GameProfile] = build_game_profiles(cfg)
        self._label_to_game_id: dict[str, str] = {
            p.short_label: gid for gid, p in self.profiles.items()
        }
        self._history_root = resolve_path(str(hist_cfg.get("save_dir", "history")))
        default_gid = str(cfg.get("active_game", "vic3"))
        if initial_game and initial_game in self.profiles:
            active_gid = initial_game
        else:
            active_gid = load_last_active_game(
                self._history_root,
                list(self.profiles.keys()),
                default_gid,
            )
        self.current_profile: GameProfile = self.profiles[active_gid]

        agy_cfg = cfg["agy"]
        default_model = str(agy_cfg.get("model", "gemini-4-neon"))
        default_effort = str(agy_cfg.get("effort", "medium"))
        default_deep_effort = str(agy_cfg.get("deep_effort", "high"))
        self._active_model, self._active_effort, self._active_deep_effort = (
            load_saved_model_selection(
                self._history_root,
                default_model,
                default_effort,
                default_deep_effort,
            )
        )
        self._model_label_to_spec: dict[str, tuple[str, str, str]] = {
            label: (m, e, de) for label, m, e, de in MODEL_PRESETS
        }

        self._update_window_title()
        w = int(ui_cfg.get("window_width", 480))
        h = int(ui_cfg.get("window_height", 820))
        self.geometry(f"{w}x{h}")
        self.minsize(420, 640)
        self._always_on_top = bool(ui_cfg.get("always_on_top", False))
        self.attributes("-topmost", self._always_on_top)

        try:
            avail_fonts = tkfont.families(self)
        except Exception:
            avail_fonts = ()
        self._font_family: str | None = resolve_ui_font_family(
            str(ui_cfg.get("font_family", "auto")),
            avail_fonts,
        )
        self._font_size = int(ui_cfg.get("font_size", 15))
        self._beep_enabled = bool(voice_cfg.get("beep_feedback", True))
        self._cue_volume = float(voice_cfg.get("cue_volume", 0.18))
        self._rec_hk_label = format_hotkey_label(str(hk_cfg.get("toggle_record", "`")))
        self._shot_hk_label = format_hotkey_label(str(hk_cfg.get("take_screenshot", "ctrl+f10")))
        self._listen_hk_label = format_hotkey_label(str(hk_cfg.get("toggle_listen", "ctrl+f8")))
        self._overlay_hk_label = format_hotkey_label(str(hk_cfg.get("toggle_overlay", "ctrl+f9")))

        self._pending_screenshot: Path | None = None
        self._thumb_photo: ctk.CTkImage | None = None
        self._busy = False
        self._closing = False
        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._last_qa: tuple[str, str] | None = None

        # Core services scoped to current game profile
        screenshots_dir = resolve_path(str(shot_cfg.get("save_dir", "screenshots")))
        self._monitor_choice: int | str = load_saved_monitor_index(
            self._history_root,
            shot_cfg.get("monitor_index", "auto"),
        )
        shot_init_cfg = dict(shot_cfg)
        shot_init_cfg["monitor_index"] = self._monitor_choice
        self.capturer = ScreenCapturer(shot_init_cfg, screenshots_dir)
        self._monitor_label_to_choice: dict[str, int | str] = {}

        self._overlay_enabled: bool = load_saved_overlay_enabled(
            self._history_root,
            bool(overlay_cfg.get("enabled", True)),
        )
        self.overlay = InGameOverlayTray(
            self,
            cfg=overlay_cfg,
            game_id=self.current_profile.game_id,
            game_short_label=self.current_profile.short_label,
            font_family=self._font_family,
            rec_hotkey_label=self._rec_hk_label,
            toggle_hotkey_label=self._overlay_hk_label,
            get_target_monitor=lambda: self.capturer.get_target_monitor(
                app_window_center=self._get_app_window_center()
            ),
            load_anchor=lambda gid: load_saved_overlay_anchor(self._history_root, gid),
            save_anchor=lambda gid, rx, ry: save_overlay_anchor(self._history_root, gid, rx, ry),
            enabled=self._overlay_enabled,
        )

        self._restore_turns = int(hist_cfg.get("restore_turns", 3))
        self._restore_max_chars = int(hist_cfg.get("restore_max_chars", 240))
        self._ui_load_messages = int(hist_cfg.get("ui_load_messages", 50))
        self.history = HistoryStore(self.current_profile.history_dir)
        self.router = KnowledgeRouter(self.current_profile.knowledge_dir)

        profile_agy_cfg = dict(agy_cfg)
        profile_agy_cfg["system_prompt"] = self.current_profile.system_prompt
        profile_agy_cfg["knowledge_dir"] = str(self.current_profile.knowledge_dir)
        profile_agy_cfg["knowledge_path"] = str(self.current_profile.knowledge_dir)
        profile_agy_cfg["model"] = self.current_profile.model or self._active_model
        profile_agy_cfg["effort"] = self.current_profile.effort or self._active_effort
        profile_agy_cfg["deep_effort"] = self._active_deep_effort

        if mock_mode:
            self.agy: AgyStreamClient | MockAgyClient = MockAgyClient(
                router=self.router,
                system_prompt=self.current_profile.system_prompt,
                model=profile_agy_cfg["model"],
                effort=profile_agy_cfg["effort"],
                deep_effort=profile_agy_cfg["deep_effort"],
            )
        else:
            self.agy = AgyStreamClient(
                agy_cfg=profile_agy_cfg,
                screenshots_dir=screenshots_dir,
                on_log=self._on_agy_log,
                router=self.router,
                on_auto_cached=self._on_web_auto_cached,
            )

        self._mic_pref: int | str | None = load_saved_input_device(
            self._history_root,
            voice_cfg.get("input_device"),
        )
        self._mic_label_to_pref: dict[str, int | str | None] = {_MIC_AUTO_LABEL: None}
        self._active_mic: AudioInputDevice | None = None
        self._mic_checked: bool = False

        voice_init_cfg = dict(voice_cfg)
        voice_init_cfg["input_device"] = self._mic_pref
        if self.current_profile.whisper_initial_prompt:
            voice_init_cfg["whisper_initial_prompt"] = self.current_profile.whisper_initial_prompt

        self._stop_cue_played = False
        model_dir = resolve_path(str(voice_cfg.get("vosk_model_dir", "models/vosk-model-small-cn-0.22")))
        self.voice = VoiceListener(
            voice_cfg=voice_init_cfg,
            model_dir=model_dir,
            on_start_record=self._on_voice_start,
            on_stop_record=self._on_voice_stop,
            on_screenshot=self._on_voice_screenshot,
            on_partial_text=self._on_voice_partial,
            on_level=self._on_mic_level,
            on_status=self._on_status_message,
            on_cancel_record=self._on_voice_cancel,
            on_transcribing=self._on_voice_transcribing,
            on_mic_state=self._on_mic_state,
        )

        self.hotkeys = GlobalHotkeyManager(
            hotkeys_cfg=hk_cfg,
            on_toggle_record=lambda: self._enqueue_ui(self._on_global_toggle_record),
            on_screenshot=lambda: self._enqueue_ui(self.take_screenshot),
            on_toggle_listen=lambda: self._enqueue_ui(self.toggle_listen),
            on_toggle_overlay=lambda: self._enqueue_ui(self.toggle_overlay_visibility),
            on_status=self._on_status_message,
        )

        self._build_layout()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Restore active game's previous campaign history and inject compact summary into Helium
        self._restore_active_session_ui()

        # Start main-thread UI queue pump and defer background listeners until mainloop starts
        self.after(30, self._drain_ui_queue)
        self.after(120, self._start_background_services)

    def _font(self, size: int, weight: str = "normal") -> ctk.CTkFont:
        if self._font_family:
            return ctk.CTkFont(family=self._font_family, size=size, weight=weight)
        return ctk.CTkFont(size=size, weight=weight)

    def _model_short_name(self) -> str:
        return format_model_short_name(self._active_model)

    def _update_window_title(self) -> None:
        mock_tag = " [模拟模式]" if self.mock_mode else ""
        self.title(
            f"策略游戏语音助手 · {self.current_profile.short_label} ({self._model_short_name()}){mock_tag}"
        )

    def _enqueue_ui(self, fn: Callable[[], None]) -> None:
        if not self._closing:
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        for _ in range(60):
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass
        if not self._closing:
            self.after(30, self._drain_ui_queue)

    def _start_background_services(self) -> None:
        if self._closing:
            return
        self.voice.start()
        self.hotkeys.start()

    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(4, weight=1)

        # 0. Multi-Game Mode Selector (Victoria 3 | Stellaris | Civilization VI) + Model & Monitor switchers
        mode_bar = ctk.CTkFrame(self, corner_radius=10)
        mode_bar.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="ew")
        mode_bar.grid_columnconfigure(1, weight=3)
        mode_bar.grid_columnconfigure(3, weight=2)

        mode_labels = [p.short_label for p in self.profiles.values()]
        self.mode_selector = ctk.CTkSegmentedButton(
            mode_bar,
            values=mode_labels,
            command=self._on_game_mode_selected,
            font=self._font(13, weight="bold"),
            height=32,
        )
        self.mode_selector.set(self.current_profile.short_label)
        self.mode_selector.grid(row=0, column=0, columnspan=4, padx=8, pady=(6, 4), sticky="ew")

        ctk.CTkLabel(
            mode_bar,
            text="🧠",
            font=self._font(12, weight="bold"),
        ).grid(row=1, column=0, padx=(8, 4), pady=(0, 6))

        initial_model_label = match_model_preset_label(self._active_model, self._active_effort)
        model_values = [p[0] for p in MODEL_PRESETS]
        if initial_model_label not in model_values:
            model_values = [initial_model_label] + model_values
            self._model_label_to_spec[initial_model_label] = (
                self._active_model,
                self._active_effort,
                self._active_deep_effort,
            )
        self.model_preset_var = ctk.StringVar(value=initial_model_label)
        self.model_menu = ctk.CTkOptionMenu(
            mode_bar,
            values=model_values,
            variable=self.model_preset_var,
            command=self._on_model_preset_changed,
            width=155,
            height=26,
            dynamic_resizing=False,
            font=self._font(12),
            dropdown_font=self._font(12),
            fg_color="#1e293b",
            button_color="#334155",
            button_hover_color="#475569",
        )
        self.model_menu.grid(row=1, column=1, padx=(0, 6), pady=(0, 6), sticky="ew")

        ctk.CTkLabel(
            mode_bar,
            text="🖥️",
            font=self._font(12, weight="bold"),
        ).grid(row=1, column=2, padx=(2, 4), pady=(0, 6))

        monitor_values, initial_mon_label = self._build_monitor_options()
        self.monitor_var = ctk.StringVar(value=initial_mon_label)
        self.monitor_menu = ctk.CTkOptionMenu(
            mode_bar,
            values=monitor_values,
            variable=self.monitor_var,
            command=self._on_monitor_selected,
            width=125,
            height=26,
            dynamic_resizing=False,
            font=self._font(12),
            dropdown_font=self._font(12),
            fg_color="#1e293b",
            button_color="#334155",
            button_hover_color="#475569",
        )
        self.monitor_menu.grid(row=1, column=3, padx=(0, 8), pady=(0, 6), sticky="ew")

        # 1. Campaign / Archive restore bar
        session_bar = ctk.CTkFrame(self, corner_radius=10)
        session_bar.grid(row=1, column=0, padx=12, pady=4, sticky="ew")
        session_bar.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            session_bar,
            text="📂 存档局:",
            font=self._font(12, weight="bold"),
        ).grid(row=0, column=0, padx=(10, 6), pady=6)

        sessions = self.history.list_sessions()
        active_session = self.history.get_active_session()
        self.session_var = ctk.StringVar(value=active_session)
        self.session_menu = ctk.CTkOptionMenu(
            session_bar,
            values=sessions,
            variable=self.session_var,
            command=self._on_session_selected,
            height=28,
            font=self._font(12),
            dropdown_font=self._font(12),
        )
        self.session_menu.grid(row=0, column=1, padx=4, pady=6, sticky="ew")

        self.new_session_btn = ctk.CTkButton(
            session_bar,
            text="+ 新局",
            width=64,
            height=28,
            font=self._font(12),
            fg_color="#334155",
            hover_color="#475569",
            command=self._create_new_session_dialog,
        )
        self.new_session_btn.grid(row=0, column=2, padx=(4, 4), pady=6)

        self.save_note_btn = ctk.CTkButton(
            session_bar,
            text="⭐ 存攻略",
            width=74,
            height=28,
            font=self._font(12),
            fg_color="#0f766e",
            hover_color="#115e59",
            command=self.save_last_qa_to_knowledge,
        )
        self.save_note_btn.grid(row=0, column=3, padx=(2, 8), pady=6)

        # Compact persistent match setup row (country/faction, opponents, difficulty)
        self.setup_label = ctk.CTkLabel(
            session_bar,
            text="🎯 本局配置: 未设定（直接语音说“这局选XX，对手有YY”或点右侧设置）",
            font=self._font(12),
            text_color="#cbd5e1",
            anchor="w",
            wraplength=340,
            justify="left",
        )
        self.setup_label.grid(row=1, column=0, columnspan=3, padx=(10, 4), pady=(0, 6), sticky="ew")

        self.edit_setup_btn = ctk.CTkButton(
            session_bar,
            text="🎯 配置",
            width=74,
            height=24,
            fg_color="#334155",
            hover_color="#475569",
            font=self._font(12),
            command=self._edit_campaign_setup_dialog,
        )
        self.edit_setup_btn.grid(row=1, column=3, padx=(2, 8), pady=(0, 6))

        # 2. Top status card
        top = ctk.CTkFrame(self, corner_radius=12)
        top.grid(row=2, column=0, padx=12, pady=4, sticky="ew")
        top.grid_columnconfigure(0, weight=1)

        idle_text = (
            "🟢 待机监听中 · 说「开始」或「截图」"
            if self.voice.wake_by_voice
            else f"🟢 就绪 · 按 Esc 下方 {self._rec_hk_label} 开始/结束提问"
        )
        self.status_badge = ctk.CTkLabel(
            top,
            text=idle_text,
            font=self._font(14, weight="bold"),
            text_color="#4ade80",
            anchor="w",
        )
        self.status_badge.grid(row=0, column=0, padx=12, pady=(8, 4), sticky="ew")

        self.mic_bar = ctk.CTkProgressBar(top, height=8)
        self.mic_bar.set(0.0)
        self.mic_bar.grid(row=1, column=0, padx=12, pady=(2, 4), sticky="ew")

        mic_row = ctk.CTkFrame(top, fg_color="transparent")
        mic_row.grid(row=2, column=0, padx=12, pady=(2, 4), sticky="ew")
        mic_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            mic_row,
            text="🎤",
            font=self._font(12, weight="bold"),
        ).grid(row=0, column=0, padx=(0, 4))

        initial_mics, _mic_err = list_input_devices(force_reinit=False)
        mic_values, initial_mic_label = self._build_mic_options(initial_mics)
        self.mic_var = ctk.StringVar(value=initial_mic_label)
        self.mic_menu = ctk.CTkOptionMenu(
            mic_row,
            values=mic_values,
            variable=self.mic_var,
            command=self._on_mic_selected,
            height=26,
            dynamic_resizing=False,
            font=self._font(12),
            dropdown_font=self._font(12),
            fg_color="#1e293b",
            button_color="#334155",
            button_hover_color="#475569",
        )
        self.mic_menu.grid(row=0, column=1, padx=(0, 6), sticky="ew")

        self.mic_detect_btn = ctk.CTkButton(
            mic_row,
            text="🔄 检测",
            width=72,
            height=26,
            font=self._font(12),
            fg_color="#0f766e",
            hover_color="#115e59",
            command=self.redetect_microphones,
        )
        self.mic_detect_btn.grid(row=0, column=2)

        self.live_hint = ctk.CTkLabel(
            top,
            text=f"【{self.current_profile.short_label}】已加载 {len(self.router.cards)} 张本地攻略卡，正在检测麦克风并启动离线语音...",
            font=self._font(12),
            text_color="#94a3b8",
            anchor="w",
            wraplength=430,
            justify="left",
        )
        self.live_hint.grid(row=3, column=0, padx=12, pady=(0, 8), sticky="ew")

        # 3. Pending screenshot preview strip (hidden until a screenshot is taken)
        self.shot_frame = ctk.CTkFrame(self, corner_radius=10, fg_color="#1e293b")
        self.shot_frame.grid(row=3, column=0, padx=12, pady=4, sticky="ew")
        self.shot_frame.grid_columnconfigure(1, weight=1)

        self.shot_thumb_label = ctk.CTkLabel(self.shot_frame, text="", width=128, height=72)
        self.shot_thumb_label.grid(row=0, column=0, padx=8, pady=8)

        self.shot_info_label = ctk.CTkLabel(
            self.shot_frame,
            text="未截取主屏",
            font=self._font(12),
            anchor="w",
            justify="left",
        )
        self.shot_info_label.grid(row=0, column=1, padx=6, pady=8, sticky="ew")

        self.clear_shot_btn = ctk.CTkButton(
            self.shot_frame,
            text="清除",
            width=54,
            height=28,
            font=self._font(12),
            fg_color="#475569",
            hover_color="#64748b",
            command=self.clear_screenshot,
        )
        self.clear_shot_btn.grid(row=0, column=2, padx=8, pady=8)
        self.shot_frame.grid_remove()

        # 4. Conversation panel (Gemini dark-mode styling + crisp CJK sans-serif + char wrapping)
        self.chat_box = ctk.CTkTextbox(
            self,
            corner_radius=12,
            font=self._font(self._font_size),
            fg_color="#131314",
            text_color="#e3e3e3",
            border_width=1,
            border_color="#2d2f31",
            wrap="char",
        )
        self.chat_box.grid(row=4, column=0, padx=12, pady=6, sticky="nsew")
        try:
            self.chat_box._textbox.configure(
                spacing1=3,
                spacing2=7,
                spacing3=5,
                padx=14,
                pady=12,
            )
            self.chat_box.tag_config("user_hdr", foreground="#9aa0a6")
            self.chat_box.tag_config("user_body", foreground="#f8fafc")
            self.chat_box.tag_config("ai_hdr", foreground="#8ab4f8")
            self.chat_box.tag_config("ai_body", foreground="#e3e3e3")
            self.chat_box.tag_config("sys_msg", foreground="#9aa0a6")
            self.chat_box.tag_config("err_msg", foreground="#f28b82")
        except Exception:
            pass
        self.chat_box.configure(state="disabled")

        # 5. Action buttons + overlay/topmost toggles + text input
        controls = ctk.CTkFrame(self, corner_radius=12)
        controls.grid(row=5, column=0, padx=12, pady=(4, 12), sticky="ew")
        controls.grid_columnconfigure((0, 1, 2), weight=1)

        self.record_btn = ctk.CTkButton(
            controls,
            text=f"🎙️ 录音 ({self._rec_hk_label})",
            font=self._font(13),
            command=self.toggle_record,
        )
        self.record_btn.grid(row=0, column=0, padx=(8, 4), pady=(8, 4), sticky="ew")

        self.shot_btn = ctk.CTkButton(
            controls,
            text=f"📸 截主屏 ({self._shot_hk_label})",
            font=self._font(13),
            fg_color="#0f766e",
            hover_color="#115e59",
            command=self.take_screenshot,
        )
        self.shot_btn.grid(row=0, column=1, padx=4, pady=(8, 4), sticky="ew")

        self.listen_btn = ctk.CTkButton(
            controls,
            text=f"⏸️ 暂停 ({self._listen_hk_label})",
            font=self._font(13),
            fg_color="#475569",
            hover_color="#64748b",
            command=self.toggle_listen,
        )
        self.listen_btn.grid(row=0, column=2, padx=(4, 8), pady=(8, 4), sticky="ew")

        opts_row = ctk.CTkFrame(controls, fg_color="transparent")
        opts_row.grid(row=1, column=0, columnspan=3, padx=8, pady=4, sticky="ew")
        opts_row.grid_columnconfigure((0, 1), weight=1)

        self.overlay_btn = ctk.CTkButton(
            opts_row,
            text=(
                f"🪟 游戏内浮窗: 开 ({self._overlay_hk_label})"
                if self._overlay_enabled
                else "🪟 游戏内浮窗: 关"
            ),
            font=self._font(12),
            fg_color="#0f766e" if self._overlay_enabled else "#334155",
            hover_color="#115e59" if self._overlay_enabled else "#475569",
            command=self.toggle_overlay_enabled,
        )
        self.overlay_btn.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        self.topmost_btn = ctk.CTkButton(
            opts_row,
            text="📌 副屏置顶: 开" if self._always_on_top else "📌 副屏置顶: 关",
            font=self._font(12),
            fg_color="#334155",
            hover_color="#475569",
            command=self.toggle_topmost,
        )
        self.topmost_btn.grid(row=0, column=1, padx=(4, 0), sticky="ew")

        input_row = ctk.CTkFrame(controls, fg_color="transparent")
        input_row.grid(row=2, column=0, columnspan=3, padx=8, pady=(4, 8), sticky="ew")
        input_row.grid_columnconfigure(0, weight=1)

        self.entry = ctk.CTkEntry(
            input_row,
            font=self._font(13),
            placeholder_text="打字提问或 Ctrl+V 贴图（回车发送）...",
        )
        self.entry.grid(row=0, column=0, padx=(0, 4), sticky="ew")
        self.entry.bind("<Return>", lambda _e: self._submit_text_entry())

        # Bind Ctrl+V / Cmd+V / <<Paste>> on entry, inner tk.Entry, and window so pasting images works anywhere
        inner_entry = getattr(self.entry, "_entry", None)
        for widget in (self, self.entry, inner_entry):
            if widget is None:
                continue
            for seq in ("<Control-v>", "<Control-V>", "<Command-v>", "<Command-V>", "<<Paste>>"):
                try:
                    widget.bind(seq, self._on_ctrl_v)
                except Exception:
                    pass

        self.paste_btn = ctk.CTkButton(
            input_row,
            text="📋",
            width=34,
            font=self._font(13),
            fg_color="#0f766e",
            hover_color="#115e59",
            command=lambda: self.paste_image_from_clipboard(show_empty_hint=True),
        )
        self.paste_btn.grid(row=0, column=1, padx=(0, 4))

        self.send_btn = ctk.CTkButton(
            input_row,
            text="发送",
            width=56,
            font=self._font(13),
            command=self._submit_text_entry,
        )
        self.send_btn.grid(row=0, column=2, padx=(0, 4))

        self.reset_btn = ctk.CTkButton(
            input_row,
            text="🔄 重置",
            width=72,
            font=self._font(12),
            fg_color="#334155",
            hover_color="#475569",
            command=self.reset_conversation,
        )
        self.reset_btn.grid(row=0, column=3)

    # ---- Multi-Game Mode & Model Switching ----

    def _on_model_preset_changed(self, selected_label: str) -> None:
        spec = self._model_label_to_spec.get(selected_label)
        if not spec:
            return
        model_id, effort, deep_effort = spec
        if (
            model_id == self._active_model
            and effort == self._active_effort
            and deep_effort == self._active_deep_effort
        ):
            return
        if self._busy:
            self.model_preset_var.set(
                match_model_preset_label(self._active_model, self._active_effort)
            )
            self.live_hint.configure(text="当前正在等待回复，请稍候再切换模型。")
            return

        self._active_model = model_id
        self._active_effort = effort
        self._active_deep_effort = deep_effort
        save_model_selection(self._history_root, model_id, effort, deep_effort)
        self._update_window_title()

        restore_ctx = self.history.build_restore_context(
            max_turns=self._restore_turns,
            max_chars=self._restore_max_chars,
        )
        self.agy.set_model_effort(
            model_id,
            effort,
            deep_effort=deep_effort,
            history_context=restore_ctx,
        )
        self._append_system(
            f"已切换 AI 模型为：{selected_label}（{model_id} · effort={effort}，深度复盘={deep_effort}）。"
        )
        self.live_hint.configure(text=f"当前模型：{selected_label}")

    def _on_game_mode_selected(self, selected_label: str) -> None:
        target_gid = self._label_to_game_id.get(selected_label)
        if not target_gid or target_gid == self.current_profile.game_id:
            return
        if self._busy:
            self.mode_selector.set(self.current_profile.short_label)
            self.live_hint.configure(text="当前正在等待回复，请稍候再切换游戏模式。")
            return
        self.switch_game_mode(target_gid)

    def switch_game_mode(self, game_id: str) -> None:
        """Switch active game mode, AI system prompt, local knowledge base, and campaign archive."""
        if game_id not in self.profiles:
            return
        self.clear_screenshot()

        self.current_profile = self.profiles[game_id]
        save_last_active_game(self._history_root, game_id)
        self._update_window_title()
        self.overlay.hide()
        self.overlay.set_game_profile(self.current_profile.game_id, self.current_profile.short_label)

        self.router = KnowledgeRouter(self.current_profile.knowledge_dir)
        self.history = HistoryStore(self.current_profile.history_dir)

        sessions = self.history.list_sessions()
        active_session = self.history.get_active_session()
        self.session_menu.configure(values=sessions)
        self.session_var.set(active_session)

        restore_ctx = self.history.build_restore_context(
            max_turns=self._restore_turns,
            max_chars=self._restore_max_chars,
        )
        saved_setup = self.history.get_campaign_setup()
        self.agy.switch_profile(
            system_prompt=self.current_profile.system_prompt,
            router=self.router,
            knowledge_dir=self.current_profile.knowledge_dir,
            history_context=restore_ctx,
            campaign_setup=saved_setup or None,
            model=self.current_profile.model or self._active_model,
            effort=self.current_profile.effort or self._active_effort,
            deep_effort=self._active_deep_effort,
        )
        if self.current_profile.whisper_initial_prompt:
            self.voice.set_whisper_prompt(self.current_profile.whisper_initial_prompt)

        self._restore_active_session_ui(inject_history=False)
        deep_cnt = len(self.router.list_deep_guides())
        self.live_hint.configure(
            text=f"已切换至【{self.current_profile.display_name}】· {len(self.router.cards)} 张速查卡 + {deep_cnt} 篇深度战报"
        )

    def _refresh_setup_label(self, setup_text: str) -> None:
        if setup_text:
            short = setup_text if len(setup_text) <= 44 else setup_text[:43] + "…"
            self.setup_label.configure(text=f"🎯 本局配置: {short}", text_color="#fde68a")
        else:
            self.setup_label.configure(
                text="🎯 本局配置: 未设定（语音说“这局选XX，对手有YY”自动记录）",
                text_color="#94a3b8",
            )

    def _edit_campaign_setup_dialog(self) -> None:
        if self._busy:
            return
        cur = self.history.get_campaign_setup()
        hint = f"当前：{cur}\n" if cur else ""
        dialog = ctk.CTkInputDialog(
            text=f"{hint}输入【{self.current_profile.short_label}】本局配置（{self.current_profile.example_session_hint}，留空清空）：",
            title="设置本局国家/对手配置",
        )
        raw = dialog.get_input()
        if raw is None:
            return
        saved = self.history.set_campaign_setup(raw.strip())
        self.agy.set_campaign_setup(saved or None)
        self._refresh_setup_label(saved)
        if saved:
            self._append_system(f"已更新本局配置：{saved}（后续回答将重点围绕该配置与本地战报分析）")
        else:
            self._append_system("已清空本局配置。")

    # ---- Session Archive & Restore ----

    def _clear_chat_box(self) -> None:
        self.chat_box.configure(state="normal")
        self.chat_box.delete("1.0", "end")
        self.chat_box.configure(state="disabled")

    def _restore_active_session_ui(self, inject_history: bool = True) -> None:
        self._clear_chat_box()
        active = self.history.get_active_session()
        messages = self.history.load_messages(limit=self._ui_load_messages)
        saved_setup = self.history.get_campaign_setup()
        self._refresh_setup_label(saved_setup)
        self._last_qa = self.history.get_last_turn()
        if self._last_qa:
            self.overlay.set_last_qa(self._last_qa[0], self._last_qa[1])
        else:
            self.overlay.set_last_qa("", "")
        deep_cnt = len(self.router.list_deep_guides())

        if messages:
            setup_note = f"｜配置：{saved_setup}" if saved_setup else ""
            self._append_system(
                f"【{self.current_profile.display_name}】已复原存档局「{active}」最近 {len(messages)} 条对话（{len(self.router.cards)} 张速查卡 + {deep_cnt} 篇深度战报{setup_note}）。"
            )
            for msg in messages:
                ts = str(msg.get("timestamp", ""))[-8:] or "--:--:--"
                role = msg.get("role")
                text = str(msg.get("text", ""))
                shot = msg.get("screenshot")
                if role == "user":
                    shot_tag = f" [附截图: {Path(shot).name}]" if shot else ""
                    self._insert_chat(f"[{ts} 你]{shot_tag}\n", tag="user_hdr")
                    self._insert_chat(f"{text}\n\n", tag="user_body")
                elif role == "assistant":
                    self._insert_chat(f"[AI · {self.current_profile.short_label}]\n", tag="ai_hdr")
                    self._insert_chat(f"{text}\n\n", tag="ai_body")
        else:
            if self.voice.wake_by_voice:
                guide_line = "• 说「开始」说话，说「结束」发给 AI；说「截图」拍主屏"
            else:
                guide_line = f"• 按键盘左上角 Esc 下方 {self._rec_hk_label} 开始说话，再按一次（或说「结束」）发送"
            self._append_system(
                f"【{self.current_profile.display_name}】存档局「{active}」已就绪（当前模型：{self._model_short_name()} {self._active_effort}｜{len(self.router.cards)} 张速查卡 + {deep_cnt} 篇深度战报）。\n"
                f"{guide_line}\n"
                f"• 开局先说「这局选XX，对手有YY」会自动锁定本局配置；录音中说「截图」或按 {self._shot_hk_label} 拍主屏"
            )

        if inject_history:
            restore_ctx = self.history.build_restore_context(
                max_turns=self._restore_turns,
                max_chars=self._restore_max_chars,
            )
            self.agy.set_initial_history_context(restore_ctx)
            self.agy.set_campaign_setup(saved_setup or None)

    def _on_session_selected(self, session_name: str) -> None:
        if self._busy:
            self.session_var.set(self.history.get_active_session())
            return
        self.history.switch_session(session_name)
        self.clear_screenshot()
        self._restore_active_session_ui()

    def _create_new_session_dialog(self) -> None:
        if self._busy:
            return
        dialog = ctk.CTkInputDialog(
            text=f"输入【{self.current_profile.short_label}】新存档局名称（{self.current_profile.example_session_hint}）：",
            title="新建存档局",
        )
        name = dialog.get_input()
        if not name or not name.strip():
            return
        created = self.history.create_session(name.strip(), switch=True)
        self.session_menu.configure(values=self.history.list_sessions())
        self.session_var.set(created)
        self.clear_screenshot()
        self._restore_active_session_ui()

    def save_last_qa_to_knowledge(self) -> None:
        if not self._last_qa:
            self.live_hint.configure(text="当前还没有可保存的问答记录。")
            return
        q, a = self._last_qa
        title = q.strip()[:24] or "自定义攻略"
        keywords = [w for w in (title[:8],) if w]
        content = f"问：{q.strip()}\n答：{a.strip()}"
        try:
            saved_path = self.router.save_note(title=title, keywords=keywords, content=content)
            self._append_system(
                f"已缓存到【{self.current_profile.short_label}】本地攻略库：{saved_path.name}（下次提问优先本地命中，节省 Token）"
            )
            self.live_hint.configure(
                text=f"【{self.current_profile.short_label}】攻略库已更新（共 {len(self.router.cards)} 张卡）"
            )
        except Exception as exc:
            self._append_system(f"保存攻略失败：{exc}")

    # ---- UI text & status helpers ----

    def _insert_chat(self, text: str, tag: str | None = None) -> None:
        self.chat_box.configure(state="normal")
        if tag:
            self.chat_box.insert("end", text, tag)
        else:
            self.chat_box.insert("end", text)
        self.chat_box.see("end")
        self.chat_box.configure(state="disabled")

    def _append_system(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._insert_chat(f"[{ts} 系统] {msg}\n\n", tag="sys_msg")

    def _set_status_badge(self, text: str, color: str) -> None:
        self.status_badge.configure(text=text, text_color=color)

    def _restore_idle_badge(self) -> None:
        if self.voice.paused:
            self._set_status_badge("⚪ 语音功能已暂停", "#94a3b8")
        elif self._mic_checked and self._active_mic is None:
            self._set_status_badge("⚠️ 未检测到可用麦克风 · 请插好设备后点「🔄 检测」", "#fbbf24")
        elif self.voice.wake_by_voice:
            self._set_status_badge("🟢 待机监听中 · 说「开始」或「截图」", "#4ade80")
        else:
            self._set_status_badge(f"🟢 就绪 · 按 Esc 下方 {self._rec_hk_label} 开始/结束提问", "#4ade80")

    # ---- Callbacks from background threads -> main thread via Queue ----

    def _on_mic_level(self, level: float) -> None:
        self._enqueue_ui(lambda lv=level: (self.mic_bar.set(lv), self.overlay.update_mic_level(lv)))

    def _on_mic_state(
        self,
        active_dev: AudioInputDevice | None,
        devices: list[AudioInputDevice],
        status_msg: str,
    ) -> None:
        self._enqueue_ui(lambda a=active_dev, ds=list(devices), m=status_msg: self._ui_update_mic_state(a, ds, m))

    def _on_status_message(self, msg: str) -> None:
        self._enqueue_ui(lambda m=msg: self.live_hint.configure(text=m))

    def _on_agy_log(self, msg: str) -> None:
        if "stderr" in msg or "usage" in msg or "warn" in msg:
            self._enqueue_ui(lambda m=msg[:120]: self.live_hint.configure(text=m))

    def _on_voice_partial(self, partial: str) -> None:
        self._enqueue_ui(lambda p=partial: self.live_hint.configure(text=f"正在听：{p}"))

    def _on_voice_start(self) -> None:
        self._stop_cue_played = False
        play_cue("start", self._beep_enabled, volume=self._cue_volume)
        self._enqueue_ui(self._ui_recording_started)

    def _on_voice_transcribing(self) -> None:
        self._stop_cue_played = True
        play_cue("stop", self._beep_enabled, volume=self._cue_volume)
        self._enqueue_ui(self._ui_transcribing)

    def _on_voice_stop(self, transcript: str) -> None:
        if not self._stop_cue_played:
            play_cue("stop", self._beep_enabled, volume=self._cue_volume)
        self._stop_cue_played = False
        self._enqueue_ui(lambda t=transcript: self._ui_recording_stopped(t))

    def _on_voice_cancel(self) -> None:
        self._stop_cue_played = False
        self._enqueue_ui(self._ui_recording_cancelled)

    def _on_voice_screenshot(self) -> None:
        self._enqueue_ui(self.take_screenshot)

    # ---- Main-thread UI state transitions ----

    def _build_mic_options(self, devices: list[AudioInputDevice]) -> tuple[list[str], str]:
        if not devices:
            self._mic_label_to_pref = {_MIC_NONE_LABEL: None}
            return [_MIC_NONE_LABEL], _MIC_NONE_LABEL

        self._mic_label_to_pref = {_MIC_AUTO_LABEL: None}
        values = [_MIC_AUTO_LABEL]
        selected_label = _MIC_AUTO_LABEL

        pref = self._mic_pref
        pref_norm = pref.strip().lower() if isinstance(pref, str) else ""

        for dev in devices:
            self._mic_label_to_pref[dev.label] = dev.name
            values.append(dev.label)
            if isinstance(pref, int) and not isinstance(pref, bool) and dev.index == pref:
                selected_label = dev.label
            elif pref_norm and pref_norm != "auto":
                d_norm = dev.name.strip().lower()
                if d_norm == pref_norm or (len(pref_norm) >= 6 and (pref_norm in d_norm or d_norm in pref_norm)):
                    selected_label = dev.label

        return values, selected_label

    def _ui_update_mic_state(
        self,
        active_dev: AudioInputDevice | None,
        devices: list[AudioInputDevice],
        status_msg: str,
    ) -> None:
        self._mic_checked = True
        self._active_mic = active_dev
        values, selected_label = self._build_mic_options(devices)
        self.mic_menu.configure(values=values)
        self.mic_var.set(selected_label)
        if not self._busy and not self.voice.is_recording:
            self._restore_idle_badge()
        if status_msg:
            self.live_hint.configure(text=status_msg)

    def _on_mic_selected(self, selected_label: str) -> None:
        if selected_label == _MIC_NONE_LABEL:
            self.redetect_microphones()
            return
        pref = self._mic_label_to_pref.get(selected_label)
        self._mic_pref = pref
        save_input_device(self._history_root, pref)
        self.live_hint.configure(text=f"正在切换麦克风至：{selected_label}（说句话可看上方音量条）...")
        self.voice.set_input_device(pref, test_seconds=4.5)

    def redetect_microphones(self) -> None:
        self.live_hint.configure(text="正在刷新音频设备并检测麦克风（说句话可看上方音量条）...")
        self.voice.redetect_microphones(test_seconds=5.0)

    def _ui_recording_started(self) -> None:
        self._set_status_badge(f"🔴 录音中... 再按 {self._rec_hk_label} 或说「结束」发送", "#f87171")
        self.record_btn.configure(
            text=f"⏹️ 结束 ({self._rec_hk_label})",
            fg_color="#dc2626",
            hover_color="#b91c1c",
        )
        self.live_hint.configure(text="请说出你的问题（中途可说「截图」拍主屏）...")
        self.overlay.show_recording(has_screenshot=self._pending_screenshot is not None)

    def _ui_transcribing(self) -> None:
        self.record_btn.configure(
            text=f"🎙️ 录音 ({self._rec_hk_label})",
            fg_color="#1f6aa5",
            hover_color="#144870",
        )
        self.mic_bar.set(0.0)
        self._set_status_badge("🟣 正在高精度识别语音 (Whisper)...", "#c084fc")
        self.live_hint.configure(text="正在用 Whisper 高精度转写刚才的提问...")
        self.overlay.show_transcribing()

    def _ui_recording_cancelled(self) -> None:
        self.record_btn.configure(
            text=f"🎙️ 录音 ({self._rec_hk_label})",
            fg_color="#1f6aa5",
            hover_color="#144870",
        )
        self._restore_idle_badge()
        self.live_hint.configure(text="录音已取消。")
        self.overlay.show_cancelled("录音已取消")

    def _ui_recording_stopped(self, transcript: str) -> None:
        self.record_btn.configure(
            text=f"🎙️ 录音 ({self._rec_hk_label})",
            fg_color="#1f6aa5",
            hover_color="#144870",
        )
        self._restore_idle_badge()

        question = transcript.strip()
        if not question:
            self.live_hint.configure(text="没有识别到有效提问内容，已取消。")
            self.overlay.show_cancelled("未识别到提问")
            return
        self._send_to_helium(question)

    # ---- User Actions ----

    def _on_global_toggle_record(self) -> None:
        """Ignore bare `/· hotkey while the user is actively typing in our own text entry."""
        try:
            focused = self.focus_get()
            entry_widget = getattr(self.entry, "_entry", self.entry)
            if focused is not None and focused in (self.entry, entry_widget):
                return
        except Exception:
            pass
        self.toggle_record()

    def toggle_record(self) -> None:
        if self._busy:
            return
        self.voice.toggle_manual_recording()

    def _build_monitor_options(self) -> tuple[list[str], str]:
        auto_label = "自动(游戏屏)"
        self._monitor_label_to_choice = {auto_label: "auto"}
        values = [auto_label]
        selected_label = auto_label

        monitors = self.capturer.list_monitors()
        if not monitors:
            monitors = [(1, "屏1"), (2, "屏2")]

        for idx, label in monitors:
            self._monitor_label_to_choice[label] = idx
            values.append(label)
            if isinstance(self._monitor_choice, int) and self._monitor_choice == idx:
                selected_label = label

        return values, selected_label

    def _on_monitor_selected(self, selected_label: str) -> None:
        choice = self._monitor_label_to_choice.get(selected_label, "auto")
        self._monitor_choice = choice
        self.capturer.set_monitor_index(choice)
        save_monitor_index(self._history_root, choice)
        self.live_hint.configure(text=f"截屏与游戏浮窗目标已切换为：{selected_label}")
        if self.overlay.is_visible:
            self.overlay.set_game_profile(self.current_profile.game_id, self.current_profile.short_label)

    def _get_app_window_center(self) -> tuple[int, int] | None:
        try:
            self.update_idletasks()
            x = int(self.winfo_rootx())
            y = int(self.winfo_rooty())
            w = max(1, int(self.winfo_width()))
            h = max(1, int(self.winfo_height()))
            return (x + w // 2, y + h // 2)
        except Exception:
            return None

    def _attach_image_preview(self, img_path: Path, header_text: str, hint_text: str) -> None:
        self._pending_screenshot = img_path
        with Image.open(img_path) as img:
            thumb = img.copy()
        thumb.thumbnail((128, 72))
        self._thumb_photo = ctk.CTkImage(light_image=thumb, dark_image=thumb, size=thumb.size)
        self.shot_thumb_label.configure(image=self._thumb_photo, text="")
        self.shot_info_label.configure(text=header_text)
        self.shot_frame.grid()
        self.live_hint.configure(text=hint_text)

    def take_screenshot(self) -> None:
        was_overlay_hidden = False
        try:
            was_overlay_hidden = self.overlay.before_screenshot()
            try:
                shot_path = self.capturer.capture(app_window_center=self._get_app_window_center())
            finally:
                self.overlay.after_screenshot(was_overlay_hidden)
            play_cue("screenshot", self._beep_enabled, volume=self._cue_volume)
            ts = datetime.now().strftime("%H:%M:%S")
            mon_tag = self.capturer.last_captured_label or "游戏屏"
            self._attach_image_preview(
                shot_path,
                header_text=f"📸 已截取 {mon_tag} ({ts})\n将自动附带到你的下一次提问（可直接回车分析）",
                hint_text=f"截图已保存（{mon_tag}）：{shot_path.name}",
            )
            self.overlay.show_screenshot_toast("主屏" if "主屏" in mon_tag else "游戏屏")
        except Exception as exc:
            play_cue("error", self._beep_enabled, volume=self._cue_volume)
            self._append_system(f"截图失败：{exc}")

    def paste_image_from_clipboard(self, show_empty_hint: bool = False) -> bool:
        """Read an image from OS clipboard (Win+Shift+S / Copy Image / copied file) and attach it."""
        now = datetime.now().timestamp()
        last_ts = getattr(self, "_last_paste_ts", 0.0)
        if (now - last_ts) < 0.25:
            return True
        try:
            result = self.capturer.save_clipboard_image()
        except Exception as exc:
            if show_empty_hint:
                self.live_hint.configure(text=f"读取剪贴板图片失败：{exc}")
            return False

        if result is None:
            if show_empty_hint:
                self.live_hint.configure(text="剪贴板里没有图片（先用 Win+Shift+S 截图或复制图片再粘贴）。")
            return False

        self._last_paste_ts = now
        saved_path, (orig_w, orig_h) = result
        play_cue("screenshot", self._beep_enabled, volume=self._cue_volume)
        ts = datetime.now().strftime("%H:%M:%S")
        self._attach_image_preview(
            saved_path,
            header_text=f"📋 已粘贴图片 {orig_w}×{orig_h} ({ts})\n打字/语音提问，或直接按回车分析图片",
            hint_text=f"已从剪贴板贴图：{saved_path.name}（可直接回车或补充文字提问）",
        )
        return True

    def _on_ctrl_v(self, _event: Any = None) -> str | None:
        if self.paste_image_from_clipboard(show_empty_hint=False):
            return "break"
        return None

    def clear_screenshot(self) -> None:
        self._pending_screenshot = None
        self.shot_frame.grid_remove()
        self.live_hint.configure(text="已清除待发送图片。")

    def toggle_listen(self) -> None:
        new_paused = not self.voice.paused
        self.voice.set_paused(new_paused)
        if new_paused:
            self.listen_btn.configure(text=f"▶️ 恢复 ({self._listen_hk_label})")
        else:
            self.listen_btn.configure(text=f"⏸️ 暂停 ({self._listen_hk_label})")
        self._restore_idle_badge()

    def toggle_overlay_enabled(self) -> None:
        self._overlay_enabled = not self._overlay_enabled
        save_overlay_enabled(self._history_root, self._overlay_enabled)
        self.overlay.set_enabled(self._overlay_enabled)
        self.overlay_btn.configure(
            text=(
                f"🪟 游戏内浮窗: 开 ({self._overlay_hk_label})"
                if self._overlay_enabled
                else "🪟 游戏内浮窗: 关"
            ),
            fg_color="#0f766e" if self._overlay_enabled else "#334155",
            hover_color="#115e59" if self._overlay_enabled else "#475569",
        )
        if self._overlay_enabled:
            self.live_hint.configure(
                text=f"已开启游戏内下拉浮窗（需游戏无边框窗口，按 {self._overlay_hk_label} 随时呼出/收起，双击标题栏复位）。"
            )
        else:
            self.live_hint.configure(text="已关闭游戏内下拉浮窗（仅在副屏主窗口显示）。")

    def toggle_overlay_visibility(self) -> None:
        if not self._overlay_enabled:
            self.live_hint.configure(text="游戏内浮窗当前已关闭，点「🪟 游戏内浮窗」开启后再按热键呼出。")
            return
        self.overlay.toggle_visibility()

    def toggle_topmost(self) -> None:
        self._always_on_top = not self._always_on_top
        self.attributes("-topmost", self._always_on_top)
        self.topmost_btn.configure(text="📌 副屏置顶: 开" if self._always_on_top else "📌 副屏置顶: 关")

    def reset_conversation(self) -> None:
        threading.Thread(target=self.agy.reset, daemon=True).start()
        self.clear_screenshot()
        self.overlay.hide()
        self._append_system(f"已重置 {self._model_short_name()} 内存上下文（本地存档记录保留）。")

    def _submit_text_entry(self) -> None:
        if self._busy:
            return
        text = self.entry.get().strip()
        if not text:
            if self._pending_screenshot is None:
                return
            text = "请帮我看看这张截图，用大白话告诉我现在要注意什么、下一步怎么操作。"
        self.entry.delete(0, "end")
        self._send_to_helium(text)

    # ---- AI Query Pipeline ----

    def _on_web_auto_cached(self, saved_path: Path) -> None:
        self._enqueue_ui(
            lambda p=saved_path: (
                self._append_system(
                    f"💾 已将本次联网查到的最新攻略自动缓存到本地 {p.name}（下次同类提问直接本地命中，省搜索省 Token）"
                ),
                self.live_hint.configure(
                    text=f"已自动沉淀新攻略：{p.name}（本地共 {len(self.router.cards)} 张速查卡）"
                ),
            )
        )

    def _send_to_helium(self, question: str) -> None:
        model_label = self._model_short_name()
        if self._busy:
            self._append_system(f"{model_label} 正在回复上一条问题，请稍候...")
            return

        # Automatically capture campaign setup when player states country/opponents/difficulty
        detected_setup = extract_campaign_setup_candidate(question)
        if detected_setup:
            saved_setup = self.history.set_campaign_setup(detected_setup)
            self.agy.set_campaign_setup(saved_setup)
            self._refresh_setup_label(saved_setup)

        self._busy = True
        shot_to_send = self._pending_screenshot
        self._pending_screenshot = None
        self.shot_frame.grid_remove()

        ts = datetime.now().strftime("%H:%M:%S")
        shot_tag = f" [附截图: {shot_to_send.name}]" if shot_to_send else ""
        self._insert_chat(f"[{ts} 你]{shot_tag}\n", tag="user_hdr")
        self._insert_chat(f"{question}\n\n", tag="user_body")
        self._insert_chat(f"[{model_label} · {self.current_profile.short_label}]\n", tag="ai_hdr")
        self._set_status_badge(
            f"🟡 {model_label} ({self.current_profile.short_label}) 思考中...",
            "#facc15",
        )
        self.live_hint.configure(
            text=f"正在请求 Antigravity {model_label} ({self._active_effort})..."
        )
        self.overlay.show_thinking(question, model_short=model_label)

        def _worker() -> None:
            streamed_any = False

            def _on_delta(delta: str) -> None:
                nonlocal streamed_any
                streamed_any = True
                self._enqueue_ui(
                    lambda d=delta: (
                        self._insert_chat(d, tag="ai_body"),
                        self.overlay.append_reply_delta(d),
                    )
                )

            try:
                final_reply = self.agy.ask(
                    question=question,
                    screenshot_path=shot_to_send,
                    on_delta=_on_delta,
                )
                self._enqueue_ui(
                    lambda r=final_reply, s=streamed_any, q=question, sp=shot_to_send: self._on_helium_done(
                        q, r, s, sp
                    )
                )
            except (AgyClientError, Exception) as exc:
                play_cue("error", self._beep_enabled, volume=self._cue_volume)
                self._enqueue_ui(lambda e=str(exc): self._on_helium_error(e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_helium_done(
        self,
        question: str,
        reply: str,
        streamed_any: bool,
        shot_path: Path | None,
    ) -> None:
        if not streamed_any:
            self._insert_chat(reply or "（无回复内容）", tag="ai_body")
        self._insert_chat("\n\n", tag="ai_body")
        self._busy = False
        self._last_qa = (question, reply)
        self.overlay.finish_reply(question, reply, streamed_any)

        try:
            self.history.append_turn(
                question=question,
                reply=reply,
                screenshot_path=str(shot_path) if shot_path else None,
            )
        except Exception as exc:
            self.live_hint.configure(text=f"历史保存警告: {exc}")

        self._restore_idle_badge()
        self.live_hint.configure(text="回复完成，可点「⭐ 存攻略」缓存到本地，或随时继续提问。")

    def _on_helium_error(self, err_msg: str) -> None:
        self._insert_chat(f"⚠ {err_msg}\n\n", tag="err_msg")
        self._busy = False
        self.overlay.show_error(err_msg)
        self._restore_idle_badge()
        self.live_hint.configure(text="请求出错，详情见 logs/agy_raw.log。")

    def _on_close(self) -> None:
        self._closing = True
        self.overlay.destroy_tray()
        self.voice.stop()
        self.hotkeys.stop()
        self.agy.close()
        self.destroy()
