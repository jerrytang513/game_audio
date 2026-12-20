"""Offline voice recognizer with hotkey-triggered recording, mic detection, resampling, and hot-switch."""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

_MAPPER_DEVICE_NAMES = frozenset(
    {
        "microsoft sound mapper - input",
        "primary sound capture driver",
        "主声音捕获驱动程序",
        "microsoft 声音映射器 - input",
    }
)

_HOSTAPI_PRIORITY: dict[str, int] = {
    "mme": 0,
    "windows directsound": 1,
    "windows wasapi": 2,
    "windows wdm-ks": 9,
}


@dataclass(frozen=True)
class AudioInputDevice:
    """Normalized representation of a usable microphone input device."""

    index: int
    name: str
    hostapi_name: str
    default_samplerate: int
    max_input_channels: int
    is_default: bool
    label: str


def _normalize_device_name(name: str) -> str:
    return " ".join((name or "").split()).strip().lower()


def _format_mic_label(name: str, is_default: bool, max_chars: int = 28) -> str:
    clean = " ".join((name or "").split()).strip() or "未知麦克风"
    if len(clean) > max_chars:
        clean = clean[: max_chars - 1].rstrip() + "…"
    return f"{clean} (默认)" if is_default else clean


def _hostapi_rank(hostapi_name: str) -> int:
    key = (hostapi_name or "").strip().lower()
    return _HOSTAPI_PRIORITY.get(key, 1)


def _names_refer_to_same_mic(norm_a: str, norm_b: str) -> bool:
    """Match identical device names or Windows MME 31-char truncated prefixes."""
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    shorter, longer = (norm_a, norm_b) if len(norm_a) <= len(norm_b) else (norm_b, norm_a)
    return len(shorter) >= 24 and longer.startswith(shorter)


def select_input_devices(
    devices: Sequence[dict[str, Any]],
    hostapis: Sequence[dict[str, Any]] | None = None,
    default_input_idx: int | None = None,
) -> list[AudioInputDevice]:
    """Filter, deduplicate across Windows host APIs, and prioritize usable microphones.

    - Keeps only devices with `max_input_channels > 0`.
    - Prefers `MME` > `DirectSound` > `WASAPI` > `WDM-KS` for best Windows 16kHz compatibility.
    - Deduplicates identical / MME-31-char-truncated duplicates across host APIs while keeping
      the untruncated display name and preserving the system-default flag.
    - Hides virtual Windows Sound Mapper entries whenever real input devices exist.
    """
    hostapi_list = list(hostapis or [])
    raw_candidates: list[dict[str, Any]] = []

    for idx, dev in enumerate(devices):
        if not isinstance(dev, dict):
            continue
        max_ch = int(dev.get("max_input_channels", 0) or 0)
        name = " ".join(str(dev.get("name", "")).split()).strip()
        if max_ch <= 0 or not name:
            continue
        hostapi_idx = int(dev.get("hostapi", -1) if dev.get("hostapi") is not None else -1)
        hostapi_name = ""
        if 0 <= hostapi_idx < len(hostapi_list) and isinstance(hostapi_list[hostapi_idx], dict):
            hostapi_name = str(hostapi_list[hostapi_idx].get("name", "")).strip()
        default_sr = int(round(float(dev.get("default_samplerate", 16000) or 16000)))
        if default_sr <= 0:
            default_sr = 16000
        raw_candidates.append(
            {
                "index": idx,
                "name": name,
                "norm": _normalize_device_name(name),
                "hostapi_name": hostapi_name,
                "rank": _hostapi_rank(hostapi_name),
                "default_samplerate": default_sr,
                "max_input_channels": max_ch,
                "is_default": (default_input_idx is not None and idx == default_input_idx),
            }
        )

    if not raw_candidates:
        return []

    non_mappers = [c for c in raw_candidates if c["norm"] not in _MAPPER_DEVICE_NAMES]
    pool = non_mappers if non_mappers else raw_candidates

    # Drop WDM-KS entries if any non-WDM-KS entries exist
    non_wdm = [c for c in pool if c["rank"] < 9]
    if non_wdm:
        pool = non_wdm

    # Deduplicate same physical microphone exposed across multiple host APIs
    deduped: list[dict[str, Any]] = []
    for cand in pool:
        matched: dict[str, Any] | None = None
        for existing in deduped:
            if _names_refer_to_same_mic(existing["norm"], cand["norm"]):
                matched = existing
                break
        if matched is None:
            deduped.append(dict(cand))
            continue

        # Merge: prefer lower hostapi rank, keep longest human-readable name & OR is_default
        full_name = cand["name"] if len(cand["name"]) > len(matched["name"]) else matched["name"]
        is_def = bool(matched["is_default"] or cand["is_default"])
        if cand["rank"] < matched["rank"]:
            matched.update(cand)
        matched["name"] = full_name
        matched["norm"] = _normalize_device_name(full_name)
        matched["is_default"] = is_def

    deduped.sort(key=lambda c: (0 if c["is_default"] else 1, c["rank"], c["index"]))

    result: list[AudioInputDevice] = []
    used_labels: set[str] = set()
    for c in deduped:
        label = _format_mic_label(c["name"], bool(c["is_default"]))
        if label in used_labels:
            label = f"{label} #{c['index']}"
        used_labels.add(label)
        result.append(
            AudioInputDevice(
                index=int(c["index"]),
                name=str(c["name"]),
                hostapi_name=str(c["hostapi_name"]),
                default_samplerate=int(c["default_samplerate"]),
                max_input_channels=int(c["max_input_channels"]),
                is_default=bool(c["is_default"]),
                label=label,
            )
        )
    return result


def resolve_input_device(
    devices: Sequence[AudioInputDevice],
    preference: int | str | None,
) -> AudioInputDevice | None:
    """Resolve user preference (`None`/`'auto'`, legacy index, or reboot-safe device name) to a device."""
    if not devices:
        return None

    default_dev = next((d for d in devices if d.is_default), devices[0])
    if preference is None or isinstance(preference, bool):
        return default_dev

    if isinstance(preference, int):
        for dev in devices:
            if dev.index == preference:
                return dev
        return default_dev

    pref_text = str(preference).strip()
    if not pref_text or pref_text.lower() == "auto":
        return default_dev

    pref_norm = _normalize_device_name(pref_text)
    # 1. Exact case-insensitive match
    for dev in devices:
        if _normalize_device_name(dev.name) == pref_norm:
            return dev

    # 2. Prefix / substring match (handles Windows port-prefix shifts after reboot)
    if len(pref_norm) >= 6:
        for dev in devices:
            d_norm = _normalize_device_name(dev.name)
            if pref_norm in d_norm or d_norm in pref_norm:
                return dev

    # 3. Graceful fallback to system default when saved mic is unplugged
    return default_dev


def list_input_devices(force_reinit: bool = False) -> tuple[list[AudioInputDevice], str | None]:
    """Query available microphones via `sounddevice`.

    Pass `force_reinit=True` ONLY when no `sounddevice` input stream is open so
    PortAudio re-enumerates newly plugged or post-reboot Windows microphones.
    """
    try:
        import sounddevice as sd
    except Exception as exc:
        return [], f"音频库 sounddevice 不可用: {exc}"

    try:
        if force_reinit:
            term_fn = getattr(sd, "_terminate", None)
            init_fn = getattr(sd, "_initialize", None)
            if callable(term_fn) and callable(init_fn):
                try:
                    term_fn()
                except Exception:
                    pass
                init_fn()

        raw_devices = list(sd.query_devices())
        try:
            raw_hostapis = list(sd.query_hostapis())
        except Exception:
            raw_hostapis = []

        default_in: int | None = None
        try:
            def_pair = sd.default.device
            if isinstance(def_pair, (list, tuple)) and len(def_pair) >= 1:
                cand = def_pair[0]
            else:
                cand = getattr(def_pair, "input", def_pair)
            if isinstance(cand, int) and cand >= 0:
                default_in = cand
        except Exception:
            default_in = None

        return select_input_devices(raw_devices, raw_hostapis, default_in), None
    except Exception as exc:
        return [], f"枚举麦克风失败: {exc}"


def resample_pcm16_mono(
    pcm_bytes: bytes,
    src_rate: int,
    dst_rate: int,
    channels: int = 1,
) -> bytes:
    """Convert raw int16 PCM (possibly multi-channel / 44.1kHz / 48kHz) into mono `dst_rate` int16 PCM."""
    if not pcm_bytes:
        return b""
    ch = max(1, int(channels))
    s_rate = max(1, int(src_rate))
    d_rate = max(1, int(dst_rate))
    if ch == 1 and s_rate == d_rate:
        return pcm_bytes

    try:
        import numpy as np
    except ImportError:
        import array

        samples_arr = array.array("h")
        samples_arr.frombytes(pcm_bytes)
        if not samples_arr:
            return b""
        if ch > 1:
            n_frames = len(samples_arr) // ch
            if n_frames == 0:
                return b""
            mono_list = [
                sum(samples_arr[i * ch + c] for c in range(ch)) / float(ch)
                for i in range(n_frames)
            ]
        else:
            mono_list = [float(s) for s in samples_arr]

        if s_rate == d_rate:
            out_arr = array.array("h", (max(-32768, min(32767, int(round(v)))) for v in mono_list))
            return out_arr.tobytes()

        src_len = len(mono_list)
        dst_len = max(1, int(round(src_len * float(d_rate) / float(s_rate))))
        if src_len == 1:
            val = max(-32768, min(32767, int(round(mono_list[0]))))
            return array.array("h", [val] * dst_len).tobytes()

        scale = float(src_len) / float(dst_len)
        out_vals: list[int] = []
        last_idx = src_len - 1
        for i in range(dst_len):
            pos = i * scale
            lo = int(pos)
            if lo >= last_idx:
                v = mono_list[last_idx]
            else:
                frac = pos - lo
                v = mono_list[lo] * (1.0 - frac) + mono_list[lo + 1] * frac
            out_vals.append(max(-32768, min(32767, int(round(v)))))
        return array.array("h", out_vals).tobytes()

    samples = np.frombuffer(pcm_bytes, dtype=np.int16)
    if samples.size == 0:
        return b""

    if ch > 1:
        usable = (samples.size // ch) * ch
        if usable == 0:
            return b""
        mono = samples[:usable].reshape(-1, ch).astype(np.float32).mean(axis=1)
    else:
        mono = samples.astype(np.float32)

    if s_rate == d_rate:
        return np.clip(np.rint(mono), -32768, 32767).astype(np.int16).tobytes()

    dst_len = max(1, int(round(mono.size * float(d_rate) / float(s_rate))))
    if mono.size == 1:
        resampled = np.full(dst_len, mono[0], dtype=np.float32)
    else:
        src_x = np.linspace(0.0, 1.0, mono.size, endpoint=False)
        dst_x = np.linspace(0.0, 1.0, dst_len, endpoint=False)
        resampled = np.interp(dst_x, src_x, mono)
    return np.clip(np.rint(resampled), -32768, 32767).astype(np.int16).tobytes()


def normalize_cn_text(text: str) -> str:
    """Remove whitespace from Vosk Chinese token output."""
    return "".join(text.split())


_TRAILING_PUNCT = "。！？，、；：,.!?;: \t\r\n"


def clean_whisper_transcript(text: str, stop_keywords: list[str]) -> str:
    """Clean Whisper Chinese output and strip trailing stop keywords even when punctuated."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return ""
    stripped_tail = cleaned.rstrip(_TRAILING_PUNCT)
    for kw in sorted(stop_keywords, key=len, reverse=True):
        if kw and stripped_tail.endswith(kw):
            stripped_tail = stripped_tail[: -len(kw)].rstrip(_TRAILING_PUNCT)
            return stripped_tail
    return cleaned


def find_keyword(text: str, keywords: list[str]) -> tuple[int, str] | None:
    """Return (earliest_index, matched_keyword) preferring longer keywords on ties."""
    best: tuple[int, str] | None = None
    for kw in sorted(keywords, key=len, reverse=True):
        if not kw:
            continue
        idx = text.find(kw)
        if idx != -1:
            if best is None or idx < best[0]:
                best = (idx, kw)
    return best


@dataclass
class VoiceCommandStateMachine:
    """Pure state machine for voice command detection.

    When `wake_by_voice=False` (default): idle speech is completely ignored (zero false wakes);
    recording is started via the Esc-below `/·` hotkey or UI button, and while recording
    the user can stop via hotkey OR stop_keywords ('结束'), and trigger screenshots via
    screenshot_keywords ('截图') or hotkey.
    """

    start_keywords: list[str]
    stop_keywords: list[str]
    screenshot_keywords: list[str]
    wake_by_voice: bool = False
    recording: bool = False
    recorded_segments: list[str] = field(default_factory=list)
    _screenshot_triggered_in_partial: bool = False
    _start_handled_in_partial: bool = False

    def start_manual_recording(self) -> bool:
        """Start recording via hotkey/button. Returns True if state changed.

        Keeps `_start_handled_in_partial = False` so spoken phrases containing
        '开始' (e.g. '一开始选瑞典怎么玩') are NOT stripped when recording manually.
        """
        if self.recording:
            return False
        self.recording = True
        self.recorded_segments.clear()
        self._start_handled_in_partial = False
        self._screenshot_triggered_in_partial = False
        return True

    def cancel_recording(self) -> bool:
        """Abort current recording silently without emitting a question."""
        if not self.recording:
            return False
        self.recording = False
        self.recorded_segments.clear()
        self._start_handled_in_partial = False
        self._screenshot_triggered_in_partial = False
        return True

    def stop_manual_recording(self, current_partial: str = "") -> str:
        """Stop recording via hotkey/button and return accumulated transcript."""
        if not self.recording:
            return ""
        self.recording = False
        self._start_handled_in_partial = False
        norm_partial = normalize_cn_text(current_partial)
        if norm_partial:
            self.recorded_segments.append(norm_partial)
        result = self._finalize_segments()
        self.recorded_segments.clear()
        return result

    def _finalize_segments(self) -> str:
        text = "".join(self.recorded_segments).strip()
        for kw in sorted(self.stop_keywords, key=len, reverse=True):
            if text.endswith(kw):
                text = text[: -len(kw)].strip()
        return text

    def process_partial(self, raw_partial: str) -> list[tuple[str, str]]:
        """Process streaming partial text for low-latency triggers."""
        actions: list[tuple[str, str]] = []
        text = normalize_cn_text(raw_partial)
        if not text:
            return actions

        if not self.wake_by_voice and not self.recording:
            return actions

        if not self._screenshot_triggered_in_partial:
            shot_hit = find_keyword(text, self.screenshot_keywords)
            if shot_hit is not None:
                self._screenshot_triggered_in_partial = True
                actions.append(("screenshot", shot_hit[1]))

        if self.wake_by_voice and not self.recording and not self._start_handled_in_partial:
            start_hit = find_keyword(text, self.start_keywords)
            if start_hit is not None:
                self.recording = True
                self.recorded_segments.clear()
                self._start_handled_in_partial = True
                actions.append(("start_record", start_hit[1]))

        return actions

    def process_final(self, raw_final: str) -> list[tuple[str, str]]:
        """Process a finalized utterance from the recognizer."""
        actions: list[tuple[str, str]] = []
        text = normalize_cn_text(raw_final)

        was_shot_handled = self._screenshot_triggered_in_partial
        was_start_handled = self._start_handled_in_partial
        self._screenshot_triggered_in_partial = False
        self._start_handled_in_partial = False

        if not text:
            return actions

        if not self.wake_by_voice and not self.recording:
            return actions

        if not was_shot_handled:
            shot_hit = find_keyword(text, self.screenshot_keywords)
            if shot_hit is not None:
                actions.append(("screenshot", shot_hit[1]))

        if not self.recording:
            if not self.wake_by_voice:
                return actions
            start_hit = find_keyword(text, self.start_keywords)
            if start_hit is None:
                return actions
            self.recording = True
            self.recorded_segments.clear()
            if not was_start_handled:
                actions.append(("start_record", start_hit[1]))
            remainder = text[start_hit[0] + len(start_hit[1]) :]
        else:
            start_hit = (
                find_keyword(text, self.start_keywords)
                if (self.wake_by_voice and was_start_handled)
                else None
            )
            if start_hit is not None:
                remainder = text[start_hit[0] + len(start_hit[1]) :]
            else:
                remainder = text

        stop_hit = find_keyword(remainder, self.stop_keywords)
        if stop_hit is not None:
            before_stop = remainder[: stop_hit[0]]
            if before_stop:
                self.recorded_segments.append(before_stop)
            question = self._finalize_segments()
            self.recording = False
            self.recorded_segments.clear()
            actions.append(("stop_record", question))
        else:
            if remainder:
                self.recorded_segments.append(remainder)

        return actions


def ensure_vosk_model(
    model_dir: Path,
    model_url: str,
    on_status: Callable[[str], None] | None = None,
) -> Path:
    """Download and extract the compact Chinese Vosk model (~42MB) if not present."""
    if model_dir.exists() and any(model_dir.iterdir()):
        return model_dir

    notify = on_status or (lambda _m: None)
    model_dir.parent.mkdir(parents=True, exist_ok=True)
    zip_path = model_dir.parent / f"{model_dir.name}.zip"

    notify("首次运行：正在下载轻量中文离线语音模型 (~42MB)...")

    def _reporthook(block_num: int, block_size: int, total_size: int) -> None:
        if total_size > 0 and block_num % 40 == 0:
            pct = min(100, int(block_num * block_size * 100 / total_size))
            notify(f"正在下载离线语音模型... {pct}%")

    urllib.request.urlretrieve(model_url, zip_path, reporthook=_reporthook)
    notify("下载完成，正在解压语音模型...")

    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(model_dir.parent)
    try:
        zip_path.unlink()
    except OSError:
        pass

    notify("离线语音模型准备就绪！")
    return model_dir


class VoiceListener:
    """Offline microphone recognizer using sounddevice + Vosk + faster-whisper (high-accuracy Chinese).

    Supports automatic PortAudio re-initialization (post-reboot / USB replug recovery),
    multi-device hot-switching, native sample-rate fallback with transparent 16kHz resampling,
    and a live non-recording mic level check after detection or switching.
    """

    def __init__(
        self,
        voice_cfg: dict[str, Any],
        model_dir: Path,
        on_start_record: Callable[[], None],
        on_stop_record: Callable[[str], None],
        on_screenshot: Callable[[], None],
        on_partial_text: Callable[[str], None],
        on_level: Callable[[float], None],
        on_status: Callable[[str], None],
        on_cancel_record: Callable[[], None] | None = None,
        on_transcribing: Callable[[], None] | None = None,
        on_mic_state: Callable[[AudioInputDevice | None, list[AudioInputDevice], str], None] | None = None,
    ) -> None:
        self.cfg = voice_cfg
        self.model_dir = model_dir
        self.on_start_record = on_start_record
        self.on_stop_record = on_stop_record
        self.on_screenshot = on_screenshot
        self.on_partial_text = on_partial_text
        self.on_level = on_level
        self.on_status = on_status
        self.on_cancel_record = on_cancel_record or (lambda: None)
        self.on_transcribing = on_transcribing or (lambda: None)
        self.on_mic_state = on_mic_state or (lambda _dev, _devs, _msg: None)

        self.sample_rate = int(voice_cfg.get("sample_rate", 16000))
        self.engine = str(voice_cfg.get("engine", "faster-whisper")).strip().lower()
        self.wake_by_voice = bool(voice_cfg.get("wake_by_voice", False))
        self.max_record_seconds = float(voice_cfg.get("max_record_seconds", 30))
        self.whisper_model_size = str(voice_cfg.get("whisper_model_size", "small")).strip() or "small"
        self.whisper_device = str(voice_cfg.get("whisper_device", "cpu")).strip().lower() or "cpu"
        self.whisper_compute_type = str(voice_cfg.get("whisper_compute_type", "int8")).strip().lower() or "int8"
        self.whisper_beam_size = max(1, int(voice_cfg.get("whisper_beam_size", 3)))
        self.whisper_vad_filter = bool(voice_cfg.get("whisper_vad_filter", True))
        self._max_pcm_bytes = int(self.sample_rate * 2 * max(self.max_record_seconds + 2.0, 10.0))

        self.sm = VoiceCommandStateMachine(
            start_keywords=list(voice_cfg.get("start_keywords", ["开始"])),
            stop_keywords=list(voice_cfg.get("stop_keywords", ["结束"])),
            screenshot_keywords=list(voice_cfg.get("screenshot_keywords", ["截图"])),
            wake_by_voice=self.wake_by_voice,
        )

        self._audio_q: queue.Queue[bytes] = queue.Queue()
        self._stop_event = threading.Event()
        self._reload_event = threading.Event()
        self._user_paused = not bool(voice_cfg.get("enabled", True))
        self._need_recognizer_reset = False
        self._thread: threading.Thread | None = None
        self._record_started_at: float = 0.0
        self._last_partial: str = ""
        self._pcm_buffer: bytearray = bytearray()
        self._lock = threading.Lock()
        self._whisper_lock = threading.Lock()
        self._whisper_model: Any = None
        self._whisper_unavailable: bool = False
        self._whisper_active_device: str = self.whisper_device
        self._whisper_prompt: str = str(
            voice_cfg.get(
                "whisper_initial_prompt",
                "请使用简体中文并加标点。维多利亚3 游戏术语：建筑部门、生活水平、利益集团、法律、赤字、关税、市场、省份、贸易中心、瑞典、普鲁士。",
            )
        )

        self._input_device_pref: int | str | None = voice_cfg.get("input_device")
        self._active_device: AudioInputDevice | None = None
        self._available_devices: list[AudioInputDevice] = []
        self._force_reinit_requested: bool = False
        self._mic_test_until: float = 0.0

    def set_whisper_prompt(self, prompt: str) -> None:
        """Update Whisper terminology prompt when switching game mode."""
        if prompt and prompt.strip():
            with self._lock:
                self._whisper_prompt = prompt.strip()

    @property
    def paused(self) -> bool:
        """Whether the user explicitly paused voice listening."""
        return self._user_paused

    @property
    def is_recording(self) -> bool:
        return self.sm.recording

    @property
    def active_device(self) -> AudioInputDevice | None:
        return self._active_device

    @property
    def available_devices(self) -> list[AudioInputDevice]:
        return list(self._available_devices)

    def _drain_audio_queue(self) -> None:
        while True:
            try:
                self._audio_q.get_nowait()
            except queue.Empty:
                break

    def _flush_audio_queue_into_pcm(self) -> None:
        """Drain remaining queued microphone frames into `_pcm_buffer` so tail words aren't clipped."""
        while True:
            try:
                chunk = self._audio_q.get_nowait()
            except queue.Empty:
                break
            if chunk and len(self._pcm_buffer) < self._max_pcm_bytes:
                remaining = self._max_pcm_bytes - len(self._pcm_buffer)
                self._pcm_buffer.extend(chunk[:remaining])

    def set_paused(self, paused: bool) -> None:
        """Pause or resume voice recognition by user action. Aborts any active recording cleanly."""
        cancelled = False
        with self._lock:
            self._user_paused = paused
            if paused:
                cancelled = self.sm.cancel_recording()
                self._last_partial = ""
                self._pcm_buffer.clear()
                self._need_recognizer_reset = True
                self._drain_audio_queue()
        if cancelled:
            self.on_cancel_record()

    def set_input_device(self, device_pref: int | str | None, test_seconds: float = 4.0) -> None:
        """Hot-switch active microphone (`None`/`'auto'` or saved name) and run a brief level check."""
        cancelled = False
        with self._lock:
            self._input_device_pref = device_pref
            if self.sm.recording:
                cancelled = self.sm.cancel_recording()
                self._last_partial = ""
                self._pcm_buffer.clear()
                self._need_recognizer_reset = True
                self._drain_audio_queue()
            if test_seconds > 0:
                self._mic_test_until = max(self._mic_test_until, time.monotonic() + float(test_seconds))
        if cancelled:
            self.on_cancel_record()
        self._reload_event.set()

    def redetect_microphones(self, test_seconds: float = 5.0) -> None:
        """Force PortAudio device table refresh, reopen the best microphone, and show live level meter."""
        cancelled = False
        with self._lock:
            self._force_reinit_requested = True
            if self.sm.recording:
                cancelled = self.sm.cancel_recording()
                self._last_partial = ""
                self._pcm_buffer.clear()
                self._need_recognizer_reset = True
                self._drain_audio_queue()
            if test_seconds > 0:
                self._mic_test_until = max(self._mic_test_until, time.monotonic() + float(test_seconds))
        if cancelled:
            self.on_cancel_record()
        self._reload_event.set()
        if self._thread is None or not self._thread.is_alive():
            self.start()

    def toggle_manual_recording(self) -> None:
        """Toggle recording via hotkey (Esc-below `/·` key) or UI button."""
        if (
            not self.sm.recording
            and self._thread is not None
            and self._thread.is_alive()
            and self._active_device is None
        ):
            self.on_status("⚠️ 当前未检测到可用麦克风，正在重新扫描设备...")
            self.redetect_microphones(test_seconds=4.0)
            return

        action: str | None = None
        text_to_send = ""
        pcm_copy = b""
        with self._lock:
            if not self.sm.recording:
                self._need_recognizer_reset = True
                self._drain_audio_queue()
                self.sm.start_manual_recording()
                self._record_started_at = time.monotonic()
                self._pcm_buffer.clear()
                self._last_partial = ""
                action = "start"
            else:
                self._flush_audio_queue_into_pcm()
                text_to_send = self.sm.stop_manual_recording(self._last_partial)
                self._last_partial = ""
                pcm_copy = bytes(self._pcm_buffer)
                self._pcm_buffer.clear()
                self._need_recognizer_reset = True
                action = "stop"

        if action == "start":
            self.on_start_record()
        elif action == "stop":
            self._emit_question(text_to_send, pcm_copy)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._reload_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._reload_event.set()

    def _should_use_whisper(self, pcm_bytes: bytes) -> bool:
        min_bytes = int(self.sample_rate * 2 * 0.2)
        return (
            self.engine == "faster-whisper"
            and not self._whisper_unavailable
            and len(pcm_bytes) >= min_bytes
        )

    def _emit_question(self, vosk_text: str, pcm_bytes: bytes) -> None:
        if not self._should_use_whisper(pcm_bytes):
            self.on_stop_record(vosk_text)
            return

        # Run Whisper transcription off the UI/audio thread so the window never freezes
        self.on_transcribing()

        def _worker() -> None:
            final_text = vosk_text
            try:
                whisper_text = self._transcribe_whisper(pcm_bytes)
                if whisper_text:
                    final_text = whisper_text
            except ImportError:
                self._whisper_unavailable = True
                self.on_status("未安装 faster-whisper，已自动回退到 Vosk 识别")
            except Exception as exc:
                self.on_status(f"Whisper 识别回退到 Vosk: {exc}")
            self.on_stop_record(final_text)

        threading.Thread(target=_worker, daemon=True).start()

    def _ensure_whisper_model(self, force_cpu: bool = False) -> Any:
        """Load and cache the `faster-whisper` model (must be called under `self._whisper_lock`)."""
        from faster_whisper import WhisperModel

        if self._whisper_model is not None and not force_cpu:
            return self._whisper_model

        size = self.whisper_model_size
        device = "cpu" if force_cpu else self.whisper_device
        compute_type = "int8" if device == "cpu" else self.whisper_compute_type

        self.on_status(f"正在加载高精度语音模型 Whisper ({size} / {device})，首次运行将自动下载...")
        try:
            self._whisper_model = WhisperModel(size, device=device, compute_type=compute_type)
            self._whisper_active_device = device
        except Exception as exc:
            if device != "cpu":
                self.on_status(f"Whisper {device} 不可用，自动切换 CPU int8 模式...")
                self._whisper_model = WhisperModel(size, device="cpu", compute_type="int8")
                self._whisper_active_device = "cpu"
            else:
                raise exc

        if self._active_device is not None:
            self.on_status(
                f"高精度语音就绪 (Whisper {size} · {self._active_device.label})：按 Esc 下方「` / ·」键开始或结束录音"
                if not self.wake_by_voice
                else f"高精度语音就绪 (Whisper {size})：说「开始」「结束」「截图」或按 Esc 下方 ` 键"
            )
        return self._whisper_model

    def _prewarm_whisper_async(self) -> None:
        if self.engine != "faster-whisper" or self._whisper_unavailable:
            return

        def _warm() -> None:
            try:
                with self._whisper_lock:
                    if not self._stop_event.is_set() and self._whisper_model is None:
                        self._ensure_whisper_model()
            except ImportError:
                self._whisper_unavailable = True
                self.on_status("未检测到 faster-whisper，当前使用内置 Vosk 离线识别")
            except Exception as exc:
                self.on_status(f"Whisper 后台预加载失败（将回退 Vosk）: {exc}")

        threading.Thread(target=_warm, daemon=True).start()

    def _run_whisper_decode(self, model: Any, audio: Any, prompt: str, use_vad: bool) -> str:
        kwargs: dict[str, Any] = {
            "language": "zh",
            "beam_size": self.whisper_beam_size,
            "initial_prompt": prompt,
            "condition_on_previous_text": False,
            "vad_filter": use_vad,
        }
        if use_vad:
            kwargs["vad_parameters"] = {
                "min_silence_duration_ms": 300,
                "speech_pad_ms": 250,
            }
        segments, _info = model.transcribe(audio, **kwargs)
        return "".join(seg.text for seg in segments).strip()

    def _transcribe_whisper(self, pcm_bytes: bytes) -> str:
        import numpy as np

        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        duration_sec = len(audio) / float(self.sample_rate) if self.sample_rate > 0 else 0.0
        with self._lock:
            prompt = self._whisper_prompt

        with self._whisper_lock:
            model = self._ensure_whisper_model()
            try:
                raw_text = self._run_whisper_decode(model, audio, prompt, self.whisper_vad_filter)
            except Exception:
                if self._whisper_active_device != "cpu":
                    # Runtime CUDA/cuDNN DLL failure fallback to safe CPU int8
                    model = self._ensure_whisper_model(force_cpu=True)
                    raw_text = self._run_whisper_decode(model, audio, prompt, self.whisper_vad_filter)
                else:
                    raise

            # If aggressive VAD stripped a short utterance, retry once without VAD
            if not raw_text and self.whisper_vad_filter and duration_sec >= 0.4:
                raw_text = self._run_whisper_decode(model, audio, prompt, False)

        return clean_whisper_transcript(raw_text, self.sm.stop_keywords)

    def _open_stream_for_device(
        self,
        sd: Any,
        dev: AudioInputDevice,
        on_pcm: Callable[[bytes, int, int], None],
    ) -> tuple[Any, int, int]:
        """Try opening `RawInputStream` at 16kHz mono first, falling back to native rate/channels."""
        rates: list[int] = [self.sample_rate]
        if dev.default_samplerate > 0 and dev.default_samplerate != self.sample_rate:
            rates.append(dev.default_samplerate)
        for fallback_sr in (48000, 44100):
            if fallback_sr not in rates:
                rates.append(fallback_sr)

        channels_list: list[int] = [1]
        if dev.max_input_channels >= 2:
            channels_list.append(2)

        last_exc: Exception | None = None
        for ch in channels_list:
            for rate in rates:
                blocksize = max(1024, int(round(rate * 0.2)))

                def _make_cb(cur_rate: int, cur_ch: int) -> Callable[..., None]:
                    def _cb(indata: Any, _frames: int, _time_info: Any, status: Any) -> None:
                        if status:
                            return
                        on_pcm(bytes(indata), cur_rate, cur_ch)

                    return _cb

                stream_cand: Any = None
                try:
                    stream_cand = sd.RawInputStream(
                        samplerate=rate,
                        blocksize=blocksize,
                        device=dev.index,
                        dtype="int16",
                        channels=ch,
                        callback=_make_cb(rate, ch),
                    )
                    stream_cand.start()
                    return stream_cand, rate, ch
                except Exception as exc:
                    if stream_cand is not None:
                        try:
                            stream_cand.close()
                        except Exception:
                            pass
                    last_exc = exc
        raise last_exc or RuntimeError(f"无法打开麦克风 {dev.name}")

    def _run_loop(self) -> None:
        try:
            import numpy as np
            import sounddevice as sd
            from vosk import KaldiRecognizer, Model, SetLogLevel

            SetLogLevel(-1)
            model_path = ensure_vosk_model(
                self.model_dir,
                str(self.cfg.get("vosk_model_url", "")),
                on_status=self.on_status,
            )
            model = Model(str(model_path))
            recognizer = KaldiRecognizer(model, self.sample_rate)
            recognizer.SetWords(False)
        except Exception as exc:
            self.on_status(f"语音引擎初始化失败（仍可使用打字输入）: {exc}")
            return

        if self.engine == "faster-whisper":
            self._prewarm_whisper_async()

        def _on_raw_pcm(raw_pcm: bytes, src_rate: int, src_ch: int) -> None:
            now = time.monotonic()
            testing = now < self._mic_test_until
            capturing = self.wake_by_voice or self.sm.recording
            if not capturing and not testing:
                self.on_level(0.0)
                return

            pcm16 = resample_pcm16_mono(raw_pcm, src_rate, self.sample_rate, src_ch)
            if not pcm16:
                return
            if capturing:
                self._audio_q.put(pcm16)
            samples = np.frombuffer(pcm16, dtype=np.int16)
            if samples.size > 0:
                rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 32768.0
                self.on_level(min(1.0, rms * 6.0))

        # Resilient outer loop: survives post-reboot missing mic, USB replug, and hot-switches
        while not self._stop_event.is_set():
            with self._lock:
                self._reload_event.clear()
                force_reinit = self._force_reinit_requested
                self._force_reinit_requested = False
                pref = self._input_device_pref

            devices, list_err = list_input_devices(force_reinit=force_reinit)
            self._available_devices = list(devices)

            if list_err or not devices:
                self._active_device = None
                self.on_level(0.0)
                err_msg = list_err or "未检测到可用麦克风（请检查插口或 Windows 隐私权限，点「🔄 检测」重试）"
                self.on_mic_state(None, [], err_msg)
                self.on_status(err_msg)
                # Auto-retry with PortAudio refresh every 5s (or immediately on manual click)
                woke = self._reload_event.wait(timeout=5.0)
                if not woke and not self._stop_event.is_set():
                    with self._lock:
                        self._force_reinit_requested = True
                continue

            primary_dev = resolve_input_device(devices, pref)
            is_auto = pref is None or (isinstance(pref, str) and (not pref.strip() or pref.strip().lower() == "auto"))
            candidates: list[AudioInputDevice] = []
            if primary_dev is not None:
                candidates.append(primary_dev)
            if is_auto:
                for d in devices:
                    if d not in candidates:
                        candidates.append(d)

            stream: Any = None
            opened_dev: AudioInputDevice | None = None
            opened_rate = self.sample_rate
            open_err: Exception | None = None

            for cand in candidates:
                try:
                    stream, opened_rate, _opened_ch = self._open_stream_for_device(sd, cand, _on_raw_pcm)
                    opened_dev = cand
                    break
                except Exception as exc:
                    open_err = exc

            if stream is None or opened_dev is None:
                self._active_device = None
                self.on_level(0.0)
                err_msg = f"麦克风打开失败（可在下拉框切换其他麦克风或点「🔄 检测」）: {open_err}"
                self.on_mic_state(None, devices, err_msg)
                self.on_status(err_msg)
                woke = self._reload_event.wait(timeout=5.0)
                if not woke and not self._stop_event.is_set():
                    with self._lock:
                        self._force_reinit_requested = True
                continue

            self._active_device = opened_dev
            rate_note = f" ({opened_rate // 1000}kHz→16kHz)" if opened_rate != self.sample_rate else ""
            if time.monotonic() < self._mic_test_until:
                mic_msg = f"🎤 麦克风已就绪：{opened_dev.label}{rate_note} · 说话可看上方音量条"
            else:
                mic_msg = f"🎤 已连接 {opened_dev.label}{rate_note} · 按 Esc 下方「` / ·」键提问"
            self.on_mic_state(opened_dev, devices, mic_msg)
            self.on_status(mic_msg)

            try:
                while not self._stop_event.is_set() and not self._reload_event.is_set():
                    try:
                        data = self._audio_q.get(timeout=0.15)
                    except queue.Empty:
                        self._check_record_timeout()
                        continue

                    if self._user_paused or (not self.wake_by_voice and not self.sm.recording):
                        with self._lock:
                            if self._need_recognizer_reset:
                                recognizer.Reset()
                                self._need_recognizer_reset = False
                        continue

                    pending_actions: list[tuple[str, str, bytes]] = []
                    partial_to_show: str | None = None

                    with self._lock:
                        if self._need_recognizer_reset:
                            recognizer.Reset()
                            self._need_recognizer_reset = False

                        if not self.wake_by_voice and not self.sm.recording:
                            continue

                        if self.sm.recording and len(self._pcm_buffer) < self._max_pcm_bytes:
                            remaining = self._max_pcm_bytes - len(self._pcm_buffer)
                            self._pcm_buffer.extend(data[:remaining])

                        if recognizer.AcceptWaveform(data):
                            res = json.loads(recognizer.Result())
                            final_text = res.get("text", "")
                            self._last_partial = ""
                            actions = self.sm.process_final(final_text)
                        else:
                            partial = json.loads(recognizer.PartialResult()).get("partial", "")
                            self._last_partial = partial
                            if self.sm.recording and partial:
                                partial_to_show = normalize_cn_text(partial)
                            actions = self.sm.process_partial(partial)

                        for action, payload in actions:
                            if action == "start_record":
                                self._record_started_at = time.monotonic()
                                self._pcm_buffer.clear()
                                pending_actions.append((action, payload, b""))
                            elif action == "stop_record":
                                self._flush_audio_queue_into_pcm()
                                pcm_copy = bytes(self._pcm_buffer)
                                self._pcm_buffer.clear()
                                self._need_recognizer_reset = True
                                pending_actions.append((action, payload, pcm_copy))
                            else:
                                pending_actions.append((action, payload, b""))

                    if partial_to_show:
                        self.on_partial_text(partial_to_show)
                    for action, payload, pcm_copy in pending_actions:
                        if action == "screenshot":
                            self.on_screenshot()
                        elif action == "start_record":
                            self.on_start_record()
                        elif action == "stop_record":
                            self._emit_question(payload, pcm_copy)

                    self._check_record_timeout()
            except Exception as exc:
                self.on_status(f"麦克风连接中断，正在重试: {exc}")
                with self._lock:
                    self._force_reinit_requested = True
            finally:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
                self.on_level(0.0)

    def _check_record_timeout(self) -> None:
        timed_out_text: str | None = None
        pcm_copy = b""
        with self._lock:
            if (
                self.sm.recording
                and self._record_started_at > 0
                and (time.monotonic() - self._record_started_at) >= self.max_record_seconds
            ):
                self._flush_audio_queue_into_pcm()
                timed_out_text = self.sm.stop_manual_recording(self._last_partial)
                self._last_partial = ""
                pcm_copy = bytes(self._pcm_buffer)
                self._pcm_buffer.clear()
                self._need_recognizer_reset = True
        if timed_out_text is not None:
            self._emit_question(timed_out_text, pcm_copy)
