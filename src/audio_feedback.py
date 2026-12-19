"""Audio feedback: subtle confirmation beeps and optional offline Windows TTS."""

from __future__ import annotations

import queue
import sys
import threading


def play_cue(kind: str, enabled: bool = True) -> None:
    """Play a short non-blocking beep on Windows so you know a voice command registered."""
    if not enabled:
        return

    def _beep() -> None:
        if sys.platform == "win32":
            try:
                import winsound

                if kind == "start":
                    winsound.Beep(880, 110)
                elif kind == "stop":
                    winsound.Beep(660, 90)
                    winsound.Beep(520, 110)
                elif kind == "screenshot":
                    winsound.Beep(1200, 70)
                    winsound.Beep(1500, 90)
                elif kind == "error":
                    winsound.Beep(320, 220)
            except Exception:
                pass

    threading.Thread(target=_beep, daemon=True).start()


class LocalTTS:
    """Background offline TTS worker using pyttsx3 (Windows SAPI5)."""

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled

    def speak(self, text: str) -> None:
        if not self.enabled or not text.strip():
            return
        # Drop stale queued messages so the user only hears the latest advice
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put(text.strip())

    def stop(self) -> None:
        self._queue.put(None)

    def _loop(self) -> None:
        engine = None
        while True:
            text = self._queue.get()
            if text is None:
                break
            if not self.enabled:
                continue
            try:
                if engine is None:
                    import pyttsx3

                    engine = pyttsx3.init()
                    engine.setProperty("rate", 195)
                engine.say(text)
                engine.runAndWait()
            except Exception:
                engine = None
