"""Monitor screenshot & clipboard image capture utility with JPEG compression for low token cost."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PIL import Image

CLIPBOARD_IMAGE_EXTS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif")


def normalize_monitor_choice(value: Any) -> int | str:
    """Normalize a monitor selector value into either `'auto'` or a 1-based monitor index."""
    if value is None:
        return "auto"
    if isinstance(value, bool):
        return "auto"
    if isinstance(value, int):
        return value if value >= 1 else "auto"
    raw = str(value).strip().lower()
    if not raw or raw in ("auto", "0", "primary", "game"):
        return "auto"
    try:
        idx = int(raw)
        return idx if idx >= 1 else "auto"
    except ValueError:
        return "auto"


def _is_primary_monitor(mon: dict[str, Any]) -> bool:
    return int(mon.get("left", 0)) == 0 and int(mon.get("top", 0)) == 0


def _monitor_area(mon: dict[str, Any]) -> int:
    return max(0, int(mon.get("width", 0))) * max(0, int(mon.get("height", 0)))


def _contains_point(mon: dict[str, Any], point: tuple[int, int]) -> bool:
    px, py = point
    left = int(mon.get("left", 0))
    top = int(mon.get("top", 0))
    width = int(mon.get("width", 0))
    height = int(mon.get("height", 0))
    return left <= px < (left + width) and top <= py < (top + height)


def select_monitor_index(
    monitors: list[dict[str, Any]],
    monitor_index: int | str = "auto",
    app_window_center: tuple[int, int] | None = None,
) -> int:
    """Choose the best monitor index from `mss.mss().monitors`.

    - Explicit 1-based index (`1..N`) is honored directly when in range.
    - `'auto'` (or `0`): on multi-monitor setups, avoids the monitor where the companion
      window currently lives (since the companion lives on the secondary monitor), then
      prefers the Windows primary monitor (`left == 0 and top == 0`), and finally the
      largest physical screen by pixel area.
    """
    if len(monitors) <= 1:
        return 0

    choice = normalize_monitor_choice(monitor_index)
    if isinstance(choice, int) and 1 <= choice < len(monitors):
        return choice

    physical = list(range(1, len(monitors)))
    if len(physical) == 1:
        return physical[0]

    candidates = physical
    if app_window_center is not None:
        other_monitors = [i for i in physical if not _contains_point(monitors[i], app_window_center)]
        if other_monitors:
            candidates = other_monitors

    # Prefer Windows primary display (origin at 0,0) among remaining candidates
    for idx in candidates:
        if _is_primary_monitor(monitors[idx]):
            return idx

    # Otherwise choose the largest monitor by pixel area (typically the big gaming screen)
    return max(candidates, key=lambda i: _monitor_area(monitors[i]))


def describe_monitors(monitors: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """Build compact human-readable labels for each physical monitor (`1..N`)."""
    items: list[tuple[int, str]] = []
    for idx in range(1, len(monitors)):
        mon = monitors[idx]
        w = int(mon.get("width", 0))
        h = int(mon.get("height", 0))
        primary_tag = " 主" if _is_primary_monitor(mon) else ""
        items.append((idx, f"屏{idx} {w}×{h}{primary_tag}"))
    return items


class ScreenCapturer:
    """Captures the target gaming monitor or clipboard images with JPEG compression."""

    def __init__(self, cfg: dict[str, Any], save_dir: Path) -> None:
        self.monitor_index: int | str = normalize_monitor_choice(cfg.get("monitor_index", "auto"))
        self.max_width = int(cfg.get("max_width", 1440))
        self.image_format = str(cfg.get("format", "jpeg")).strip().lower()
        self.quality = int(cfg.get("quality", 80))
        self.max_history = int(cfg.get("max_history", 20))
        self.save_dir = save_dir.resolve()
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.last_captured_label: str = ""

    def set_monitor_index(self, monitor_index: int | str) -> None:
        """Update target monitor (`'auto'` or 1-based physical monitor index)."""
        self.monitor_index = normalize_monitor_choice(monitor_index)

    def list_monitors(self) -> list[tuple[int, str]]:
        """Enumerate physical monitors via `mss`; returns `[]` if unavailable."""
        try:
            import mss

            with mss.mss() as sct:
                return describe_monitors(list(sct.monitors))
        except Exception:
            return []

    def get_target_monitor(
        self,
        app_window_center: tuple[int, int] | None = None,
    ) -> dict[str, int] | None:
        """Return the physical bounding box dict of the currently selected gaming monitor."""
        try:
            import mss

            with mss.mss() as sct:
                monitors = list(sct.monitors)
                idx = select_monitor_index(
                    monitors,
                    monitor_index=self.monitor_index,
                    app_window_center=app_window_center,
                )
                mon = monitors[idx]
                return {
                    "left": int(mon.get("left", 0)),
                    "top": int(mon.get("top", 0)),
                    "width": int(mon.get("width", 1920)),
                    "height": int(mon.get("height", 1080)),
                }
        except Exception:
            return None

    @staticmethod
    def _flatten_to_rgb(img: Image.Image) -> Image.Image:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (19, 19, 20, 255))
            bg.alpha_composite(rgba)
            return bg.convert("RGB")
        return img.convert("RGB")

    def save_image(self, img: Image.Image, prefix: str = "vic3") -> Path:
        """Resize (if needed), save in configured format, and prune history."""
        if self.max_width > 0 and img.width > self.max_width:
            ratio = self.max_width / img.width
            new_height = max(1, int(img.height * ratio))
            img = img.resize((self.max_width, new_height), Image.Resampling.LANCZOS)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        if self.image_format in {"jpg", "jpeg"}:
            out_path = self.save_dir / f"{prefix}_{ts}.jpg"
            self._flatten_to_rgb(img).save(
                out_path,
                format="JPEG",
                quality=self.quality,
                optimize=True,
            )
        else:
            out_path = self.save_dir / f"{prefix}_{ts}.png"
            img.save(out_path, format="PNG", optimize=True)

        self._prune_old_shots()
        return out_path

    def capture(self, app_window_center: tuple[int, int] | None = None) -> Path:
        """Capture the target monitor and save to disk."""
        import mss

        with mss.mss() as sct:
            monitors = list(sct.monitors)
            idx = select_monitor_index(
                monitors,
                monitor_index=self.monitor_index,
                app_window_center=app_window_center,
            )
            mon = monitors[idx]
            w = int(mon.get("width", 0))
            h = int(mon.get("height", 0))
            primary_tag = " 主屏" if idx >= 1 and _is_primary_monitor(mon) else ""
            self.last_captured_label = f"屏幕 {idx} ({w}×{h}{primary_tag})" if idx >= 1 else f"全屏 ({w}×{h})"
            raw = sct.grab(mon)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        return self.save_image(img, prefix="vic3")

    def save_clipboard_image(
        self,
        grab_fn: Callable[[], Any] | None = None,
    ) -> tuple[Path, tuple[int, int]] | None:
        """Read an image (or copied image file path) from the OS clipboard and save it.

        Returns `(saved_path, (orig_width, orig_height))`, or `None` if the clipboard does
        not currently hold an image.
        """
        if grab_fn is None:
            try:
                from PIL import ImageGrab

                grab_fn = ImageGrab.grabclipboard
            except Exception:
                return None

        try:
            clip = grab_fn()
        except Exception:
            return None

        img: Image.Image | None = None
        if isinstance(clip, Image.Image):
            img = clip
        elif isinstance(clip, (list, tuple)):
            for item in clip:
                try:
                    p = Path(str(item))
                except Exception:
                    continue
                if p.is_file() and p.suffix.lower() in CLIPBOARD_IMAGE_EXTS:
                    try:
                        with Image.open(p) as opened:
                            img = opened.copy()
                        break
                    except Exception:
                        continue

        if img is None or img.width <= 0 or img.height <= 0:
            return None

        orig_size = (img.width, img.height)
        saved = self.save_image(img, prefix="paste")
        return saved, orig_size

    def _prune_old_shots(self) -> None:
        if self.max_history <= 0:
            return
        shots: list[Path] = []
        for pattern in (
            "vic3_*.jpg",
            "vic3_*.jpeg",
            "vic3_*.png",
            "paste_*.jpg",
            "paste_*.jpeg",
            "paste_*.png",
        ):
            shots.extend(self.save_dir.glob(pattern))
        shots.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in shots[self.max_history :]:
            try:
                old.unlink()
            except OSError:
                pass
