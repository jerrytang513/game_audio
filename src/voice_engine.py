"""Offline voice recognizer with hotkey-triggered recording (default) or optional voice-wake mode."""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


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

    In hotkey mode (`wake_by_voice=False`, default), idle PCM audio is discarded without
    running Vosk decoding (~0% idle CPU, zero false triggers). While recording, Vosk
    provides live preview + instant '截图'/'结束' voice triggers, and on stop the full
    captured PCM buffer is transcribed asynchronously by faster-whisper (CPU int8) with
    per-game Simplified Chinese terminology prompts, falling back cleanly to Vosk if needed.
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

        self.sample_rate = int(voice_cfg.get("sample_rate", 16000))
        self.engine = str(voice_cfg.get("engine", "faster-whisper")).strip().lower()
        self.wake_by_voice = bool(voice_cfg.get("wake_by_voice", False))
        self.max_record_seconds = float(voice_cfg.get("max_record_seconds", 30))
        self.tts_cooldown_seconds = float(voice_cfg.get("tts_cooldown_seconds", 0.25))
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
        self._user_paused = not bool(voice_cfg.get("enabled", True))
        self._tts_muted = False
        self._mute_until: float = 0.0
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

    def set_whisper_prompt(self, prompt: str) -> None:
        """Update Whisper terminology prompt when switching game mode."""
        if prompt and prompt.strip():
            with self._lock:
                self._whisper_prompt = prompt.strip()

    @property
    def paused(self) -> bool:
        """Whether the user explicitly paused voice listening (separate from TTS auto-mute)."""
        return self._user_paused

    @property
    def tts_muted(self) -> bool:
        return self._tts_muted

    @property
    def is_recording(self) -> bool:
        return self.sm.recording

    def _is_effectively_muted(self) -> bool:
        return self._user_paused or self._tts_muted or (time.monotonic() < self._mute_until)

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

    def set_tts_muted(self, muted: bool) -> None:
        """Temporarily mute recognition while TTS is speaking to prevent speaker echo triggers."""
        with self._lock:
            self._tts_muted = muted
            self._need_recognizer_reset = True
            self._drain_audio_queue()
            self._last_partial = ""
            if not muted:
                self._mute_until = time.monotonic() + self.tts_cooldown_seconds

    def toggle_manual_recording(self) -> None:
        """Toggle recording via hotkey (Esc-below `/·` key) or UI button."""
        action: str | None = None
        text_to_send = ""
        pcm_copy = b""
        with self._lock:
            if not self.sm.recording:
                # Allow manual hotkey to override TTS mute/cooldown immediately since UI interrupts TTS
                self._tts_muted = False
                self._mute_until = 0.0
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
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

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

        self.on_status(
            f"高精度语音就绪 (Whisper {size})：按 Esc 下方「` / ·」键开始或结束录音"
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

        def _audio_cb(indata: Any, _frames: int, _time_info: Any, status: Any) -> None:
            if status:
                return
            pcm = bytes(indata)
            # Only enqueue audio when decoding is active (hotkey-recording or voice-wake mode)
            if self.wake_by_voice or self.sm.recording:
                self._audio_q.put(pcm)
                samples = np.frombuffer(pcm, dtype=np.int16)
                if samples.size > 0:
                    rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 32768.0
                    self.on_level(min(1.0, rms * 6.0))
            else:
                self.on_level(0.0)

        if self.engine == "faster-whisper":
            self.on_status(
                f"语音就绪（正在后台预热 Whisper {self.whisper_model_size}）：按 Esc 下方「` / ·」键开始或结束录音"
            )
        elif self.wake_by_voice:
            self.on_status("离线语音就绪：说「开始」「结束」「截图」或按 Esc 下方 ` 键")
        else:
            self.on_status("离线语音就绪：按 Esc 下方「` / ·」键开始或结束录音（录音中可说「截图」或「结束」）")

        device = self.cfg.get("input_device")

        try:
            with sd.RawInputStream(
                samplerate=self.sample_rate,
                blocksize=4000,
                device=device,
                dtype="int16",
                channels=1,
                callback=_audio_cb,
            ):
                while not self._stop_event.is_set():
                    try:
                        data = self._audio_q.get(timeout=0.15)
                    except queue.Empty:
                        self._check_record_timeout()
                        continue

                    if self._is_effectively_muted() or (not self.wake_by_voice and not self.sm.recording):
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
            self.on_status(f"麦克风打开失败: {exc}")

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
