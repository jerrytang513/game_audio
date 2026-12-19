"""Offline voice listener with Chinese keyword state machine (开始 / 结束 / 截图)."""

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


def find_keyword(text: str, keywords: list[str]) -> tuple[int, str] | None:
    """Return (earliest_index, matched_keyword) preferring longer keywords on ties."""
    best: tuple[int, str] | None = None
    # Sort longest first so "开始提问" wins over "开始" at the same index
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
    """Pure state machine for voice command detection: 开始 / 结束 / 截图."""

    start_keywords: list[str]
    stop_keywords: list[str]
    screenshot_keywords: list[str]
    recording: bool = False
    recorded_segments: list[str] = field(default_factory=list)
    _screenshot_triggered_in_partial: bool = False
    _start_handled_in_partial: bool = False

    def start_manual_recording(self) -> bool:
        """Start recording via hotkey/button. Returns True if state changed."""
        if self.recording:
            return False
        self.recording = True
        self.recorded_segments.clear()
        self._start_handled_in_partial = True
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
        # Strip any lingering trailing stop keywords
        for kw in sorted(self.stop_keywords, key=len, reverse=True):
            if text.endswith(kw):
                text = text[: -len(kw)].strip()
        return text

    def process_partial(self, raw_partial: str) -> list[tuple[str, str]]:
        """Process streaming partial text for low-latency wake/screenshot triggers."""
        actions: list[tuple[str, str]] = []
        text = normalize_cn_text(raw_partial)
        if not text:
            return actions

        if not self._screenshot_triggered_in_partial:
            shot_hit = find_keyword(text, self.screenshot_keywords)
            if shot_hit is not None:
                self._screenshot_triggered_in_partial = True
                actions.append(("screenshot", shot_hit[1]))

        if not self.recording and not self._start_handled_in_partial:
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

        if not was_shot_handled:
            shot_hit = find_keyword(text, self.screenshot_keywords)
            if shot_hit is not None:
                actions.append(("screenshot", shot_hit[1]))

        if not self.recording:
            start_hit = find_keyword(text, self.start_keywords)
            if start_hit is None:
                return actions
            self.recording = True
            self.recorded_segments.clear()
            if not was_start_handled:
                actions.append(("start_record", start_hit[1]))
            # Keep whatever was spoken after the start keyword
            remainder = text[start_hit[0] + len(start_hit[1]) :]
        else:
            # If start was already triggered in partial for this same utterance, strip prefix up to start keyword
            start_hit = find_keyword(text, self.start_keywords) if was_start_handled else None
            if start_hit is not None:
                remainder = text[start_hit[0] + len(start_hit[1]) :]
            else:
                remainder = text

        # Check if stop keyword is inside this finalized segment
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
    """Continuous low-CPU microphone listener using sounddevice + Vosk (+ optional faster-whisper)."""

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
    ) -> None:
        self.cfg = voice_cfg
        self.model_dir = model_dir
        self.on_start_record = on_start_record
        self.on_stop_record = on_stop_record
        self.on_screenshot = on_screenshot
        self.on_partial_text = on_partial_text
        self.on_level = on_level
        self.on_status = on_status

        self.sample_rate = int(voice_cfg.get("sample_rate", 16000))
        self.engine = str(voice_cfg.get("engine", "vosk")).lower()
        self.max_record_seconds = float(voice_cfg.get("max_record_seconds", 30))

        self.sm = VoiceCommandStateMachine(
            start_keywords=list(voice_cfg.get("start_keywords", ["开始"])),
            stop_keywords=list(voice_cfg.get("stop_keywords", ["结束"])),
            screenshot_keywords=list(voice_cfg.get("screenshot_keywords", ["截图"])),
        )

        self._audio_q: queue.Queue[bytes] = queue.Queue()
        self._stop_event = threading.Event()
        self._paused = not bool(voice_cfg.get("enabled", True))
        self._thread: threading.Thread | None = None
        self._record_started_at: float = 0.0
        self._last_partial: str = ""
        self._pcm_buffer: bytearray = bytearray()
        self._lock = threading.Lock()
        self._whisper_model: Any = None

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def is_recording(self) -> bool:
        return self.sm.recording

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        if paused and self.sm.recording:
            self.toggle_manual_recording()

    def toggle_manual_recording(self) -> None:
        """Toggle recording manually via hotkey (F9) or UI button."""
        with self._lock:
            if not self.sm.recording:
                self.sm.start_manual_recording()
                self._record_started_at = time.monotonic()
                self._pcm_buffer.clear()
                self.on_start_record()
            else:
                text = self.sm.stop_manual_recording(self._last_partial)
                self._last_partial = ""
                pcm_copy = bytes(self._pcm_buffer)
                self._pcm_buffer.clear()
                self._emit_question(text, pcm_copy)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _emit_question(self, vosk_text: str, pcm_bytes: bytes) -> None:
        final_text = vosk_text
        if self.engine == "faster-whisper" and pcm_bytes:
            try:
                whisper_text = self._transcribe_whisper(pcm_bytes)
                if whisper_text:
                    final_text = whisper_text
            except Exception as exc:
                self.on_status(f"Whisper 识别回退到 Vosk: {exc}")
        self.on_stop_record(final_text)

    def _transcribe_whisper(self, pcm_bytes: bytes) -> str:
        import numpy as np
        from faster_whisper import WhisperModel

        if self._whisper_model is None:
            size = str(self.cfg.get("whisper_model_size", "small"))
            self.on_status(f"正在加载 faster-whisper ({size})...")
            self._whisper_model = WhisperModel(size, device="auto", compute_type="int8")

        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _info = self._whisper_model.transcribe(
            audio,
            language="zh",
            initial_prompt="维多利亚3 游戏术语：建筑部门、生活水平、利益集团、法律、赤字、关税、市场、省份、贸易路线。",
        )
        text = "".join(seg.text for seg in segments).strip()
        for kw in sorted(self.sm.stop_keywords, key=len, reverse=True):
            if text.endswith(kw):
                text = text[: -len(kw)].strip()
        return text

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
            self.on_status(f"语音引擎初始化失败（仍可使用快捷键或文字输入）: {exc}")
            return

        def _audio_cb(indata: Any, _frames: int, _time_info: Any, status: Any) -> None:
            if status:
                return
            pcm = bytes(indata)
            self._audio_q.put(pcm)
            # Compute normalized RMS volume for UI meter
            samples = np.frombuffer(pcm, dtype=np.int16)
            if samples.size > 0:
                rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 32768.0
                self.on_level(min(1.0, rms * 6.0))

        self.on_status("语音监听已就绪：说「开始」「结束」「截图」或按 F9/F10")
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
                        data = self._audio_q.get(timeout=0.2)
                    except queue.Empty:
                        self._check_record_timeout()
                        continue

                    if self._paused:
                        continue

                    with self._lock:
                        if self.sm.recording:
                            self._pcm_buffer.extend(data)

                        if recognizer.AcceptWaveform(data):
                            res = json.loads(recognizer.Result())
                            final_text = res.get("text", "")
                            self._last_partial = ""
                            actions = self.sm.process_final(final_text)
                            self._dispatch_actions(actions)
                        else:
                            partial = json.loads(recognizer.PartialResult()).get("partial", "")
                            self._last_partial = partial
                            if self.sm.recording and partial:
                                self.on_partial_text(normalize_cn_text(partial))
                            actions = self.sm.process_partial(partial)
                            self._dispatch_actions(actions)

                    self._check_record_timeout()
        except Exception as exc:
            self.on_status(f"麦克风打开失败: {exc}")

    def _check_record_timeout(self) -> None:
        with self._lock:
            if (
                self.sm.recording
                and self._record_started_at > 0
                and (time.monotonic() - self._record_started_at) >= self.max_record_seconds
            ):
                text = self.sm.stop_manual_recording(self._last_partial)
                self._last_partial = ""
                pcm_copy = bytes(self._pcm_buffer)
                self._pcm_buffer.clear()
                self._emit_question(text, pcm_copy)

    def _dispatch_actions(self, actions: list[tuple[str, str]]) -> None:
        for action, payload in actions:
            if action == "screenshot":
                self.on_screenshot()
            elif action == "start_record":
                self._record_started_at = time.monotonic()
                self._pcm_buffer.clear()
                self.on_start_record()
            elif action == "stop_record":
                pcm_copy = bytes(self._pcm_buffer)
                self._pcm_buffer.clear()
                self._emit_question(payload, pcm_copy)
