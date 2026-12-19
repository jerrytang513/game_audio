"""Gentle synthesized audio cues and multi-engine Chinese TTS voice speaker.

Features:
- Soft sine/harmonic chime synthesis (raised-cosine / Hann envelope, zero clicks,
  never falls back to harsh square-wave ``winsound.Beep``).
- Works with ``numpy`` + ``sounddevice`` for low-latency playback, and gracefully
  falls back to pure-Python waveform generation when ``numpy`` is absent (e.g.,
  lightweight CI/unit-test environments) and silent degradation when no audio
  output device is available.
- Multi-engine Chinese TTS via ``VoiceSpeaker`` (aliased as ``LocalTTS`` for
  backward compatibility):
    * ``"edge"``: Microsoft Edge Neural TTS (``edge-tts``, free, natural Chinese
      voices like ``zh-CN-XiaoxiaoNeural``), played via native Windows MCI
      (``winmm.dll`` ``mciSendStringW``, zero external dependencies, instant stop),
      with ``miniaudio``/``av`` + ``sounddevice`` and CLI fallbacks.
    * ``"sapi"``: Offline Windows SAPI5 TTS via ``pyttsx3`` (zero network/latency).
    * ``"auto"``: Prefers ``edge-tts`` and seamlessly degrades to ``sapi`` when
      ``edge-tts`` is not installed, offline, timed out, or unavailable.
- Echo suppression callback ``on_speaking_changed(bool)`` so the microphone
  listener pauses while AI is speaking, plus race-free ``interrupt()`` to cut
  off playback immediately when the user speaks or presses a hotkey.
"""

from __future__ import annotations

import array
import asyncio
import ctypes
import io
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Sequence

try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover - pure-Python fallback tested in bare VMs
    _np = None

# ---- Public Defaults & Voice Catalog ----

DEFAULT_CUE_VOLUME: float = 0.18
DEFAULT_CUE_SAMPLE_RATE: int = 44100

DEFAULT_TTS_ENGINE: str = "auto"
DEFAULT_EDGE_VOICE: str = "zh-CN-XiaoxiaoNeural"
DEFAULT_EDGE_RATE: str = "+10%"
DEFAULT_EDGE_VOLUME: str = "+0%"
DEFAULT_EDGE_TIMEOUT: float = 10.0
DEFAULT_SAPI_RATE: int = 195
DEFAULT_SAPI_VOLUME: float = 0.9

VALID_TTS_ENGINES: tuple[str, ...] = ("edge", "sapi", "auto")

EDGE_CHINESE_VOICES: dict[str, str] = {
    "zh-CN-XiaoxiaoNeural": "晓晓（温柔自然女声，默认推荐）",
    "zh-CN-YunxiNeural": "云希（清朗年轻男声，游戏搭子感）",
    "zh-CN-XiaoyiNeural": "晓伊（活泼明快女声）",
    "zh-CN-YunjianNeural": "云健（沉稳解说男声，策略参谋感）",
    "zh-CN-YunyangNeural": "云扬（新闻播报风格男声）",
    "zh-CN-liaoning-XiaobeiNeural": "晓北（东北方言趣味女声）",
}

# ---- Gentle Chime Synthesis ----

# Each cue spec: (cue_gain, notes)
# Each note: (freq_hz, start_s, duration_s, note_weight, attack_ratio, decay_k, harmonics)
# Each harmonic: (freq_multiplier, amplitude_weight, extra_decay_k)
_WARM_CHIME_HARMONICS: tuple[tuple[float, float, float], ...] = (
    (1.0, 1.0, 0.0),
    (2.0, 0.14, 3.0),
    (3.0, 0.03, 5.0),
)
_CRISP_TAP_HARMONICS: tuple[tuple[float, float, float], ...] = (
    (1.0, 1.0, 0.0),
    (2.0, 0.08, 4.0),
)
_MELLOW_LOW_HARMONICS: tuple[tuple[float, float, float], ...] = (
    (1.0, 1.0, 0.0),
    (2.0, 0.06, 2.5),
)

_CUE_SPECS: dict[
    str,
    tuple[
        float,
        tuple[tuple[float, float, float, float, float, float, tuple[tuple[float, float, float], ...]], ...],
    ],
] = {
    # Rising warm marimba/water-drop two-tone: C5 (523.25Hz) -> E5 (659.25Hz), ~140ms
    "start": (
        1.0,
        (
            (523.25, 0.000, 0.075, 0.85, 0.18, 2.2, _WARM_CHIME_HARMONICS),
            (659.25, 0.055, 0.085, 1.00, 0.18, 2.2, _WARM_CHIME_HARMONICS),
        ),
    ),
    # Falling gentle confirmation two-tone: E5 (659.25Hz) -> C5 (523.25Hz), ~140ms
    "stop": (
        0.90,
        (
            (659.25, 0.000, 0.075, 0.90, 0.18, 2.2, _WARM_CHIME_HARMONICS),
            (523.25, 0.055, 0.085, 1.00, 0.18, 2.4, _WARM_CHIME_HARMONICS),
        ),
    ),
    # Crisp yet delicate high tap / soft camera click: A5 (880Hz), ~75ms, quieter
    "screenshot": (
        0.65,
        (
            (880.00, 0.000, 0.075, 1.00, 0.10, 3.2, _CRISP_TAP_HARMONICS),
        ),
    ),
    # Low mellow non-harsh double thud: A3 (220Hz) x2, ~205ms
    "error": (
        0.80,
        (
            (220.00, 0.000, 0.080, 1.00, 0.20, 1.8, _MELLOW_LOW_HARMONICS),
            (220.00, 0.115, 0.090, 0.92, 0.20, 1.8, _MELLOW_LOW_HARMONICS),
        ),
    ),
}

_cue_playback_lock = threading.Lock()


def _empty_float32() -> Any:
    if _np is not None:
        return _np.zeros(0, dtype=_np.float32)
    return array.array("f")


def _synthesize_cue_numpy(
    cue_gain: float,
    notes: Sequence[tuple[float, float, float, float, float, float, tuple[tuple[float, float, float], ...]]],
    sample_rate: int,
    volume: float,
) -> Any:
    np = _np
    total_samples = max(
        int(round((start_s + dur_s) * sample_rate)) for (_f, start_s, dur_s, *_rest) in notes
    )
    total_samples = max(2, total_samples)
    if volume <= 0.0:
        return np.zeros(total_samples, dtype=np.float32)

    mix = np.zeros(total_samples, dtype=np.float64)
    two_pi = 2.0 * math.pi

    for freq_hz, start_s, dur_s, weight, attack_ratio, decay_k, harmonics in notes:
        start_idx = max(0, int(round(start_s * sample_rate)))
        n = max(2, int(round(dur_s * sample_rate)))
        end_idx = min(total_samples, start_idx + n)
        n = end_idx - start_idx
        if n < 2:
            continue

        u = np.linspace(0.0, 1.0, n, dtype=np.float64)
        t = np.arange(n, dtype=np.float64) / float(sample_rate)

        a = min(0.5, max(0.05, float(attack_ratio)))
        attack_mask = u <= a
        env = np.empty(n, dtype=np.float64)
        env[attack_mask] = 0.5 * (1.0 - np.cos(math.pi * (u[attack_mask] / a)))
        v = (u[~attack_mask] - a) / (1.0 - a)
        env[~attack_mask] = 0.5 * (1.0 + np.cos(math.pi * v)) * np.exp(-decay_k * v)
        env[0] = 0.0
        env[-1] = 0.0

        osc = np.zeros(n, dtype=np.float64)
        for mult, h_weight, h_decay in harmonics:
            h_env = np.exp(-h_decay * u) if h_decay > 0.0 else 1.0
            osc += h_weight * h_env * np.sin(two_pi * (freq_hz * mult) * t)

        mix[start_idx:end_idx] += weight * osc * env

    peak = float(np.max(np.abs(mix))) if mix.size else 0.0
    if peak > 0.0:
        target_peak = min(1.0, volume * cue_gain)
        mix *= target_peak / peak

    # Guarantee exact zero endpoints to eliminate any speaker click/pop.
    mix[0] = 0.0
    mix[-1] = 0.0
    np.clip(mix, -1.0, 1.0, out=mix)
    return mix.astype(np.float32)


def _synthesize_cue_pure_python(
    cue_gain: float,
    notes: Sequence[tuple[float, float, float, float, float, float, tuple[tuple[float, float, float], ...]]],
    sample_rate: int,
    volume: float,
) -> array.array:
    total_samples = max(
        int(round((start_s + dur_s) * sample_rate)) for (_f, start_s, dur_s, *_rest) in notes
    )
    total_samples = max(2, total_samples)
    if volume <= 0.0:
        return array.array("f", [0.0]) * total_samples

    mix = [0.0] * total_samples
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / float(sample_rate)

    for freq_hz, start_s, dur_s, weight, attack_ratio, decay_k, harmonics in notes:
        start_idx = max(0, int(round(start_s * sample_rate)))
        n = max(2, int(round(dur_s * sample_rate)))
        end_idx = min(total_samples, start_idx + n)
        n = end_idx - start_idx
        if n < 2:
            continue

        a = min(0.5, max(0.05, float(attack_ratio)))
        inv_nm1 = 1.0 / float(n - 1)
        inv_a = 1.0 / a
        inv_1ma = 1.0 / (1.0 - a)

        for i in range(n):
            if i == 0 or i == n - 1:
                continue
            u = i * inv_nm1
            if u <= a:
                env = 0.5 * (1.0 - math.cos(math.pi * u * inv_a))
            else:
                v = (u - a) * inv_1ma
                env = 0.5 * (1.0 + math.cos(math.pi * v)) * math.exp(-decay_k * v)

            t = i * inv_sr
            osc = 0.0
            for mult, h_weight, h_decay in harmonics:
                h_env = math.exp(-h_decay * u) if h_decay > 0.0 else 1.0
                osc += h_weight * h_env * math.sin(two_pi * (freq_hz * mult) * t)

            mix[start_idx + i] += weight * osc * env

    peak = max((abs(x) for x in mix), default=0.0)
    if peak > 0.0:
        scale = min(1.0, volume * cue_gain) / peak
        mix = [max(-1.0, min(1.0, x * scale)) for x in mix]

    mix[0] = 0.0
    mix[-1] = 0.0
    return array.array("f", mix)


def synthesize_cue(
    kind: str,
    sample_rate: int = DEFAULT_CUE_SAMPLE_RATE,
    volume: float = DEFAULT_CUE_VOLUME,
) -> Any:
    """Synthesize a soft, click-free audio cue waveform.

    Parameters
    ----------
    kind:
        One of ``"start"``, ``"stop"``, ``"screenshot"``, ``"error"``.
        Unknown cue kinds return an empty float32 sequence.
    sample_rate:
        Output sample rate in Hz (default ``44100``).
    volume:
        Peak gain clamped to ``[0.0, 1.0]`` (default ``0.18``).

    Returns
    -------
    ``numpy.ndarray`` (``dtype=float32``) when ``numpy`` is installed, otherwise
    ``array.array('f')`` with identical values in ``[-1.0, 1.0]``.
    """
    spec = _CUE_SPECS.get(str(kind).strip().lower())
    if spec is None or int(sample_rate) <= 0:
        return _empty_float32()

    sr = int(sample_rate)
    vol_raw = float(volume)
    if math.isnan(vol_raw) or vol_raw <= 0.0:
        vol = 0.0
    elif math.isinf(vol_raw):
        vol = 1.0
    else:
        vol = min(1.0, vol_raw)
    cue_gain, notes = spec

    if _np is not None:
        return _synthesize_cue_numpy(cue_gain, notes, sr, vol)
    return _synthesize_cue_pure_python(cue_gain, notes, sr, vol)


def _play_waveform_sounddevice(
    kind: str,
    sample_rate: int = DEFAULT_CUE_SAMPLE_RATE,
    volume: float = DEFAULT_CUE_VOLUME,
) -> bool:
    """Play a synthesized cue via sounddevice. Returns True on success, never raises."""
    try:
        import sounddevice as sd  # type: ignore
    except Exception:
        return False

    wave = synthesize_cue(kind, sample_rate=sample_rate, volume=volume)
    if len(wave) == 0:
        return False

    # sounddevice expects a numpy array (or buffer); convert if needed.
    if _np is not None and not isinstance(wave, _np.ndarray):
        wave = _np.asarray(wave, dtype=_np.float32)

    with _cue_playback_lock:
        try:
            sd.play(wave, samplerate=sample_rate, blocking=False)
            return True
        except Exception:
            # Retry once with the default output device's native sample rate if different.
            try:
                dev_info = sd.query_devices(kind="output")
                native_sr = int(round(float(dev_info.get("default_samplerate", 0))))
                if native_sr > 0 and native_sr != sample_rate:
                    alt_wave = synthesize_cue(kind, sample_rate=native_sr, volume=volume)
                    if len(alt_wave) > 0:
                        sd.play(alt_wave, samplerate=native_sr, blocking=False)
                        return True
            except Exception:
                pass
            return False


def play_cue(
    kind: str,
    enabled: bool = True,
    volume: float = DEFAULT_CUE_VOLUME,
    sample_rate: int = DEFAULT_CUE_SAMPLE_RATE,
) -> None:
    """Play a gentle non-blocking confirmation chime.

    Silently degrades when disabled, when no output audio device is present, or
    when ``sounddevice`` fails. Never falls back to harsh ``winsound.Beep``.
    """
    if not enabled or float(volume) <= 0.0:
        return
    if str(kind).strip().lower() not in _CUE_SPECS:
        return

    def _worker() -> None:
        try:
            _play_waveform_sounddevice(kind, sample_rate=sample_rate, volume=volume)
        except Exception:
            # Silent degradation by design: never beep harshly or crash caller.
            pass

    threading.Thread(target=_worker, name=f"vic3-cue-{kind}", daemon=True).start()


class AudioCuePlayer:
    """Stateful convenience wrapper around ``play_cue`` with configurable volume."""

    def __init__(
        self,
        enabled: bool = True,
        volume: float = DEFAULT_CUE_VOLUME,
        sample_rate: int = DEFAULT_CUE_SAMPLE_RATE,
    ) -> None:
        self.enabled = bool(enabled)
        self.volume = max(0.0, min(1.0, float(volume)))
        self.sample_rate = int(sample_rate)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(1.0, float(volume)))

    def play(self, kind: str) -> None:
        play_cue(
            kind=kind,
            enabled=self.enabled,
            volume=self.volume,
            sample_rate=self.sample_rate,
        )


# ---- Speech Text Pre-Processing ----

_RE_FENCED_CODE = re.compile(r"```[a-zA-Z0-9_-]*\s*\n?|```")
_RE_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_RE_URL = re.compile(r"https?://\S+")
# Pure English terms inside full-width or ASCII parentheses, e.g. （Iron Mine）, (SoL / Standard of Living).
# Deliberately excludes digits and '+' so shortcuts like (F3), (Alt+1), (1.9+) remain intact.
_RE_PAREN_ENGLISH = re.compile(r"[（(]\s*[A-Za-z][A-Za-z\s\-/&.,':]*\s*[）)]")
_RE_EMPTY_PAREN = re.compile(r"[（(]\s*[）)]")
_RE_MD_CHECKBOX = re.compile(r"\[[ xX]\]")
_RE_FOOTNOTE_REF = re.compile(r"\[\d+\]")
_RE_HEADING = re.compile(r"(?m)^\s{0,3}#{1,6}\s*")
_RE_BLOCKQUOTE = re.compile(r"(?m)^\s*>\s*")
_RE_HRULE = re.compile(r"(?m)^\s*([-*_]){3,}\s*$")
_RE_BULLET = re.compile(r"(?m)^\s*[-*•●▪]\s+")
_RE_INLINE_CODE = re.compile(r"`([^`]*)`")
_RE_BOLD_ITALIC = re.compile(r"\*\*\*([^*]+)\*\*\*|\*\*([^*]+)\*\*|__([^_]+)__|~~([^~]+)~~")
_RE_BRACKETS = re.compile(r"\[([^\]]*)\]")
_RE_RESIDUAL_MD = re.compile(r"[*#`\[\]]")
_RE_MULTI_SPACE = re.compile(r"[ \t]{2,}")
_RE_SPACE_BEFORE_CJK_PUNCT = re.compile(r"[ \t]+([，。！？；：、])")
_RE_DUP_COMMA = re.compile(r"[，,]{2,}")


def clean_text_for_speech(text: str) -> str:
    """Clean Markdown syntax and parenthetical pure-English terms for natural Chinese TTS."""
    if not text:
        return ""

    s = text.replace("\r\n", "\n").replace("\r", "\n")
    s = _RE_FENCED_CODE.sub("", s)
    s = _RE_MD_IMAGE.sub("", s)
    s = _RE_MD_LINK.sub(r"\1", s)
    s = _RE_URL.sub("", s)
    s = _RE_PAREN_ENGLISH.sub("", s)
    s = _RE_EMPTY_PAREN.sub("", s)
    s = _RE_MD_CHECKBOX.sub("", s)
    s = _RE_FOOTNOTE_REF.sub("", s)
    s = _RE_HRULE.sub("", s)
    s = _RE_HEADING.sub("", s)
    s = _RE_BLOCKQUOTE.sub("", s)
    s = _RE_BULLET.sub("", s)
    s = _RE_INLINE_CODE.sub(r"\1", s)
    s = _RE_BOLD_ITALIC.sub(
        lambda m: next((g for g in m.groups() if g is not None), ""),
        s,
    )
    # Unwrap any remaining [label] -> label, then strip stray brackets / markdown tokens.
    s = _RE_BRACKETS.sub(r"\1", s)
    s = _RE_RESIDUAL_MD.sub("", s)

    # Join non-empty lines with natural pauses so multi-line replies flow smoothly.
    lines = [line.strip() for line in s.split("\n") if line.strip()]
    joined_parts: list[str] = []
    for idx, line in enumerate(lines):
        if idx > 0 and joined_parts:
            prev = joined_parts[-1]
            if prev and prev[-1] not in "。！？；：，,.!?;:":
                joined_parts.append("，")
        joined_parts.append(line)

    result = "".join(joined_parts)
    result = _RE_MULTI_SPACE.sub(" ", result)
    result = _RE_SPACE_BEFORE_CJK_PUNCT.sub(r"\1", result)
    result = _RE_DUP_COMMA.sub("，", result)
    return result.strip()


# ---- Helpers for Edge TTS Formatting & MP3 Playback ----


def _normalize_edge_percent(value: Any, default: str) -> str:
    """Normalize rate/volume values into Edge TTS signed percent form (e.g. '+10%')."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        n = int(round(float(value)))
        return f"+{n}%" if n >= 0 else f"{n}%"
    s = str(value).strip()
    if not s:
        return default
    m = re.fullmatch(r"([+-]?)(\d+(?:\.\d+)?)%?", s)
    if not m:
        return default
    sign = m.group(1) or "+"
    num = int(round(float(m.group(2))))
    if num == 0:
        return "+0%"
    return f"{sign}{num}%"


def _normalize_engine(engine: Any, default: str = DEFAULT_TTS_ENGINE) -> str:
    val = str(engine or default).strip().lower()
    if val in VALID_TTS_ENGINES:
        return val
    return default


def _get_short_path_win32(path: str) -> str:
    """Best-effort Windows 8.3 short path conversion for MCI compatibility."""
    if sys.platform != "win32":
        return path
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetShortPathNameW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
        ]
        kernel32.GetShortPathNameW.restype = ctypes.c_uint
        buf = ctypes.create_unicode_buffer(512)
        n = int(kernel32.GetShortPathNameW(path, buf, len(buf)))
        if 0 < n < len(buf):
            return buf.value
    except Exception:
        pass
    return path


def _mci_send_win32(command: str) -> tuple[int, str]:
    """Invoke Windows winmm.dll mciSendStringW with explicit wide-char argtypes."""
    winmm = ctypes.windll.winmm  # type: ignore[attr-defined]
    winmm.mciSendStringW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint,
        ctypes.c_void_p,
    ]
    winmm.mciSendStringW.restype = ctypes.c_uint
    buf = ctypes.create_unicode_buffer(256)
    err = int(winmm.mciSendStringW(command, buf, len(buf), None))
    return err, buf.value.strip()


def _unlink_with_retry(path: str) -> None:
    """Delete a temporary audio file, tolerating brief Windows handle-release lag."""
    for attempt in range(3):
        try:
            if os.path.exists(path):
                os.unlink(path)
            return
        except OSError:
            if attempt < 2:
                time.sleep(0.025)


def _play_mp3_winmm_mci(mp3_bytes: bytes, cancel_event: threading.Event) -> None:
    """Play MP3 bytes natively on Windows using winmm.dll MCI on the calling thread.

    All MCI commands (open, play, status, stop, close) stay strictly on the
    calling worker thread to satisfy WinMM MCI thread affinity, while checking
    ``cancel_event`` for near-instant interruption.
    """
    if sys.platform != "win32":
        raise RuntimeError("WinMM MCI is only available on Windows")

    fd, tmp_path = tempfile.mkstemp(prefix="vic3_tts_", suffix=".mp3")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(mp3_bytes)
    except Exception:
        _unlink_with_retry(tmp_path)
        raise

    alias = f"vic3tts_{uuid.uuid4().hex[:10]}"
    mci_path = _get_short_path_win32(tmp_path)
    opened = False
    try:
        if cancel_event.is_set():
            return

        err, _ = _mci_send_win32(f'open "{mci_path}" type mpegvideo alias {alias}')
        if err != 0:
            raise RuntimeError(f"MCI open failed (code={err})")
        opened = True

        if cancel_event.is_set():
            return

        err, _ = _mci_send_win32(f"play {alias}")
        if err != 0:
            raise RuntimeError(f"MCI play failed (code={err})")

        # Poll playback status while waking immediately if cancel_event is triggered.
        while not cancel_event.is_set():
            if cancel_event.wait(0.03):
                break
            err, mode = _mci_send_win32(f"status {alias} mode")
            if err != 0 or mode.lower() not in ("playing", "seeking"):
                break
    finally:
        if opened:
            try:
                _mci_send_win32(f"stop {alias}")
            except Exception:
                pass
            try:
                _mci_send_win32(f"close {alias}")
            except Exception:
                pass
        _unlink_with_retry(tmp_path)


def _decode_mp3_to_pcm_float32(mp3_bytes: bytes) -> tuple[Any, int] | None:
    """Decode MP3 bytes to mono float32 PCM using miniaudio or PyAV (av), if available."""
    if _np is None:
        return None
    np = _np

    # Option 1: miniaudio (lightweight C library)
    try:
        import miniaudio  # type: ignore

        decoded = miniaudio.decode(
            mp3_bytes,
            output_format=miniaudio.SampleFormat.FLOAT32,
            nchannels=1,
        )
        samples = np.frombuffer(decoded.samples, dtype=np.float32).copy()
        return samples, int(decoded.sample_rate)
    except Exception:
        pass

    # Option 2: PyAV (av)
    try:
        import av  # type: ignore

        chunks: list[Any] = []
        sr = 24000
        with av.open(io.BytesIO(mp3_bytes), format="mp3") as container:
            resampler = av.audio.resampler.AudioResampler(format="flt", layout="mono")
            for frame in container.decode(audio=0):
                sr = int(frame.sample_rate or sr)
                resampled = resampler.resample(frame)
                if not isinstance(resampled, list):
                    resampled = [resampled]
                for rframe in resampled:
                    arr = rframe.to_ndarray()
                    chunks.append(arr.reshape(-1).astype(np.float32, copy=False))
        if chunks:
            return np.concatenate(chunks), sr
    except Exception:
        pass

    return None


def _play_mp3_decoded_sounddevice(mp3_bytes: bytes, cancel_event: threading.Event) -> bool:
    """Decode MP3 to PCM and stream through a dedicated sounddevice OutputStream."""
    decoded = _decode_mp3_to_pcm_float32(mp3_bytes)
    if decoded is None:
        return False

    try:
        import sounddevice as sd  # type: ignore
    except Exception:
        return False

    samples, sr = decoded
    if len(samples) == 0 or sr <= 0:
        return True

    chunk_size = max(512, int(sr * 0.04))  # ~40ms chunks for responsive interruption
    with sd.OutputStream(samplerate=sr, channels=1, dtype="float32") as stream:
        for offset in range(0, len(samples), chunk_size):
            if cancel_event.is_set():
                try:
                    stream.abort()
                except Exception:
                    pass
                break
            chunk = samples[offset : offset + chunk_size]
            stream.write(chunk.reshape(-1, 1))
    return True


def _play_mp3_cli_player(mp3_bytes: bytes, cancel_event: threading.Event) -> bool:
    """Play MP3 via afplay (macOS) or ffplay (Linux/Windows fallback), interruptible."""
    cmd_template: list[str] | None = None
    if sys.platform == "darwin" and shutil.which("afplay"):
        cmd_template = ["afplay"]
    elif shutil.which("ffplay"):
        cmd_template = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"]

    if cmd_template is None:
        return False

    fd, tmp_path = tempfile.mkstemp(prefix="vic3_tts_", suffix=".mp3")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(mp3_bytes)
    except Exception:
        _unlink_with_retry(tmp_path)
        raise

    proc: subprocess.Popen[bytes] | None = None
    try:
        if cancel_event.is_set():
            return True
        proc = subprocess.Popen(
            [*cmd_template, tmp_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        while proc.poll() is None:
            if cancel_event.wait(0.03):
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
        return True
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        _unlink_with_retry(tmp_path)


# ---- Multi-Engine VoiceSpeaker (LocalTTS backward-compatible alias) ----


class VoiceSpeaker:
    """Background multi-engine Chinese TTS speaker with echo suppression & interruption.

    Supports:
    - ``"edge"``: Free Microsoft Edge Neural TTS (``edge-tts``).
    - ``"sapi"``: Offline Windows SAPI5 TTS (``pyttsx3``).
    - ``"auto"``: Prefers ``edge-tts`` and seamlessly degrades to ``sapi``.

    Callback contract:
    - ``on_speaking_changed(True)`` is invoked synchronously right before audio
      playback begins (never during network download).
    - ``on_speaking_changed(False)`` is guaranteed to be invoked in a ``finally``
      block after playback ends, is interrupted, or errors out.
    """

    def __init__(
        self,
        enabled: bool | None = None,
        engine: str | None = None,
        voice: str | None = None,
        rate: str | None = None,
        volume: str | None = None,
        sapi_rate: int | None = None,
        sapi_volume: float | None = None,
        edge_timeout: float | None = None,
        tts_cfg: dict[str, Any] | None = None,
        on_speaking_changed: Callable[[bool], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        cfg = tts_cfg or {}

        self._enabled: bool = bool(cfg.get("enabled", False) if enabled is None else enabled)
        self._engine: str = _normalize_engine(
            cfg.get("engine", DEFAULT_TTS_ENGINE) if engine is None else engine
        )
        self._voice: str = str(
            cfg.get("voice", DEFAULT_EDGE_VOICE) if voice is None else voice
        ).strip() or DEFAULT_EDGE_VOICE
        self._rate: str = _normalize_edge_percent(
            cfg.get("rate", DEFAULT_EDGE_RATE) if rate is None else rate,
            DEFAULT_EDGE_RATE,
        )
        self._volume: str = _normalize_edge_percent(
            cfg.get("volume", DEFAULT_EDGE_VOLUME) if volume is None else volume,
            DEFAULT_EDGE_VOLUME,
        )
        self._sapi_rate: int = int(
            cfg.get("sapi_rate", DEFAULT_SAPI_RATE) if sapi_rate is None else sapi_rate
        )
        self._sapi_volume: float = max(
            0.0,
            min(
                1.0,
                float(
                    cfg.get("sapi_volume", DEFAULT_SAPI_VOLUME)
                    if sapi_volume is None
                    else sapi_volume
                ),
            ),
        )
        self._edge_timeout: float = max(
            1.0,
            float(
                cfg.get("edge_timeout_seconds", DEFAULT_EDGE_TIMEOUT)
                if edge_timeout is None
                else edge_timeout
            ),
        )

        self._on_speaking_changed = on_speaking_changed
        self._on_status = on_status

        self._state_lock = threading.Lock()
        self._speaking: bool = False
        self._stopped: bool = False
        self._generation: int = 0
        self._active_cancel_event: threading.Event | None = None
        self._active_sapi_engine: Any = None
        self._sapi_engine: Any = None
        self._edge_missing: bool = False
        self._active_engine: str = self._engine

        self._idle_event = threading.Event()
        self._idle_event.set()

        self._queue: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._thread = threading.Thread(
            target=self._loop,
            name="vic3-tts-worker",
            daemon=True,
        )
        self._thread.start()

    # ---- Properties (backward compatible with LocalTTS.enabled) ----

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self.set_enabled(bool(value))

    @property
    def engine(self) -> str:
        return self._engine

    @property
    def voice(self) -> str:
        return self._voice

    @property
    def rate(self) -> str:
        return self._rate

    @property
    def volume(self) -> str:
        return self._volume

    @property
    def is_speaking(self) -> bool:
        with self._state_lock:
            return self._speaking

    @property
    def active_engine(self) -> str:
        """Last engine actually used to speak (or configured engine if idle)."""
        with self._state_lock:
            return self._active_engine

    # ---- Configuration Setters ----

    def set_enabled(self, enabled: bool) -> None:
        new_val = bool(enabled)
        self._enabled = new_val
        if not new_val:
            self.interrupt()

    def set_engine(self, engine: str) -> None:
        normalized = _normalize_engine(engine, self._engine)
        with self._state_lock:
            self._engine = normalized
            if normalized in ("edge", "auto"):
                self._edge_missing = False

    def set_voice(self, voice: str) -> None:
        cleaned = str(voice or "").strip()
        if cleaned:
            with self._state_lock:
                self._voice = cleaned

    def set_rate(self, rate: str | int | float) -> None:
        with self._state_lock:
            self._rate = _normalize_edge_percent(rate, self._rate)

    def set_volume(self, volume: str | int | float) -> None:
        with self._state_lock:
            self._volume = _normalize_edge_percent(volume, self._volume)

    def set_on_speaking_changed(self, callback: Callable[[bool], None] | None) -> None:
        with self._state_lock:
            self._on_speaking_changed = callback

    # ---- Core Public Control API ----

    def speak(self, text: str) -> None:
        """Queue ``text`` for speech, interrupting any older ongoing or queued utterance."""
        if not self._enabled or self._stopped:
            return
        cleaned = clean_text_for_speech(text)
        if not cleaned:
            return

        with self._state_lock:
            if self._stopped or not self._enabled:
                return
            self._generation += 1
            gen = self._generation
            active_cancel = self._active_cancel_event
            sapi_engine = self._active_sapi_engine
            self._drain_queue_unlocked()
            self._idle_event.clear()
            self._queue.put((gen, cleaned))

        if active_cancel is not None:
            active_cancel.set()
        if sapi_engine is not None:
            self._safe_stop_sapi(sapi_engine)

    def interrupt(self) -> None:
        """Immediately stop any active TTS synthesis/playback and drop queued messages."""
        with self._state_lock:
            self._generation += 1
            active_cancel = self._active_cancel_event
            sapi_engine = self._active_sapi_engine
            self._drain_queue_unlocked()
            if active_cancel is None and not self._speaking:
                self._idle_event.set()

        if active_cancel is not None:
            active_cancel.set()
        if sapi_engine is not None:
            self._safe_stop_sapi(sapi_engine)

    def stop(self) -> None:
        """Interrupt active playback and shut down the background worker thread."""
        with self._state_lock:
            if self._stopped:
                return
            self._stopped = True
            self._generation += 1
            active_cancel = self._active_cancel_event
            sapi_engine = self._active_sapi_engine
            self._drain_queue_unlocked()
            self._queue.put(None)

        if active_cancel is not None:
            active_cancel.set()
        if sapi_engine is not None:
            self._safe_stop_sapi(sapi_engine)

        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        """Wait until all queued and active utterances have finished (useful in tests)."""
        return self._idle_event.wait(timeout=timeout)

    # ---- Internal State Helpers ----

    def _drain_queue_unlocked(self) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                # Preserve shutdown sentinel if already queued.
                self._queue.put(None)
                break

    def _notify_status(self, message: str) -> None:
        cb = self._on_status
        if cb is not None:
            try:
                cb(message)
            except Exception:
                pass

    def _set_speaking(self, speaking: bool) -> None:
        callback: Callable[[bool], None] | None = None
        with self._state_lock:
            if self._speaking == speaking:
                return
            self._speaking = speaking
            callback = self._on_speaking_changed
        if callback is not None:
            try:
                callback(speaking)
            except Exception:
                pass

    @staticmethod
    def _safe_stop_sapi(sapi_engine: Any) -> None:
        try:
            sapi_engine.stop()
        except Exception:
            pass

    # ---- Worker Loop ----

    def _loop(self) -> None:
        com_initialized = False
        if sys.platform == "win32":
            try:
                ole32 = ctypes.windll.ole32  # type: ignore[attr-defined]
                ole32.CoInitialize.argtypes = [ctypes.c_void_p]
                ole32.CoInitialize.restype = ctypes.c_long
                hr = int(ole32.CoInitialize(None))
                com_initialized = hr in (0, 1)
            except Exception:
                com_initialized = False

        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break

                gen, text = item
                with self._state_lock:
                    if gen != self._generation or self._stopped or not self._enabled:
                        if self._queue.empty():
                            self._idle_event.set()
                        continue
                    cancel_event = threading.Event()
                    self._active_cancel_event = cancel_event

                try:
                    self._dispatch_utterance(text, cancel_event)
                except Exception as exc:
                    self._notify_status(f"语音播报异常：{exc}")
                finally:
                    # Guarantee speaking state always returns to False.
                    self._set_speaking(False)
                    with self._state_lock:
                        self._active_cancel_event = None
                        self._active_sapi_engine = None
                        if self._queue.empty():
                            self._idle_event.set()
        finally:
            self._set_speaking(False)
            self._sapi_engine = None
            self._idle_event.set()
            if com_initialized:
                try:
                    ctypes.windll.ole32.CoUninitialize()  # type: ignore[attr-defined]
                except Exception:
                    pass

    def _dispatch_utterance(self, text: str, cancel_event: threading.Event) -> None:
        with self._state_lock:
            engine = self._engine
            edge_missing = self._edge_missing

        if engine == "sapi":
            self._speak_sapi(text, cancel_event)
            return

        if engine == "edge":
            try:
                self._speak_edge(text, cancel_event)
            except Exception as exc:
                if not cancel_event.is_set():
                    self._notify_status(f"Edge 语音播报失败：{exc}")
            return

        # engine == "auto": prefer Edge Neural TTS, seamlessly fall back to offline SAPI5.
        if not edge_missing:
            try:
                self._speak_edge(text, cancel_event)
                return
            except ImportError:
                with self._state_lock:
                    self._edge_missing = True
                self._notify_status("未安装 edge-tts，自动切换离线语音 (SAPI)")
            except Exception as exc:
                if cancel_event.is_set():
                    return
                self._notify_status(f"Edge 语音不可用，自动降级离线语音：{exc}")

        if not cancel_event.is_set():
            self._speak_sapi(text, cancel_event)

    # ---- Edge TTS Backend ----

    def _synthesize_edge_audio(self, text: str, cancel_event: threading.Event) -> bytes:
        """Synthesize MP3 audio bytes using edge-tts with timeout and cancellation."""
        import edge_tts  # type: ignore

        with self._state_lock:
            voice = self._voice
            rate = self._rate
            volume = self._volume
            timeout = self._edge_timeout

        async def _collect() -> bytes:
            communicate = edge_tts.Communicate(
                text,
                voice=voice,
                rate=rate,
                volume=volume,
            )
            buf = bytearray()
            stream = communicate.stream()
            try:
                async for chunk in stream:
                    if cancel_event.is_set():
                        return b""
                    if isinstance(chunk, dict) and chunk.get("type") == "audio":
                        data = chunk.get("data")
                        if data:
                            buf.extend(data)
            finally:
                aclose = getattr(stream, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass
            return bytes(buf)

        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(asyncio.wait_for(_collect(), timeout=timeout))
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                asyncio.set_event_loop(None)
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    def _play_mp3_bytes(self, mp3_bytes: bytes, cancel_event: threading.Event) -> None:
        """Play synthesized MP3 bytes with zero-dependency Windows MCI primary backend."""
        if cancel_event.is_set():
            return

        if sys.platform == "win32":
            try:
                _play_mp3_winmm_mci(mp3_bytes, cancel_event)
                return
            except Exception as mci_exc:
                # Fallback to in-process decoder + sounddevice if available
                if _play_mp3_decoded_sounddevice(mp3_bytes, cancel_event):
                    return
                if _play_mp3_cli_player(mp3_bytes, cancel_event):
                    return
                raise RuntimeError(f"Windows MP3 播放失败 ({mci_exc})") from mci_exc

        # macOS / Linux path
        if _play_mp3_decoded_sounddevice(mp3_bytes, cancel_event):
            return
        if _play_mp3_cli_player(mp3_bytes, cancel_event):
            return
        # On headless non-Windows environments without audio players, skip gracefully
        self._notify_status("当前环境无可用 MP3 播放器，已跳过本次语音播放")

    def _speak_edge(self, text: str, cancel_event: threading.Event) -> None:
        if cancel_event.is_set():
            return

        mp3_bytes = self._synthesize_edge_audio(text, cancel_event)
        if cancel_event.is_set():
            return
        if not mp3_bytes:
            raise RuntimeError("edge-tts 未返回有效音频数据")

        with self._state_lock:
            self._active_engine = "edge"

        # Trigger echo-suppression ONLY right before actual audio playback starts.
        self._set_speaking(True)
        try:
            self._play_mp3_bytes(mp3_bytes, cancel_event)
        finally:
            self._set_speaking(False)

    # ---- Offline Windows SAPI5 (pyttsx3) Backend ----

    def _init_sapi_engine(self) -> Any:
        import pyttsx3  # type: ignore

        engine = pyttsx3.init()
        try:
            voices = engine.getProperty("voices") or []
            for v in voices:
                vid = str(getattr(v, "id", "")).lower()
                vname = str(getattr(v, "name", "")).lower()
                if any(
                    tok in vid or tok in vname
                    for tok in ("zh", "chinese", "huihui", "yaoyao", "kangkang")
                ):
                    engine.setProperty("voice", v.id)
                    break
        except Exception:
            pass
        engine.setProperty("rate", self._sapi_rate)
        engine.setProperty("volume", self._sapi_volume)
        return engine

    def _speak_sapi(self, text: str, cancel_event: threading.Event) -> None:
        if cancel_event.is_set():
            return

        if self._sapi_engine is None:
            self._sapi_engine = self._init_sapi_engine()

        engine = self._sapi_engine
        if cancel_event.is_set():
            return

        with self._state_lock:
            self._active_engine = "sapi"
            self._active_sapi_engine = engine

        self._set_speaking(True)
        try:
            engine.say(text)
            engine.runAndWait()
        except Exception:
            # Reset cached engine on error so next utterance recovers cleanly.
            self._sapi_engine = None
            raise
        finally:
            with self._state_lock:
                self._active_sapi_engine = None
            self._set_speaking(False)
            # Reset after interrupt to avoid pyttsx3 SAPI5 hang on subsequent runAndWait calls.
            if cancel_event.is_set():
                self._sapi_engine = None


# Backward-compatible alias for existing callers (e.g. ``from .audio_feedback import LocalTTS``).
LocalTTS = VoiceSpeaker
