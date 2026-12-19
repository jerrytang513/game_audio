"""Primary monitor screenshot capture utility."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image


class ScreenCapturer:
    """Captures the primary monitor (leaving the secondary monitor untouched)."""

    def __init__(self, cfg: dict[str, Any], save_dir: Path) -> None:
        self.monitor_index = int(cfg.get("monitor_index", 1))
        self.max_width = int(cfg.get("max_width", 1920))
        self.max_history = int(cfg.get("max_history", 20))
        self.save_dir = save_dir.resolve()
        self.save_dir.mkdir(parents=True, exist_ok=True)

    def capture(self) -> Path:
        """Capture the configured monitor and save as a PNG file."""
        import mss

        with mss.mss() as sct:
            monitors = sct.monitors
            idx = self.monitor_index
            if idx < 1 or idx >= len(monitors):
                idx = 1 if len(monitors) > 1 else 0
            raw = sct.grab(monitors[idx])
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        if self.max_width > 0 and img.width > self.max_width:
            ratio = self.max_width / img.width
            new_height = max(1, int(img.height * ratio))
            img = img.resize((self.max_width, new_height), Image.Resampling.LANCZOS)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        out_path = self.save_dir / f"vic3_{ts}.png"
        img.save(out_path, format="PNG", optimize=True)
        self._prune_old_shots()
        return out_path

    def _prune_old_shots(self) -> None:
        if self.max_history <= 0:
            return
        shots = sorted(
            self.save_dir.glob("vic3_*.png"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in shots[self.max_history :]:
            try:
                old.unlink()
            except OSError:
                pass
