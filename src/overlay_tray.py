"""In-game drop-down HUD tray ("Dynamic Island + auto-retracting note") for Windows strategy games.

Designed for Victoria 3, Stellaris, and Civilization VI in Borderless Fullscreen:
- 0px hidden when idle (never triggers on top-edge mouse hover, protecting 4X edge scrolling).
- Click-through mini capsule during screenshot toast / recording / Whisper / AI thinking.
- Non-activating translucent reading card when AI streams replies, with 3 discrete height tiers,
  dynamic auto-hide countdown (paused on hover), Win32 no-focus mouse-wheel scrolling, and
  non-activating title-bar dragging persisted per game.
- One-click Pin (📌) switches the card into Steam-Notes-style full click-through transparency
  so the player can click behind it on the map; global hotkey (default Ctrl+F9) recalls/hides/unpins.
- Automatically excluded from `mss` screenshots via `WDA_EXCLUDEFROMCAPTURE` (with <19041 hide fallback).
"""

from __future__ import annotations

import time
import tkinter as tk
from typing import Any, Callable

from src.win32_overlay import (
    NoActivateMouseWheelHook,
    apply_overlay_styles,
    apply_win11_rounded_corners,
    dwm_flush,
    get_cursor_pos,
    get_monitor_dpi_scale,
    get_top_level_hwnd,
    hide_window,
    is_windows,
    set_click_through,
    set_exclude_from_capture,
    set_window_alpha,
    set_window_pos_physical,
    show_window_noactivate,
)

# Capsule & card base logical dimensions (dp, scaled by target gaming monitor DPI)
CAPSULE_WIDTH_DP = 288
CAPSULE_HEIGHT_DP = 38
CARD_WIDTH_DP_DEFAULT = 460
CARD_HEIGHT_TIERS_DP: tuple[int, int, int] = (160, 240, 310)
SLIDE_OFFSET_DP = 16
SLIDE_DURATION_S = 0.18

# Game-specific safe default top anchors: (horizontal_center_ratio, top_offset_dp)
# Keeps >= 12dp top edge-scroll corridor and clears each game's top resource bar.
DEFAULT_GAME_ANCHORS: dict[str, tuple[float, int]] = {
    "vic3": (0.50, 58),       # Clears Vic3 ~52dp top bar & right date/situation globe
    "stellaris": (0.50, 46),  # Slides cleanly below Stellaris ~40dp full-width resource bar
    "civ6": (0.50, 12),       # Fits Civ6 empty 38%-68% top gap with 12dp edge-scroll corridor
}

# Overlay lifecycle states
STATE_HIDDEN = "HIDDEN"
STATE_TOAST_SHOT = "TOAST_SHOT"
STATE_RECORDING = "RECORDING"
STATE_TRANSCRIBING = "TRANSCRIBING"
STATE_THINKING = "THINKING"
STATE_STREAMING = "STREAMING"
STATE_READING = "READING"
STATE_PINNED = "PINNED"
STATE_ERROR = "ERROR"

CAPSULE_STATES = {STATE_TOAST_SHOT, STATE_RECORDING, STATE_TRANSCRIBING, STATE_THINKING}
CARD_STATES = {STATE_STREAMING, STATE_READING, STATE_PINNED, STATE_ERROR}


def compute_auto_hide_seconds(
    reply_text: str,
    min_sec: float = 10.0,
    max_sec: float = 24.0,
) -> float:
    """Scale reading dwell time by reply length (~12s for 80 chars, ~17s for 150, ~24s for 250+)."""
    low = max(4.0, float(min_sec))
    high = max(low, float(max_sec))
    length = len((reply_text or "").strip())
    raw = 6.0 + (length / 14.0)
    return round(max(low, min(high, raw)), 2)


def choose_card_height_dp(display_lines: int, current_height_dp: int = 0) -> int:
    """Choose one of 3 discrete card height tiers so streaming never jitters per token."""
    lines = max(1, int(display_lines))
    if lines <= 4:
        tier = CARD_HEIGHT_TIERS_DP[0]
    elif lines <= 8:
        tier = CARD_HEIGHT_TIERS_DP[1]
    else:
        tier = CARD_HEIGHT_TIERS_DP[2]
    return max(int(current_height_dp), tier)


def compute_tray_geometry(
    monitor: dict[str, Any],
    game_id: str,
    width_dp: int,
    height_dp: int,
    dpi_scale: float = 1.0,
    saved_anchor: tuple[float, float] | None = None,
) -> tuple[int, int, int, int]:
    """Compute signed physical `(x, y, w, h)` on `monitor`, honoring game defaults & saved drag anchor."""
    scale = max(0.75, min(4.0, float(dpi_scale)))
    mon_left = int(monitor.get("left", 0))
    mon_top = int(monitor.get("top", 0))
    mon_w = max(320, int(monitor.get("width", 1920)))
    mon_h = max(240, int(monitor.get("height", 1080)))

    w_px = min(mon_w - 16, max(160, int(round(width_dp * scale))))
    h_px = min(mon_h - 32, max(32, int(round(height_dp * scale))))

    if saved_anchor is not None:
        rx = max(0.05, min(0.95, float(saved_anchor[0])))
        ry = max(0.0, min(0.85, float(saved_anchor[1])))
        x = mon_left + int(round(rx * mon_w)) - (w_px // 2)
        y = mon_top + int(round(ry * mon_h))
    else:
        rx, y_dp = DEFAULT_GAME_ANCHORS.get(game_id, (0.50, 52))
        x = mon_left + int(round(rx * mon_w)) - (w_px // 2)
        y = mon_top + int(round(y_dp * scale))

    min_x = mon_left + 6
    max_x = mon_left + mon_w - w_px - 6
    min_y = mon_top + 2
    max_y = mon_top + mon_h - h_px - 8
    x = max(min_x, min(max_x, x))
    y = max(min_y, min(max_y, y))
    return (x, y, w_px, h_px)


def compute_slide_start_y(
    monitor_top: int,
    target_y: int,
    dpi_scale: float = 1.0,
    slide_dp: int = SLIDE_OFFSET_DP,
) -> int:
    """Compute slide-in starting Y without ever overflowing above `monitor_top` into another display."""
    scale = max(0.75, min(4.0, float(dpi_scale)))
    offset_px = int(round(slide_dp * scale))
    return max(int(monitor_top) + 2, int(target_y) - offset_px)


def compute_relative_anchor(
    monitor: dict[str, Any],
    x: int,
    y: int,
    width_px: int,
) -> tuple[float, float]:
    """Convert dragged physical coordinates into monitor-relative `(rx, ry)` for persistence."""
    mon_left = int(monitor.get("left", 0))
    mon_top = int(monitor.get("top", 0))
    mon_w = max(1, int(monitor.get("width", 1920)))
    mon_h = max(1, int(monitor.get("height", 1080)))
    rx = ((x + width_px / 2.0) - mon_left) / mon_w
    ry = (y - mon_top) / mon_h
    rx = max(0.05, min(0.95, rx))
    ry = max(0.0, min(0.85, ry))
    return (round(rx, 4), round(ry, 4))


def _truncate_text(text: str, limit: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)] + "…"


class InGameOverlayTray:
    """Floating non-activating in-game drop-down HUD synchronized with the main assistant app."""

    def __init__(
        self,
        master: Any,
        *,
        cfg: dict[str, Any],
        game_id: str,
        game_short_label: str,
        font_family: str | None,
        rec_hotkey_label: str,
        toggle_hotkey_label: str,
        get_target_monitor: Callable[[], dict[str, int] | None],
        load_anchor: Callable[[str], tuple[float, float] | None],
        save_anchor: Callable[[str, float | None, float | None], None],
        enabled: bool = True,
    ) -> None:
        self._master = master
        self._enabled = bool(enabled)
        self._game_id = game_id
        self._game_short_label = game_short_label
        self._font_family = font_family or "Microsoft YaHei UI"
        self._rec_hk_label = rec_hotkey_label
        self._toggle_hk_label = toggle_hotkey_label
        self._get_target_monitor = get_target_monitor
        self._load_anchor = load_anchor
        self._save_anchor = save_anchor

        self._alpha = max(0.45, min(1.0, float(cfg.get("alpha", 0.90))))
        self._pinned_alpha = max(0.35, min(1.0, float(cfg.get("pinned_alpha", 0.82))))
        self._card_width_dp = max(340, min(640, int(cfg.get("width_dp", CARD_WIDTH_DP_DEFAULT))))
        self._min_hide_sec = float(cfg.get("auto_hide_min_seconds", 10.0))
        self._max_hide_sec = float(cfg.get("auto_hide_max_seconds", 24.0))
        self._want_exclude_capture = bool(cfg.get("exclude_from_capture", True))

        self.state: str = STATE_HIDDEN
        self.excluded_from_capture: bool = False

        self._win: tk.Toplevel | None = None
        self._hwnd: int = 0
        self._wheel_hook: NoActivateMouseWheelHook | None = None
        self._click_through: bool = True
        self._visible: bool = False
        self._has_screenshot_badge: bool = False
        self._last_question: str = ""
        self._last_reply: str = ""
        self._current_question: str = ""
        self._current_reply_buf: list[str] = []
        self._card_height_dp: int = CARD_HEIGHT_TIERS_DP[0]

        # Active physical rectangle & monitor cache
        self._monitor: dict[str, int] = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._dpi_scale: float = 1.0
        self._rect: tuple[int, int, int, int] = (0, 0, CAPSULE_WIDTH_DP, CAPSULE_HEIGHT_DP)

        # Scheduled Tk timers
        self._anim_after_id: str | None = None
        self._timer_after_id: str | None = None
        self._toast_after_id: str | None = None
        self._pulse_after_id: str | None = None
        self._stream_resize_ts: float = 0.0
        self._pulse_phase: int = 0

        # Auto-hide countdown tracking
        self._hide_total_s: float = 12.0
        self._hide_remaining_s: float = 12.0
        self._last_tick_ts: float = 0.0
        self._was_hovered: bool = False

        # Non-activating drag tracking
        self._dragging: bool = False
        self._drag_start_cursor: tuple[int, int] = (0, 0)
        self._drag_start_pos: tuple[int, int] = (0, 0)

        # UI widget refs (populated lazily in _ensure_window)
        self._root_frame: tk.Frame | None = None
        self._capsule_frame: tk.Frame | None = None
        self._cap_dot: tk.Label | None = None
        self._cap_text: tk.Label | None = None
        self._cap_shot_badge: tk.Label | None = None
        self._cap_hint: tk.Label | None = None
        self._cap_bar_fill: tk.Frame | None = None

        self._card_frame: tk.Frame | None = None
        self._card_header: tk.Frame | None = None
        self._card_title: tk.Label | None = None
        self._pin_btn: tk.Label | None = None
        self._close_btn: tk.Label | None = None
        self._pinned_hint: tk.Label | None = None
        self._body_text: tk.Text | None = None
        self._scroll_bar_row: tk.Frame | None = None
        self._progress_track: tk.Frame | None = None
        self._progress_fill: tk.Frame | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def is_visible(self) -> bool:
        return self._visible and self.state != STATE_HIDDEN

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            self.hide()

    def set_game_profile(self, game_id: str, short_label: str) -> None:
        self._game_id = game_id
        self._game_short_label = short_label
        if self.is_visible:
            self._reposition_for_current_mode(animate=False)

    def set_last_qa(self, question: str, reply: str) -> None:
        """Seed or clear recallable reply (e.g. from restored history archive on startup)."""
        self._last_question = (question or "").strip()
        self._last_reply = (reply or "").strip()

    # ---- Lifecycle Event Hooks Called by Main UI ----

    def show_screenshot_toast(self, mon_tag: str = "游戏屏") -> None:
        if not self._enabled:
            return
        self._has_screenshot_badge = True
        if self.state == STATE_RECORDING:
            self._update_recording_shot_badge(True)
            return
        if self.state in (STATE_TRANSCRIBING, STATE_THINKING, STATE_STREAMING):
            return
        self._cancel_all_timers()
        self.state = STATE_TOAST_SHOT
        self._show_capsule(
            dot="📸",
            dot_color="#2dd4bf",
            text=f"已截{mon_tag} · 按 {self._rec_hk_label} 提问",
            hint="",
            bar_color="#14b8a6",
            bar_ratio=1.0,
            show_shot_badge=False,
        )
        self._toast_after_id = self._after(2200, self._hide_if_state, STATE_TOAST_SHOT)

    def show_recording(self, has_screenshot: bool = False) -> None:
        if not self._enabled:
            return
        self._cancel_all_timers()
        self._has_screenshot_badge = bool(has_screenshot)
        self.state = STATE_RECORDING
        self._show_capsule(
            dot="●",
            dot_color="#f87171",
            text="正在听...",
            hint=f"{self._rec_hk_label}结束",
            bar_color="#ef4444",
            bar_ratio=0.05,
            show_shot_badge=self._has_screenshot_badge,
        )
        self._start_pulse(("#f87171", "#fca5a5"))

    def update_mic_level(self, level: float) -> None:
        if self.state != STATE_RECORDING or self._cap_bar_fill is None:
            return
        ratio = max(0.04, min(1.0, float(level) * 1.4))
        try:
            self._cap_bar_fill.place(relx=0.0, rely=0.0, relwidth=ratio, relheight=1.0)
        except Exception:
            pass

    def show_transcribing(self) -> None:
        if not self._enabled:
            return
        self._cancel_all_timers()
        self.state = STATE_TRANSCRIBING
        self._show_capsule(
            dot="●",
            dot_color="#c084fc",
            text="Whisper 识别语音中...",
            hint="",
            bar_color="#a855f7",
            bar_ratio=0.35,
            show_shot_badge=False,
        )
        self._start_pulse(("#c084fc", "#e9d5ff"))

    def show_cancelled(self, msg: str = "未识别到提问") -> None:
        if not self._enabled:
            return
        if self.state not in (STATE_RECORDING, STATE_TRANSCRIBING):
            return
        self._cancel_all_timers()
        self.state = STATE_TOAST_SHOT
        self._show_capsule(
            dot="●",
            dot_color="#94a3b8",
            text=_truncate_text(msg, 18),
            hint="",
            bar_color="#475569",
            bar_ratio=0.0,
            show_shot_badge=False,
        )
        self._toast_after_id = self._after(1200, self._hide_if_state, STATE_TOAST_SHOT)

    def show_thinking(self, question: str, model_short: str = "AI") -> None:
        if not self._enabled:
            return
        self._cancel_all_timers()
        self._current_question = question.strip()
        self._current_reply_buf = []
        self._has_screenshot_badge = False
        self.state = STATE_THINKING
        q_short = _truncate_text(question, 13)
        self._show_capsule(
            dot="●",
            dot_color="#60a5fa",
            text=f"{model_short}思考 · {q_short}",
            hint="",
            bar_color="#3b82f6",
            bar_ratio=0.60,
            show_shot_badge=False,
        )
        self._start_pulse(("#60a5fa", "#bfdbfe"))

    def append_reply_delta(self, delta: str) -> None:
        if not self._enabled or not delta:
            return
        self._current_reply_buf.append(delta)
        if self.state != STATE_STREAMING:
            self._cancel_all_timers()
            self.state = STATE_STREAMING
            self._card_height_dp = CARD_HEIGHT_TIERS_DP[0]
            self._show_card(
                title_text=f"[{self._game_short_label}] {_truncate_text(self._current_question, 18)}",
                body_text="".join(self._current_reply_buf),
                pinned=False,
                is_error=False,
                animate=True,
            )
            self._stream_resize_ts = time.monotonic()
            return

        if self._body_text is not None:
            try:
                self._body_text.configure(state="normal")
                self._body_text.insert("end", delta)
                self._body_text.see("end")
                self._body_text.configure(state="disabled")
            except Exception:
                pass

        now = time.monotonic()
        if (now - self._stream_resize_ts) >= 0.18:
            self._stream_resize_ts = now
            self._maybe_expand_card_height(monotonic_only=True)

    def finish_reply(self, question: str, reply: str, streamed_any: bool) -> None:
        self._last_question = question.strip()
        self._last_reply = reply.strip()
        if not self._enabled:
            return

        if not streamed_any or self.state != STATE_STREAMING:
            self._cancel_all_timers()
            self._card_height_dp = CARD_HEIGHT_TIERS_DP[0]
            self.state = STATE_READING
            self._show_card(
                title_text=f"[{self._game_short_label}] {_truncate_text(self._last_question, 18)}",
                body_text=self._last_reply or "（无回复内容）",
                pinned=False,
                is_error=False,
                animate=True,
            )
        else:
            self.state = STATE_READING
            self._maybe_expand_card_height(monotonic_only=True)
            self._update_scroll_controls()

        # Scroll back to top so player reads from step 1 on longer replies
        if self._body_text is not None:
            try:
                self._body_text.yview_moveto(0.0)
            except Exception:
                pass
        self._start_auto_hide_countdown(
            compute_auto_hide_seconds(self._last_reply, self._min_hide_sec, self._max_hide_sec)
        )

    def show_error(self, err_msg: str) -> None:
        if not self._enabled:
            return
        self._cancel_all_timers()
        self.state = STATE_ERROR
        self._card_height_dp = CARD_HEIGHT_TIERS_DP[0]
        self._show_card(
            title_text=f"[{self._game_short_label}] 请求出错",
            body_text=_truncate_text(err_msg, 180),
            pinned=False,
            is_error=True,
            animate=True,
        )
        self._start_auto_hide_countdown(6.0)

    def pin_card(self) -> None:
        """Switch active reading card into Steam-Notes-style full click-through pinned mode."""
        if not self._enabled or self.state not in CARD_STATES or self.state == STATE_PINNED:
            return
        self._cancel_countdown()
        self.state = STATE_PINNED
        self._apply_pinned_header_ui(True)
        self._set_progress_visible(False)
        self._apply_click_through(True)
        self._apply_alpha(self._pinned_alpha)

    def toggle_visibility(self) -> None:
        """Global hotkey (default Ctrl+F9): recall last reply, or hide/unpin if visible."""
        if not self._enabled:
            return
        if self.is_visible:
            self.hide()
            return
        if not self._last_reply:
            self._cancel_all_timers()
            self.state = STATE_TOAST_SHOT
            self._show_capsule(
                dot="●",
                dot_color="#94a3b8",
                text=f"暂无回复 · 按 {self._rec_hk_label} 开始提问",
                hint="",
                bar_color="#475569",
                bar_ratio=0.0,
                show_shot_badge=False,
            )
            self._toast_after_id = self._after(1800, self._hide_if_state, STATE_TOAST_SHOT)
            return

        self._cancel_all_timers()
        self._card_height_dp = CARD_HEIGHT_TIERS_DP[0]
        self.state = STATE_READING
        self._show_card(
            title_text=f"[{self._game_short_label}] {_truncate_text(self._last_question, 18)}",
            body_text=self._last_reply,
            pinned=False,
            is_error=False,
            animate=True,
        )
        if self._body_text is not None:
            try:
                self._body_text.yview_moveto(0.0)
            except Exception:
                pass
        self._start_auto_hide_countdown(
            compute_auto_hide_seconds(self._last_reply, self._min_hide_sec, self._max_hide_sec)
        )

    def hide(self) -> None:
        """Immediately hide overlay to 0px footprint and clear click-through lock."""
        self._cancel_all_timers()
        self._dragging = False
        self.state = STATE_HIDDEN
        self._visible = False
        if self._win is not None:
            if is_windows() and self._hwnd:
                hide_window(self._hwnd)
            else:
                try:
                    self._win.withdraw()
                except Exception:
                    pass

    # ---- Screenshot Capture Exclusion / <19041 Fallback ----

    def before_screenshot(self) -> bool:
        """Ensure overlay will not appear in `mss` screenshots.

        Returns True only if we had to temporarily hide the overlay (e.g. Win10 < 19041).
        On Win10 2004+ / Win11 with `WDA_EXCLUDEFROMCAPTURE`, this is a 0ms no-op.
        """
        if not self.is_visible:
            return False
        if self.excluded_from_capture:
            return False
        if is_windows() and self._hwnd:
            hide_window(self._hwnd)
            dwm_flush()
            time.sleep(0.03)
            return True
        if self._win is not None:
            try:
                self._win.withdraw()
                self._win.update_idletasks()
                return True
            except Exception:
                return False
        return False

    def after_screenshot(self, was_temporarily_hidden: bool) -> None:
        if not was_temporarily_hidden or self.state == STATE_HIDDEN:
            return
        if is_windows() and self._hwnd:
            show_window_noactivate(self._hwnd)
        elif self._win is not None:
            try:
                self._win.deiconify()
            except Exception:
                pass

    def destroy_tray(self) -> None:
        """Cleanly unhook Win32 WNDPROC subclass and destroy internal Toplevel."""
        self._cancel_all_timers()
        if self._wheel_hook is not None:
            self._wheel_hook.uninstall()
            self._wheel_hook = None
        if self._win is not None:
            try:
                self._win.destroy()
            except Exception:
                pass
            self._win = None
        self._hwnd = 0
        self._visible = False
        self.state = STATE_HIDDEN

    # ---- Internal Window Construction & Rendering ----

    def _font(self, size: int, weight: str = "normal") -> tuple[str, int, str]:
        return (self._font_family, size, weight)

    def _ensure_window(self) -> bool:
        if self._win is not None:
            return True
        try:
            win = tk.Toplevel(self._master)
        except Exception:
            return False

        win.overrideredirect(True)
        win.configure(bg="#131314")
        win.withdraw()

        root = tk.Frame(
            win,
            bg="#131314",
            highlightthickness=1,
            highlightbackground="#334155",
            highlightcolor="#334155",
        )
        root.pack(fill="both", expand=True)

        # --- View A: Mini Capsule ---
        cap = tk.Frame(root, bg="#161922")
        cap_top = tk.Frame(cap, bg="#161922")
        cap_top.pack(fill="both", expand=True, padx=10, pady=(4, 2))

        cap_dot = tk.Label(cap_top, text="●", bg="#161922", fg="#f87171", font=self._font(11, "bold"))
        cap_dot.pack(side="left", padx=(0, 6))

        cap_text = tk.Label(
            cap_top,
            text="正在听...",
            bg="#161922",
            fg="#f1f5f9",
            font=self._font(10, "bold"),
            anchor="w",
        )
        cap_text.pack(side="left", fill="x", expand=True)

        cap_shot = tk.Label(cap_top, text="📸", bg="#161922", fg="#2dd4bf", font=self._font(10))
        cap_hint = tk.Label(cap_top, text="", bg="#161922", fg="#94a3b8", font=self._font(9))
        cap_hint.pack(side="right", padx=(4, 0))

        cap_bar_track = tk.Frame(cap, bg="#1e293b", height=3)
        cap_bar_track.pack(fill="x", side="bottom")
        cap_bar_track.pack_propagate(False)
        cap_bar_fill = tk.Frame(cap_bar_track, bg="#ef4444")
        cap_bar_fill.place(relx=0.0, rely=0.0, relwidth=0.05, relheight=1.0)

        # --- View B: Reading Card ---
        card = tk.Frame(root, bg="#131314")

        header = tk.Frame(card, bg="#1b202b", height=28, cursor="fleur")
        header.pack(fill="x", side="top")
        header.pack_propagate(False)

        card_title = tk.Label(
            header,
            text="",
            bg="#1b202b",
            fg="#8ab4f8",
            font=self._font(10, "bold"),
            anchor="w",
            cursor="fleur",
        )
        card_title.pack(side="left", fill="x", expand=True, padx=(10, 4))

        close_btn = tk.Label(
            header,
            text="✕",
            bg="#1b202b",
            fg="#94a3b8",
            font=self._font(10, "bold"),
            width=3,
            cursor="hand2",
        )
        close_btn.pack(side="right", padx=(0, 4))
        close_btn.bind("<Button-1>", lambda _e: self.hide())
        close_btn.bind("<Enter>", lambda _e: close_btn.configure(bg="#7f1d1d", fg="#ffffff"))
        close_btn.bind("<Leave>", lambda _e: close_btn.configure(bg="#1b202b", fg="#94a3b8"))

        pin_btn = tk.Label(
            header,
            text="📌",
            bg="#1b202b",
            fg="#cbd5e1",
            font=self._font(10),
            width=3,
            cursor="hand2",
        )
        pin_btn.pack(side="right", padx=(0, 2))
        pin_btn.bind("<Button-1>", lambda _e: self.pin_card())
        pin_btn.bind("<Enter>", lambda _e: pin_btn.configure(bg="#334155", fg="#ffffff"))
        pin_btn.bind("<Leave>", lambda _e: pin_btn.configure(bg="#1b202b", fg="#cbd5e1"))

        pinned_hint = tk.Label(
            header,
            text=f"📌 已穿透 · {self._toggle_hk_label}解锁/收起",
            bg="#1b202b",
            fg="#94a3b8",
            font=self._font(9),
        )

        # Non-activating drag & double-click reset bindings on header & title label
        for drag_w in (header, card_title):
            drag_w.bind("<ButtonPress-1>", self._on_drag_start)
            drag_w.bind("<B1-Motion>", self._on_drag_motion)
            drag_w.bind("<ButtonRelease-1>", self._on_drag_end)
            drag_w.bind("<Double-Button-1>", self._on_reset_anchor)

        # Progress bar at very bottom (2px)
        progress_track = tk.Frame(card, bg="#1e293b", height=2)
        progress_track.pack(fill="x", side="bottom")
        progress_track.pack_propagate(False)
        progress_fill = tk.Frame(progress_track, bg="#8ab4f8")
        progress_fill.place(relx=0.0, rely=0.0, relwidth=1.0, relheight=1.0)

        # Fallback micro scroll buttons (only shown when reply overflows 310dp max card height)
        scroll_row = tk.Frame(card, bg="#131314", height=18)
        scroll_row.pack_propagate(False)
        down_btn = tk.Label(
            scroll_row,
            text="▼",
            bg="#1e293b",
            fg="#94a3b8",
            font=self._font(8),
            width=3,
            cursor="hand2",
        )
        down_btn.pack(side="right", padx=(2, 8), pady=1)
        down_btn.bind("<Button-1>", lambda _e: self._scroll_body(3))

        up_btn = tk.Label(
            scroll_row,
            text="▲",
            bg="#1e293b",
            fg="#94a3b8",
            font=self._font(8),
            width=3,
            cursor="hand2",
        )
        up_btn.pack(side="right", padx=2, pady=1)
        up_btn.bind("<Button-1>", lambda _e: self._scroll_body(-3))

        scroll_tip = tk.Label(
            scroll_row,
            text="滚轮翻看",
            bg="#131314",
            fg="#64748b",
            font=self._font(8),
        )
        scroll_tip.pack(side="right", padx=4)

        body = tk.Text(
            card,
            bg="#131314",
            fg="#e3e3e3",
            font=self._font(11),
            wrap="char",
            borderwidth=0,
            highlightthickness=0,
            padx=12,
            pady=8,
            spacing1=3,
            spacing2=6,
            spacing3=4,
            cursor="arrow",
            takefocus=0,
        )
        body.pack(fill="both", expand=True)
        body.configure(state="disabled")
        body.bind("<MouseWheel>", self._on_tk_mouse_wheel)

        self._win = win
        self._root_frame = root
        self._capsule_frame = cap
        self._cap_dot = cap_dot
        self._cap_text = cap_text
        self._cap_shot_badge = cap_shot
        self._cap_hint = cap_hint
        self._cap_bar_fill = cap_bar_fill

        self._card_frame = card
        self._card_header = header
        self._card_title = card_title
        self._pin_btn = pin_btn
        self._close_btn = close_btn
        self._pinned_hint = pinned_hint
        self._body_text = body
        self._scroll_bar_row = scroll_row
        self._progress_track = progress_track
        self._progress_fill = progress_fill

        if is_windows():
            win.update_idletasks()
            self._hwnd = get_top_level_hwnd(win)
            if self._hwnd:
                apply_overlay_styles(self._hwnd, click_through=True)
                set_window_alpha(self._hwnd, 0.0)
                apply_win11_rounded_corners(self._hwnd)
                if self._want_exclude_capture:
                    self.excluded_from_capture = set_exclude_from_capture(self._hwnd, True)
                self._wheel_hook = NoActivateMouseWheelHook(self._hwnd, self._handle_win32_wheel)
                self._wheel_hook.install()
                hide_window(self._hwnd)
        return True

    def _refresh_monitor_context(self) -> None:
        mon = None
        try:
            mon = self._get_target_monitor()
        except Exception:
            mon = None
        if mon and int(mon.get("width", 0)) > 0 and int(mon.get("height", 0)) > 0:
            self._monitor = {
                "left": int(mon.get("left", 0)),
                "top": int(mon.get("top", 0)),
                "width": int(mon.get("width", 1920)),
                "height": int(mon.get("height", 1080)),
            }
        cx = self._monitor["left"] + self._monitor["width"] // 2
        cy = self._monitor["top"] + self._monitor["height"] // 2
        self._dpi_scale = get_monitor_dpi_scale(cx, cy)

    def _switch_view(self, mode: str) -> None:
        if self._capsule_frame is None or self._card_frame is None:
            return
        if mode == "capsule":
            self._card_frame.pack_forget()
            if not self._capsule_frame.winfo_ismapped():
                self._capsule_frame.pack(fill="both", expand=True)
        else:
            self._capsule_frame.pack_forget()
            if not self._card_frame.winfo_ismapped():
                self._card_frame.pack(fill="both", expand=True)

    def _show_capsule(
        self,
        *,
        dot: str,
        dot_color: str,
        text: str,
        hint: str,
        bar_color: str,
        bar_ratio: float,
        show_shot_badge: bool,
    ) -> None:
        if not self._ensure_window():
            return
        was_capsule = self._visible and self._capsule_frame is not None and self._capsule_frame.winfo_ismapped()
        self._switch_view("capsule")
        if self._cap_dot is not None:
            self._cap_dot.configure(text=dot, fg=dot_color)
        if self._cap_text is not None:
            self._cap_text.configure(text=text)
        if self._cap_hint is not None:
            self._cap_hint.configure(text=hint)
        if self._cap_bar_fill is not None:
            self._cap_bar_fill.configure(bg=bar_color)
            self._cap_bar_fill.place(relx=0.0, rely=0.0, relwidth=max(0.0, min(1.0, bar_ratio)), relheight=1.0)
        self._update_recording_shot_badge(show_shot_badge)

        self._apply_click_through(True)
        self._present_geometry(
            width_dp=CAPSULE_WIDTH_DP,
            height_dp=CAPSULE_HEIGHT_DP,
            target_alpha=self._alpha,
            animate=not was_capsule,
        )

    def _update_recording_shot_badge(self, show: bool) -> None:
        if self._cap_shot_badge is None:
            return
        try:
            if show:
                self._cap_shot_badge.pack(side="right", padx=(4, 2))
            else:
                self._cap_shot_badge.pack_forget()
        except Exception:
            pass

    def _show_card(
        self,
        *,
        title_text: str,
        body_text: str,
        pinned: bool,
        is_error: bool,
        animate: bool,
    ) -> None:
        if not self._ensure_window():
            return
        self._switch_view("card")
        if self._card_title is not None:
            self._card_title.configure(
                text=title_text,
                fg="#f87171" if is_error else "#8ab4f8",
            )
        self._apply_pinned_header_ui(pinned)
        self._set_progress_visible(not pinned and self.state in (STATE_READING, STATE_ERROR))

        if self._body_text is not None:
            self._body_text.configure(
                state="normal",
                fg="#fca5a5" if is_error else "#e3e3e3",
            )
            self._body_text.delete("1.0", "end")
            self._body_text.insert("1.0", body_text)
            self._body_text.configure(state="disabled")

        self._apply_click_through(pinned)
        target_alpha = self._pinned_alpha if pinned else self._alpha
        # Compute height tier from text before showing
        self._present_geometry(
            width_dp=self._card_width_dp,
            height_dp=self._card_height_dp,
            target_alpha=target_alpha,
            animate=animate,
        )
        self._maybe_expand_card_height(monotonic_only=False)
        self._update_scroll_controls()

    def _apply_pinned_header_ui(self, pinned: bool) -> None:
        if self._pin_btn is None or self._close_btn is None or self._pinned_hint is None:
            return
        try:
            if pinned:
                self._pin_btn.pack_forget()
                self._close_btn.pack_forget()
                self._pinned_hint.configure(text=f"📌 已穿透 · {self._toggle_hk_label}解锁/收起")
                self._pinned_hint.pack(side="right", padx=(4, 8))
            else:
                self._pinned_hint.pack_forget()
                self._close_btn.pack(side="right", padx=(0, 4))
                self._pin_btn.pack(side="right", padx=(0, 2))
        except Exception:
            pass

    def _set_progress_visible(self, visible: bool) -> None:
        if self._progress_fill is None:
            return
        try:
            if visible:
                self._progress_fill.place(relx=0.0, rely=0.0, relwidth=1.0, relheight=1.0)
            else:
                self._progress_fill.place(relx=0.0, rely=0.0, relwidth=0.0, relheight=1.0)
        except Exception:
            pass

    def _reposition_for_current_mode(self, animate: bool = False) -> None:
        if not self.is_visible:
            return
        if self.state in CAPSULE_STATES:
            w_dp, h_dp = CAPSULE_WIDTH_DP, CAPSULE_HEIGHT_DP
            alpha = self._alpha
        else:
            w_dp, h_dp = self._card_width_dp, self._card_height_dp
            alpha = self._pinned_alpha if self.state == STATE_PINNED else self._alpha
        self._present_geometry(width_dp=w_dp, height_dp=h_dp, target_alpha=alpha, animate=animate)

    def _present_geometry(
        self,
        *,
        width_dp: int,
        height_dp: int,
        target_alpha: float,
        animate: bool,
    ) -> None:
        if self._win is None:
            return
        self._cancel_anim()
        self._refresh_monitor_context()
        saved_anchor = None
        try:
            saved_anchor = self._load_anchor(self._game_id)
        except Exception:
            saved_anchor = None

        x, target_y, w_px, h_px = compute_tray_geometry(
            self._monitor,
            self._game_id,
            width_dp=width_dp,
            height_dp=height_dp,
            dpi_scale=self._dpi_scale,
            saved_anchor=saved_anchor,
        )
        self._rect = (x, target_y, w_px, h_px)

        if is_windows() and self._hwnd:
            start_y = compute_slide_start_y(self._monitor["top"], target_y, self._dpi_scale) if animate else target_y
            start_alpha = 0.05 if animate else target_alpha
            set_window_pos_physical(self._hwnd, x, start_y, w_px, h_px, topmost=True, show=False)
            set_window_alpha(self._hwnd, start_alpha)
            show_window_noactivate(self._hwnd)
            # Re-verify capture exclusion after first window map
            if self._want_exclude_capture and not self.excluded_from_capture:
                self.excluded_from_capture = set_exclude_from_capture(self._hwnd, True)
            self._visible = True
            if animate and start_y != target_y:
                self._start_slide_animation(x, start_y, target_y, start_alpha, target_alpha)
            else:
                set_window_alpha(self._hwnd, target_alpha)
        else:
            try:
                self._win.geometry(f"{w_px}x{h_px}+{x}+{target_y}")
                self._win.attributes("-alpha", target_alpha)
                self._win.attributes("-topmost", True)
                self._win.deiconify()
                self._visible = True
            except Exception:
                pass

    def _start_slide_animation(
        self,
        x: int,
        start_y: int,
        target_y: int,
        start_alpha: float,
        target_alpha: float,
    ) -> None:
        t0 = time.monotonic()

        def _step() -> None:
            self._anim_after_id = None
            if not self._visible or not self._hwnd:
                return
            t = min(1.0, (time.monotonic() - t0) / SLIDE_DURATION_S)
            # Cubic ease-out for crisp, smooth slide-in
            eased = 1.0 - ((1.0 - t) ** 3)
            cur_y = int(round(start_y + (target_y - start_y) * eased))
            cur_alpha = start_alpha + (target_alpha - start_alpha) * eased
            set_window_pos_physical(self._hwnd, x, cur_y, None, None, topmost=True)
            set_window_alpha(self._hwnd, cur_alpha)
            if t < 1.0:
                self._anim_after_id = self._after(16, _step)

        self._anim_after_id = self._after(16, _step)

    def _maybe_expand_card_height(self, monotonic_only: bool = True) -> None:
        if self._body_text is None or self.state not in CARD_STATES:
            return
        lines = 1
        try:
            self._body_text.update_idletasks()
            cnt = self._body_text.count("1.0", "end", "displaylines")
            if isinstance(cnt, (list, tuple)) and cnt:
                lines = int(cnt[0])
            elif isinstance(cnt, int):
                lines = cnt
        except Exception:
            txt = self._body_text.get("1.0", "end-1c")
            lines = max(1, (len(txt) // 24) + txt.count("\n") + 1)

        base = self._card_height_dp if monotonic_only else 0
        new_h_dp = choose_card_height_dp(lines, current_height_dp=base)
        if new_h_dp != self._card_height_dp:
            self._card_height_dp = new_h_dp
            x, y, w_px, _old_h = self._rect
            new_h_px = min(
                self._monitor["height"] - 32,
                max(100, int(round(new_h_dp * self._dpi_scale))),
            )
            max_y = self._monitor["top"] + self._monitor["height"] - new_h_px - 8
            y = max(self._monitor["top"] + 2, min(max_y, y))
            self._rect = (x, y, w_px, new_h_px)
            if is_windows() and self._hwnd:
                set_window_pos_physical(self._hwnd, x, y, w_px, new_h_px, topmost=True)
            elif self._win is not None:
                try:
                    self._win.geometry(f"{w_px}x{new_h_px}+{x}+{y}")
                except Exception:
                    pass
        self._update_scroll_controls()

    def _update_scroll_controls(self) -> None:
        if self._body_text is None or self._scroll_bar_row is None:
            return
        try:
            first, last = self._body_text.yview()
            overflows = (first > 0.001) or (last < 0.999)
            if overflows and self.state != STATE_PINNED:
                if not self._scroll_bar_row.winfo_ismapped():
                    self._scroll_bar_row.pack(fill="x", side="bottom", before=self._body_text)
            else:
                self._scroll_bar_row.pack_forget()
        except Exception:
            pass

    def _apply_click_through(self, enabled: bool) -> None:
        self._click_through = bool(enabled)
        if is_windows() and self._hwnd:
            set_click_through(self._hwnd, self._click_through)

    def _apply_alpha(self, alpha: float) -> None:
        if is_windows() and self._hwnd:
            set_window_alpha(self._hwnd, alpha)
        elif self._win is not None:
            try:
                self._win.attributes("-alpha", alpha)
            except Exception:
                pass

    # ---- Countdown, Hover Pause, Pulse, Scroll & Drag ----

    def _is_cursor_inside(self) -> bool:
        if not self._visible or self._click_through:
            return False
        pt = get_cursor_pos()
        if pt is None:
            return False
        px, py = pt
        x, y, w, h = self._rect
        return x <= px < (x + w) and y <= py < (y + h)

    def _start_auto_hide_countdown(self, duration_s: float) -> None:
        self._cancel_countdown()
        self._hide_total_s = max(2.0, float(duration_s))
        self._hide_remaining_s = self._hide_total_s
        self._last_tick_ts = time.monotonic()
        self._was_hovered = False
        self._set_progress_visible(True)
        self._timer_after_id = self._after(65, self._countdown_tick)

    def _countdown_tick(self) -> None:
        self._timer_after_id = None
        if self.state not in (STATE_READING, STATE_ERROR) or not self._visible:
            return
        now = time.monotonic()
        dt = max(0.0, min(0.5, now - self._last_tick_ts))
        self._last_tick_ts = now

        if self._dragging or self._is_cursor_inside():
            self._was_hovered = True
        else:
            if self._was_hovered:
                self._was_hovered = False
                self._hide_remaining_s = max(self._hide_remaining_s, 3.0)
            self._hide_remaining_s -= dt

        if self._hide_remaining_s <= 0.0:
            self.hide()
            return

        ratio = max(0.0, min(1.0, self._hide_remaining_s / self._hide_total_s))
        if self._progress_fill is not None:
            try:
                self._progress_fill.place(relx=0.0, rely=0.0, relwidth=ratio, relheight=1.0)
            except Exception:
                pass
        self._timer_after_id = self._after(65, self._countdown_tick)

    def _start_pulse(self, colors: tuple[str, str]) -> None:
        self._cancel_pulse()
        self._pulse_phase = 0

        def _tick() -> None:
            self._pulse_after_id = None
            if self.state not in (STATE_RECORDING, STATE_TRANSCRIBING, STATE_THINKING):
                return
            self._pulse_phase = (self._pulse_phase + 1) % 2
            if self._cap_dot is not None:
                try:
                    self._cap_dot.configure(fg=colors[self._pulse_phase])
                except Exception:
                    pass
            self._pulse_after_id = self._after(450, _tick)

        self._pulse_after_id = self._after(450, _tick)

    def _scroll_body(self, lines: int) -> None:
        if self._body_text is None:
            return
        try:
            self._body_text.yview_scroll(int(lines), "units")
        except Exception:
            pass

    def _on_tk_mouse_wheel(self, event: Any) -> str:
        delta = getattr(event, "delta", 0)
        if delta:
            self._scroll_body(-2 if delta > 0 else 2)
        return "break"

    def _handle_win32_wheel(self, delta: int) -> bool:
        if not self._visible or self._click_through or self.state not in CARD_STATES:
            return False
        if not self._is_cursor_inside():
            return False
        steps = -2 if delta > 0 else 2
        self._scroll_body(steps)
        return True

    def _on_drag_start(self, event: Any) -> None:
        if self._click_through or self.state == STATE_PINNED:
            return
        pt = get_cursor_pos()
        if pt is None:
            pt = (int(getattr(event, "x_root", 0)), int(getattr(event, "y_root", 0)))
        self._dragging = True
        self._drag_start_cursor = pt
        self._drag_start_pos = (self._rect[0], self._rect[1])

    def _on_drag_motion(self, event: Any) -> None:
        if not self._dragging:
            return
        pt = get_cursor_pos()
        if pt is None:
            pt = (int(getattr(event, "x_root", 0)), int(getattr(event, "y_root", 0)))
        dx = pt[0] - self._drag_start_cursor[0]
        dy = pt[1] - self._drag_start_cursor[1]
        _, _, w_px, h_px = self._rect
        new_x = self._drag_start_pos[0] + dx
        new_y = self._drag_start_pos[1] + dy
        min_x = self._monitor["left"] + 4
        max_x = self._monitor["left"] + self._monitor["width"] - w_px - 4
        min_y = self._monitor["top"] + 2
        max_y = self._monitor["top"] + self._monitor["height"] - h_px - 4
        new_x = max(min_x, min(max_x, new_x))
        new_y = max(min_y, min(max_y, new_y))
        self._rect = (new_x, new_y, w_px, h_px)
        if is_windows() and self._hwnd:
            set_window_pos_physical(self._hwnd, new_x, new_y, None, None, topmost=True)
        elif self._win is not None:
            try:
                self._win.geometry(f"+{new_x}+{new_y}")
            except Exception:
                pass

    def _on_drag_end(self, _event: Any) -> None:
        if not self._dragging:
            return
        self._dragging = False
        x, y, w_px, _h_px = self._rect
        rx, ry = compute_relative_anchor(self._monitor, x, y, w_px)
        try:
            self._save_anchor(self._game_id, rx, ry)
        except Exception:
            pass

    def _on_reset_anchor(self, _event: Any = None) -> None:
        """Double-click title bar to restore the game's default safe top anchor."""
        self._dragging = False
        try:
            self._save_anchor(self._game_id, None, None)
        except Exception:
            pass
        self._reposition_for_current_mode(animate=False)

    # ---- Timer Helpers ----

    def _after(self, delay_ms: int, fn: Callable[..., Any], *args: Any) -> str | None:
        target = self._win or self._master
        if target is None:
            return None
        try:
            return str(target.after(delay_ms, lambda: fn(*args)))
        except Exception:
            return None

    def _cancel_after(self, attr: str) -> None:
        aid = getattr(self, attr, None)
        if not aid:
            return
        setattr(self, attr, None)
        target = self._win or self._master
        if target is not None:
            try:
                target.after_cancel(aid)
            except Exception:
                pass

    def _cancel_anim(self) -> None:
        self._cancel_after("_anim_after_id")

    def _cancel_countdown(self) -> None:
        self._cancel_after("_timer_after_id")

    def _cancel_pulse(self) -> None:
        self._cancel_after("_pulse_after_id")

    def _cancel_all_timers(self) -> None:
        self._cancel_anim()
        self._cancel_countdown()
        self._cancel_pulse()
        self._cancel_after("_toast_after_id")

    def _hide_if_state(self, expected_state: str) -> None:
        self._toast_after_id = None
        if self.state == expected_state:
            self.hide()
