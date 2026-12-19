"""Global keyboard hotkey listener (including IME-safe Esc-below `·`/` key) for Windows gaming."""

from __future__ import annotations

import time
from typing import Any, Callable

GRAVE_ALIASES = {"`", "~", "·", "grave", "backtick", "tilde", "oem_3", "vk_oem_3"}
GRAVE_CHARS = {"`", "~", "·", "～"}
# Windows VK_OEM_3 = 192 (0xC0); X11 keysyms for grave/asciitilde = 0x60 / 0x7E
GRAVE_VKS = {192, 0x60, 0x7E}

SPECIAL_KEYS = {
    "ctrl",
    "ctrl_l",
    "ctrl_r",
    "alt",
    "alt_l",
    "alt_r",
    "alt_gr",
    "shift",
    "shift_l",
    "shift_r",
    "cmd",
    "cmd_l",
    "cmd_r",
    "space",
    "enter",
    "tab",
    "esc",
    "backspace",
    "delete",
    "insert",
    "home",
    "end",
    "page_up",
    "page_down",
    "up",
    "down",
    "left",
    "right",
    "pause",
    "print_screen",
    "scroll_lock",
    "caps_lock",
    "num_lock",
}


def is_grave_binding(raw: str) -> bool:
    """Return True if the config string targets the key below Esc (` / ~ / ·)."""
    cleaned = raw.strip().lower().strip("<>")
    return cleaned in GRAVE_ALIASES


def is_grave_key(vk: int | None = None, char: str | None = None) -> bool:
    """Match the key below Esc across English IME (` / ~) and Chinese IME (·) on Windows."""
    if vk is not None and vk in GRAVE_VKS:
        return True
    if char is not None and char in GRAVE_CHARS:
        return True
    return False


def format_hotkey_label(raw: str) -> str:
    """Human-readable button label for a hotkey config string."""
    if is_grave_binding(raw):
        return "`/·键"
    return raw.strip().upper()


def normalize_hotkey(raw: str) -> str:
    """Convert user-friendly hotkey string (e.g. 'ctrl+f10', 'f9', 'alt+s') to pynput format."""
    if is_grave_binding(raw):
        return "`"
    parts = [p.strip().lower() for p in raw.split("+") if p.strip()]
    normalized: list[str] = []
    for part in parts:
        if part.startswith("<") and part.endswith(">"):
            normalized.append(part)
        elif part in SPECIAL_KEYS or (part.startswith("f") and part[1:].isdigit()):
            normalized.append(f"<{part}>")
        else:
            normalized.append(part)
    return "+".join(normalized)


class GlobalHotkeyManager:
    """Registers global hotkeys via pynput, using VK_OEM_3 (192) for IME-safe `/· key matching."""

    def __init__(
        self,
        hotkeys_cfg: dict[str, Any],
        on_toggle_record: Callable[[], None],
        on_screenshot: Callable[[], None],
        on_toggle_listen: Callable[[], None],
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = hotkeys_cfg
        self.on_toggle_record = on_toggle_record
        self.on_screenshot = on_screenshot
        self.on_toggle_listen = on_toggle_listen
        self.on_status = on_status or (lambda _m: None)
        self._hotkey_listener: Any = None
        self._grave_listener: Any = None
        self._grave_down = False
        self._last_grave_ts = 0.0
        self._held_modifiers: set[str] = set()

    def _normalize_key(self, raw: str) -> str:
        return normalize_hotkey(raw)

    @staticmethod
    def _modifier_name(key: Any) -> str | None:
        name = getattr(key, "name", "") or ""
        if name.startswith("ctrl"):
            return "ctrl"
        if name.startswith("alt"):
            return "alt"
        if name.startswith("cmd"):
            return "cmd"
        return None

    def start(self) -> None:
        try:
            from pynput import keyboard

            combo_mapping: dict[str, Callable[[], None]] = {}
            grave_callback: Callable[[], None] | None = None

            entries = [
                (self.cfg.get("toggle_record"), self.on_toggle_record),
                (self.cfg.get("take_screenshot"), self.on_screenshot),
                (self.cfg.get("toggle_listen"), self.on_toggle_listen),
            ]
            for raw_key, cb in entries:
                if not raw_key:
                    continue
                key_str = str(raw_key).strip()
                if not key_str:
                    continue
                if is_grave_binding(key_str):
                    grave_callback = cb
                else:
                    combo_mapping[normalize_hotkey(key_str)] = cb

            if combo_mapping:
                self._hotkey_listener = keyboard.GlobalHotKeys(combo_mapping)
                self._hotkey_listener.start()

            if grave_callback is not None:
                cb_ref = grave_callback

                def _on_press(key: Any) -> None:
                    mod = self._modifier_name(key)
                    if mod:
                        self._held_modifiers.add(mod)
                        return
                    vk = getattr(key, "vk", None)
                    char = getattr(key, "char", None)
                    if is_grave_key(vk=vk, char=char) and not self._held_modifiers:
                        now = time.monotonic()
                        if not self._grave_down and (now - self._last_grave_ts) >= 0.18:
                            self._grave_down = True
                            self._last_grave_ts = now
                            cb_ref()

                def _on_release(key: Any) -> None:
                    mod = self._modifier_name(key)
                    if mod:
                        self._held_modifiers.discard(mod)
                        return
                    vk = getattr(key, "vk", None)
                    char = getattr(key, "char", None)
                    if is_grave_key(vk=vk, char=char):
                        self._grave_down = False

                self._grave_listener = keyboard.Listener(
                    on_press=_on_press,
                    on_release=_on_release,
                )
                self._grave_listener.start()
        except Exception as exc:
            self.on_status(f"全局快捷键注册失败（仍可用窗口按钮）: {exc}")

    def stop(self) -> None:
        for attr in ("_hotkey_listener", "_grave_listener"):
            listener = getattr(self, attr, None)
            if listener is not None:
                try:
                    listener.stop()
                except Exception:
                    pass
                setattr(self, attr, None)
        self._grave_down = False
        self._held_modifiers.clear()
