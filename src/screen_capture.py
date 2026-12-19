"""Primary monitor screenshot capture utility with JPEG compression for low token/bandwidth cost."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image


class ScreenCapturer:
    """Captures the primary monitor (leaving the secondary monitor untouched)."""

    def __init__(self, cfg: dict[str, Any], save_dir: Path) -> None:
        self.monitor_index = int(cfg.get("monitor_index", 1))
        self.max_width = int(cfg.get("max_width", 1440))
        self.image_format = str(cfg.get("format", "jpeg")).strip().lower()
        self.quality = int(cfg.get("quality", 80))
        self.max_history = int(cfg.get("max_history", 20))
        self.save_dir = save_dir.resolve()
        self.save_dir.mkdir(parents=True, exist_ok=True)

    def save_image(self, img: Image.Image) -> Path:
        """Resize (if needed), save in configured format, and prune history."""
        if self.max_width > 0 and img.width > self.max_width:
            ratio = self.max_width / img.width
            new_height = max(1, int(img.height * ratio))
            img = img.resize((self.max_width, new_height), Image.Resampling.LANCZOS)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        if self.image_format in {"jpg", "jpeg"}:
            out_path = self.save_dir / f"vic3_{ts}.jpg"
            img.convert("RGB").save(
                out_path,
                format="JPEG",
                quality=self.quality,
                optimize=True,
            )
        else:
            out_path = self.save_dir / f"vic3_{ts}.png"
            img.save(out_path, format="PNG", optimize=True)

        self._prune_old_shots()
        return out_path

    def capture(self) -> Path:
        """Capture the configured monitor and save to disk."""
        import mss

        with mss.mss() as sct:
            monitors = sct.monitors
            idx = self.monitor_index
            if idx < 1 or idx >= len(monitors):
                idx = 1 if len(monitors) > 1 else 0
            raw = sct.grab(monitors[idx])
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        return self.save_image(img)

    def _prune_old_shots(self) -> None:
        if self.max_history <= 0:
            return
        shots: list[Path] = []
        for pattern in ("vic3_*.jpg", "vic3_*.jpeg", "vic3_*.png"):
            shots.extend(self.save_dir.glob(pattern))
        shots.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in shots[self.max_history :]:
            try:
                old.unlink()
            except OSError:
                pass
