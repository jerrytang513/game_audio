"""Secondary-screen dark desktop UI for Victoria 3 Voice Assistant."""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import customtkinter as ctk
from PIL import Image

from .agy_client import AgyClientError, AgyStreamClient, MockAgyClient
from .audio_feedback import LocalTTS, play_cue
from .config import resolve_path
from .hotkeys import GlobalHotkeyManager
from .screen_capture import ScreenCapturer
from .voice_engine import VoiceListener


class Vic3AssistantApp(ctk.CTk):
    """Compact secondary-monitor companion window for Victoria 3."""

    def __init__(self, cfg: dict[str, Any], mock_mode: bool = False) -> None:
        super().__init__()
        self.cfg = cfg
        self.mock_mode = mock_mode
        ui_cfg = cfg["ui"]
        voice_cfg = cfg["voice"]
        shot_cfg = cfg["screenshot"]

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("维多利亚 3 · Helium 语音助手" + (" [模拟模式]" if mock_mode else ""))
        w = int(ui_cfg.get("window_width", 460))
        h = int(ui_cfg.get("window_height", 740))
        self.geometry(f"{w}x{h}")
        self.minsize(400, 560)
        self._always_on_top = bool(ui_cfg.get("always_on_top", False))
        self.attributes("-topmost", self._always_on_top)

        self._font_size = int(ui_cfg.get("font_size", 14))
        self._beep_enabled = bool(voice_cfg.get("beep_feedback", True))
        self._pending_screenshot: Path | None = None
        self._thumb_photo: ctk.CTkImage | None = None
        self._busy = False

        # Core services
        screenshots_dir = resolve_path(str(shot_cfg.get("save_dir", "screenshots")))
        self.capturer = ScreenCapturer(shot_cfg, screenshots_dir)
        self.tts = LocalTTS(enabled=bool(ui_cfg.get("tts_enabled", False)))

        if mock_mode:
            self.agy: AgyStreamClient | MockAgyClient = MockAgyClient()
        else:
            self.agy = AgyStreamClient(
                agy_cfg=cfg["agy"],
                screenshots_dir=screenshots_dir,
                on_log=self._on_agy_log,
            )

        model_dir = resolve_path(str(voice_cfg.get("vosk_model_dir", "models/vosk-model-small-cn-0.22")))
        self.voice = VoiceListener(
            voice_cfg=voice_cfg,
            model_dir=model_dir,
            on_start_record=self._on_voice_start,
            on_stop_record=self._on_voice_stop,
            on_screenshot=self._on_voice_screenshot,
            on_partial_text=self._on_voice_partial,
            on_level=self._on_mic_level,
            on_status=self._on_status_message,
        )

        self.hotkeys = GlobalHotkeyManager(
            hotkeys_cfg=cfg["hotkeys"],
            on_toggle_record=lambda: self.after(0, self.toggle_record),
            on_screenshot=lambda: self.after(0, self.take_screenshot),
            on_toggle_listen=lambda: self.after(0, self.toggle_listen),
            on_status=self._on_status_message,
        )

        self._build_layout()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Start background listeners
        self.voice.start()
        self.hotkeys.start()
        self._append_system(
            "已启动！把这个窗口拖到副屏即可。\n"
            "• 说「开始」说话，说「结束」发给 Helium\n"
            "• 说「截图」截取主屏（可配合提问）\n"
            "• 备用快捷键：F9 录音切换 / F10 截主屏 / F8 暂停监听"
        )

    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # 1. Top status card
        top = ctk.CTkFrame(self, corner_radius=12)
        top.grid(row=0, column=0, padx=12, pady=(12, 6), sticky="ew")
        top.grid_columnconfigure(0, weight=1)

        self.status_badge = ctk.CTkLabel(
            top,
            text="🟢 待机监听中 · 说「开始」或「截图」",
            font=ctk.CTkFont(size=15, weight="bold"),
            text_color="#4ade80",
            anchor="w",
        )
        self.status_badge.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="ew")

        self.mic_bar = ctk.CTkProgressBar(top, height=8)
        self.mic_bar.set(0.0)
        self.mic_bar.grid(row=1, column=0, padx=12, pady=(2, 4), sticky="ew")

        self.live_hint = ctk.CTkLabel(
            top,
            text="正在初始化离线语音模型...",
            font=ctk.CTkFont(size=12),
            text_color="#94a3b8",
            anchor="w",
            wraplength=410,
            justify="left",
        )
        self.live_hint.grid(row=2, column=0, padx=12, pady=(0, 10), sticky="ew")

        # 2. Pending screenshot preview strip (hidden until a screenshot is taken)
        self.shot_frame = ctk.CTkFrame(self, corner_radius=10, fg_color="#1e293b")
        self.shot_frame.grid(row=1, column=0, padx=12, pady=4, sticky="ew")
        self.shot_frame.grid_columnconfigure(1, weight=1)

        self.shot_thumb_label = ctk.CTkLabel(self.shot_frame, text="", width=128, height=72)
        self.shot_thumb_label.grid(row=0, column=0, padx=8, pady=8)

        self.shot_info_label = ctk.CTkLabel(
            self.shot_frame,
            text="未截取主屏",
            font=ctk.CTkFont(size=12),
            anchor="w",
            justify="left",
        )
        self.shot_info_label.grid(row=0, column=1, padx=6, pady=8, sticky="ew")

        self.clear_shot_btn = ctk.CTkButton(
            self.shot_frame,
            text="清除",
            width=54,
            height=28,
            fg_color="#475569",
            hover_color="#64748b",
            command=self.clear_screenshot,
        )
        self.clear_shot_btn.grid(row=0, column=2, padx=8, pady=8)
        self.shot_frame.grid_remove()

        # 3. Conversation panel
        self.chat_box = ctk.CTkTextbox(
            self,
            corner_radius=12,
            font=ctk.CTkFont(size=self._font_size),
            wrap="word",
        )
        self.chat_box.grid(row=2, column=0, padx=12, pady=6, sticky="nsew")
        self.chat_box.configure(state="disabled")

        # 4. Action buttons + text input
        controls = ctk.CTkFrame(self, corner_radius=12)
        controls.grid(row=3, column=0, padx=12, pady=(6, 12), sticky="ew")
        controls.grid_columnconfigure((0, 1, 2), weight=1)

        self.record_btn = ctk.CTkButton(
            controls,
            text="🎙️ 录音 (F9)",
            command=self.toggle_record,
        )
        self.record_btn.grid(row=0, column=0, padx=(8, 4), pady=(8, 4), sticky="ew")

        self.shot_btn = ctk.CTkButton(
            controls,
            text="📸 截主屏 (F10)",
            fg_color="#0f766e",
            hover_color="#115e59",
            command=self.take_screenshot,
        )
        self.shot_btn.grid(row=0, column=1, padx=4, pady=(8, 4), sticky="ew")

        self.listen_btn = ctk.CTkButton(
            controls,
            text="⏸️ 暂停监听 (F8)",
            fg_color="#475569",
            hover_color="#64748b",
            command=self.toggle_listen,
        )
        self.listen_btn.grid(row=0, column=2, padx=(4, 8), pady=(8, 4), sticky="ew")

        self.tts_btn = ctk.CTkButton(
            controls,
            text="🔊 播报: 开" if self.tts.enabled else "🔇 播报: 关",
            fg_color="#334155",
            hover_color="#475569",
            command=self.toggle_tts,
        )
        self.tts_btn.grid(row=1, column=0, padx=(8, 4), pady=4, sticky="ew")

        self.topmost_btn = ctk.CTkButton(
            controls,
            text="📌 置顶: 开" if self._always_on_top else "📌 置顶: 关",
            fg_color="#334155",
            hover_color="#475569",
            command=self.toggle_topmost,
        )
        self.topmost_btn.grid(row=1, column=1, padx=4, pady=4, sticky="ew")

        self.reset_btn = ctk.CTkButton(
            controls,
            text="🔄 新对话",
            fg_color="#334155",
            hover_color="#475569",
            command=self.reset_conversation,
        )
        self.reset_btn.grid(row=1, column=2, padx=(4, 8), pady=4, sticky="ew")

        input_row = ctk.CTkFrame(controls, fg_color="transparent")
        input_row.grid(row=2, column=0, columnspan=3, padx=8, pady=(4, 8), sticky="ew")
        input_row.grid_columnconfigure(0, weight=1)

        self.entry = ctk.CTkEntry(input_row, placeholder_text="也可以直接打字提问（回车发送）...")
        self.entry.grid(row=0, column=0, padx=(0, 6), sticky="ew")
        self.entry.bind("<Return>", lambda _e: self._submit_text_entry())

        self.send_btn = ctk.CTkButton(input_row, text="发送", width=68, command=self._submit_text_entry)
        self.send_btn.grid(row=0, column=1)

    # ---- UI text helpers ----

    def _insert_chat(self, text: str) -> None:
        self.chat_box.configure(state="normal")
        self.chat_box.insert("end", text)
        self.chat_box.see("end")
        self.chat_box.configure(state="disabled")

    def _append_system(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._insert_chat(f"[{ts} 系统] {msg}\n\n")

    def _set_status_badge(self, text: str, color: str) -> None:
        self.status_badge.configure(text=text, text_color=color)

    # ---- Callbacks from VoiceListener (background thread -> main thread) ----

    def _on_mic_level(self, level: float) -> None:
        self.after(0, lambda: self.mic_bar.set(level))

    def _on_status_message(self, msg: str) -> None:
        self.after(0, lambda: self.live_hint.configure(text=msg))

    def _on_agy_log(self, msg: str) -> None:
        # Keep stderr/debug logs unobtrusive in the hint bar
        if "stderr" in msg:
            self.after(0, lambda: self.live_hint.configure(text=msg[:120]))

    def _on_voice_partial(self, partial: str) -> None:
        self.after(0, lambda: self.live_hint.configure(text=f"正在听：{partial}"))

    def _on_voice_start(self) -> None:
        play_cue("start", self._beep_enabled)
        self.after(0, self._ui_recording_started)

    def _on_voice_stop(self, transcript: str) -> None:
        play_cue("stop", self._beep_enabled)
        self.after(0, lambda: self._ui_recording_stopped(transcript))

    def _on_voice_screenshot(self) -> None:
        self.after(0, self.take_screenshot)

    # ---- Main-thread UI state transitions ----

    def _ui_recording_started(self) -> None:
        self._set_status_badge("🔴 录音中... 说「结束」或按 F9 发送", "#f87171")
        self.record_btn.configure(text="⏹️ 结束 (F9)", fg_color="#dc2626", hover_color="#b91c1c")
        self.live_hint.configure(text="请说出你的问题...")

    def _ui_recording_stopped(self, transcript: str) -> None:
        self.record_btn.configure(text="🎙️ 录音 (F9)", fg_color="#1f6aa5", hover_color="#144870")
        if self.voice.paused:
            self._set_status_badge("⚪ 语音监听已暂停", "#94a3b8")
        else:
            self._set_status_badge("🟢 待机监听中 · 说「开始」或「截图」", "#4ade80")

        question = transcript.strip()
        if not question:
            self.live_hint.configure(text="没有识别到有效提问内容，已取消。")
            return
        self._send_to_helium(question)

    # ---- User Actions ----

    def toggle_record(self) -> None:
        if self._busy:
            return
        self.voice.toggle_manual_recording()

    def take_screenshot(self) -> None:
        try:
            shot_path = self.capturer.capture()
            play_cue("screenshot", self._beep_enabled)
            self._pending_screenshot = shot_path

            img = Image.open(shot_path)
            img.thumbnail((128, 72))
            self._thumb_photo = ctk.CTkImage(light_image=img, dark_image=img, size=img.size)
            self.shot_thumb_label.configure(image=self._thumb_photo, text="")
            ts = datetime.now().strftime("%H:%M:%S")
            self.shot_info_label.configure(
                text=f"📸 已截取主屏 ({ts})\n将自动附带到你的下一次提问"
            )
            self.shot_frame.grid()
            self.live_hint.configure(text=f"主屏截图已保存：{shot_path.name}")
        except Exception as exc:
            play_cue("error", self._beep_enabled)
            self._append_system(f"截图失败：{exc}")

    def clear_screenshot(self) -> None:
        self._pending_screenshot = None
        self.shot_frame.grid_remove()
        self.live_hint.configure(text="已清除待发送截图。")

    def toggle_listen(self) -> None:
        new_paused = not self.voice.paused
        self.voice.set_paused(new_paused)
        if new_paused:
            self.listen_btn.configure(text="▶️ 恢复监听 (F8)")
            self._set_status_badge("⚪ 语音监听已暂停", "#94a3b8")
        else:
            self.listen_btn.configure(text="⏸️ 暂停监听 (F8)")
            self._set_status_badge("🟢 待机监听中 · 说「开始」或「截图」", "#4ade80")

    def toggle_tts(self) -> None:
        new_state = not self.tts.enabled
        self.tts.set_enabled(new_state)
        self.tts_btn.configure(text="🔊 播报: 开" if new_state else "🔇 播报: 关")

    def toggle_topmost(self) -> None:
        self._always_on_top = not self._always_on_top
        self.attributes("-topmost", self._always_on_top)
        self.topmost_btn.configure(text="📌 置顶: 开" if self._always_on_top else "📌 置顶: 关")

    def reset_conversation(self) -> None:
        threading.Thread(target=self.agy.reset, daemon=True).start()
        self.clear_screenshot()
        self._append_system("已开启新的 Helium 对话上下文。")

    def _submit_text_entry(self) -> None:
        text = self.entry.get().strip()
        if not text or self._busy:
            return
        self.entry.delete(0, "end")
        self._send_to_helium(text)

    # ---- Helium Query Pipeline ----

    def _send_to_helium(self, question: str) -> None:
        if self._busy:
            self._append_system("Helium 正在回复上一条问题，请稍候...")
            return

        self._busy = True
        shot_to_send = self._pending_screenshot
        self._pending_screenshot = None
        self.shot_frame.grid_remove()

        ts = datetime.now().strftime("%H:%M:%S")
        shot_tag = f" [附截图: {shot_to_send.name}]" if shot_to_send else ""
        self._insert_chat(f"[{ts} 你]{shot_tag}\n{question}\n\n[Helium]\n")
        self._set_status_badge("🟡 Helium 思考中...", "#facc15")
        self.live_hint.configure(text="正在请求 Antigravity Helium...")

        def _worker() -> None:
            streamed_any = False

            def _on_delta(delta: str) -> None:
                nonlocal streamed_any
                streamed_any = True
                self.after(0, lambda d=delta: self._insert_chat(d))

            try:
                final_reply = self.agy.ask(
                    question=question,
                    screenshot_path=shot_to_send,
                    on_delta=_on_delta,
                )
                self.after(
                    0,
                    lambda: self._on_helium_done(final_reply, streamed_any),
                )
            except AgyClientError as exc:
                play_cue("error", self._beep_enabled)
                self.after(0, lambda e=str(exc): self._on_helium_error(e))
            except Exception as exc:
                play_cue("error", self._beep_enabled)
                self.after(0, lambda e=str(exc): self._on_helium_error(e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_helium_done(self, reply: str, streamed_any: bool) -> None:
        if not streamed_any:
            self._insert_chat(reply or "（无回复内容）")
        self._insert_chat("\n\n")
        self._busy = False
        if self.voice.paused:
            self._set_status_badge("⚪ 语音监听已暂停", "#94a3b8")
        else:
            self._set_status_badge("🟢 待机监听中 · 说「开始」或「截图」", "#4ade80")
        self.live_hint.configure(text="回复完成，随时说「开始」或「截图」。")
        if reply:
            self.tts.speak(reply)

    def _on_helium_error(self, err_msg: str) -> None:
        self._insert_chat(f"⚠ {err_msg}\n\n")
        self._busy = False
        self._set_status_badge("🟢 待机监听中 · 说「开始」或「截图」", "#4ade80")
        self.live_hint.configure(text="请求出错，请检查 `agy` 登录状态。")

    def _on_close(self) -> None:
        self.voice.stop()
        self.hotkeys.stop()
        self.tts.stop()
        self.agy.close()
        self.destroy()
