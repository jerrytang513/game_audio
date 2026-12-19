"""Global keyboard hotkey listener (F8/F9/F10) that works while Victoria 3 is focused."""

from __future__ import annotations

from typing import Any, Callable


class GlobalHotkeyManager:
    """Registers global hotkeys via pynput without requiring focus on the assistant window."""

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
        self._listener: Any = None

    def _normalize_key(self, raw: str) -> str:
        k = raw.strip().lower()
        if not k.startswith("<") and (len(k) > 1 or k.startswith("f")):
            return f"<{k}>"
        return k

    def start(self) -> None:
        try:
            from pynput import keyboard

            mapping: dict[str, Callable[[], None]] = {}
            rec_key = self.cfg.get("toggle_record")
            if rec_key:
                mapping[self._normalize_key(str(rec_key))] = self.on_toggle_record
            shot_key = self.cfg.get("take_screenshot")
            if shot_key:
                mapping[self._normalize_key(str(shot_key))] = self.on_screenshot
            listen_key = self.cfg.get("toggle_listen")
            if listen_key:
                mapping[self._normalize_key(str(listen_key))] = self.on_toggle_listen

            if not mapping:
                return
            self._listener = keyboard.GlobalHotKeys(mapping)
            self._listener.start()
        except Exception as exc:
            self.on_status(f"全局快捷键注册失败（仍可用语音和窗口按钮）: {exc}")

    def stop(self) -> None:
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None
