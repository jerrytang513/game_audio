"""Gentle synthesized audio cues (soft sine/harmonic chimes with raised-cosine envelope).

Features:
- Soft sine/harmonic chime synthesis (raised-cosine / Hann envelope, zero clicks,
  never falls back to harsh square-wave ``winsound.Beep``).
- Works with ``numpy`` + ``sounddevice`` for low-latency playback, and gracefully
  falls back to pure-Python waveform generation when ``numpy`` is absent (e.g.,
  lightweight CI/unit-test environments) and silent degradation when no audio
  output device is available.
"""

from __future__ import annotations

import array
import math
import threading
from typing import Any, Sequence

try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover - pure-Python fallback tested in bare VMs
    _np = None

# ---- Public Defaults ----

DEFAULT_CUE_VOLUME: float = 0.18
DEFAULT_CUE_SAMPLE_RATE: int = 44100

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
