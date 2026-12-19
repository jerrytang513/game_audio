"""Persistent streaming client for Antigravity CLI (`agy`) in headless stream-json mode."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable


class AgyClientError(RuntimeError):
    """Raised when the Antigravity CLI process fails or times out."""


def build_user_prompt(
    question: str,
    screenshot_path: Path | None = None,
    system_prompt: str | None = None,
    is_first_turn: bool = False,
) -> str:
    """Build the text payload sent to `agy` for a turn."""
    parts: list[str] = []
    if is_first_turn and system_prompt:
        parts.append(f"[系统设定]\n{system_prompt.strip()}\n")
    if screenshot_path is not None:
        abs_path = str(screenshot_path.resolve())
        parts.append(
            f"[附带主屏幕截图]\n请先使用文件读取工具查看这张游戏截图: {abs_path}\n"
            "然后结合画面内容直接给出简短操作建议。\n"
        )
    parts.append(f"玩家提问：{question.strip()}")
    return "\n".join(parts)


def extract_text_delta(event: dict[str, Any]) -> str | None:
    """Defensively extract streaming text delta from an `agy` stream-json event."""
    ev_type = event.get("event")
    if ev_type != "step_update":
        return None

    # Common nested shapes in stream-json step_update events
    candidates = [
        event.get("text_delta"),
        event.get("delta"),
    ]
    step = event.get("step")
    if isinstance(step, dict):
        candidates.extend([step.get("text_delta"), step.get("delta")])
        resp = step.get("agent_response")
        if isinstance(resp, dict):
            candidates.extend([resp.get("text_delta"), resp.get("delta")])
    agent_resp = event.get("agent_response")
    if isinstance(agent_resp, dict):
        candidates.extend([agent_resp.get("text_delta"), agent_resp.get("delta")])

    for item in candidates:
        if isinstance(item, str) and item:
            return item
    return None


def extract_final_response(event: dict[str, Any]) -> tuple[str, str | None]:
    """Extract (response_text, error_message) from a `result` event."""
    status = str(event.get("status", "")).lower()
    error = event.get("error")
    if error:
        if isinstance(error, dict):
            err_msg = error.get("message") or json.dumps(error, ensure_ascii=False)
        else:
            err_msg = str(error)
        return "", err_msg
    if status in {"error", "failed"}:
        return "", f"Antigravity CLI returned status={status}"

    response = event.get("response")
    if isinstance(response, str):
        return response.strip(), None
    if isinstance(response, dict):
        text = response.get("text") or response.get("content") or ""
        return str(text).strip(), None
    return "", None


class AgyStreamClient:
    """Maintains a persistent `agy` headless stream-json subprocess for fast multi-turn chat."""

    def __init__(
        self,
        agy_cfg: dict[str, Any],
        screenshots_dir: Path,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = agy_cfg
        self.screenshots_dir = screenshots_dir.resolve()
        self.on_log = on_log or (lambda _msg: None)

        self._proc: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lines: list[str] = []
        self._lock = threading.Lock()
        self._is_first_turn = True

    def _resolve_executable(self) -> str:
        exe = self.cfg.get("executable", "agy")
        found = shutil.which(exe)
        if found:
            return found
        # Common Windows shim fallback
        if sys.platform == "win32":
            for alt in (f"{exe}.cmd", f"{exe}.exe"):
                found_alt = shutil.which(alt)
                if found_alt:
                    return found_alt
        raise AgyClientError(
            f"未找到 Antigravity CLI (`{exe}`)。请先安装 Antigravity CLI 并运行 `agy` 完成 Google 账号登录。"
        )

    def _build_command(self) -> list[str]:
        exe = self._resolve_executable()
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            exe,
            "--model",
            str(self.cfg.get("model", "gemini-helium")),
            "--effort",
            str(self.cfg.get("effort", "low")),
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--add-dir",
            str(self.screenshots_dir),
        ]
        mode = self.cfg.get("mode")
        if mode:
            cmd.extend(["--mode", str(mode)])
        extra = self.cfg.get("extra_args") or []
        cmd.extend(str(a) for a in extra)
        return cmd

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return

        cmd = self._build_command()
        self.on_log(f"启动 Antigravity CLI: {' '.join(cmd)}")
        self._stderr_lines.clear()
        self._stdout_queue = queue.Queue()
        self._is_first_turn = True

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")

        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(self.screenshots_dir.parent),
            env=env,
            creationflags=creationflags,
        )

        self._reader_thread = threading.Thread(
            target=self._read_stdout_loop,
            args=(self._proc,),
            daemon=True,
        )
        self._reader_thread.start()

        self._stderr_thread = threading.Thread(
            target=self._read_stderr_loop,
            args=(self._proc,),
            daemon=True,
        )
        self._stderr_thread.start()

    def _read_stdout_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        self._stdout_queue.put(event)
                except json.JSONDecodeError:
                    self.on_log(f"[agy stdout] {line}")
        finally:
            self._stdout_queue.put(None)

    def _read_stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stderr is not None
        for raw_line in proc.stderr:
            line = raw_line.strip()
            if line:
                self._stderr_lines.append(line)
                if len(self._stderr_lines) > 50:
                    self._stderr_lines.pop(0)
                self.on_log(f"[agy stderr] {line}")

    def ask(
        self,
        question: str,
        screenshot_path: Path | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> str:
        """Send a turn to the persistent `agy` session and return the final response text."""
        with self._lock:
            self.start()
            assert self._proc is not None and self._proc.stdin is not None

            prompt = build_user_prompt(
                question=question,
                screenshot_path=screenshot_path,
                system_prompt=self.cfg.get("system_prompt"),
                is_first_turn=self._is_first_turn,
            )
            payload = {"event": "user", "message": {"content": prompt}}
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except OSError as exc:
                self.close()
                raise AgyClientError(f"无法写入 Antigravity CLI stdin: {exc}") from exc

            self._is_first_turn = False

            timeout = float(self.cfg.get("turn_timeout_seconds", 60))
            deadline = time.monotonic() + timeout
            accumulated: list[str] = []

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    raise AgyClientError(f"等待 Helium 模型回复超时 ({int(timeout)}秒)。已重置会话。")

                try:
                    event = self._stdout_queue.get(timeout=min(remaining, 0.5))
                except queue.Empty:
                    continue

                if event is None:
                    stderr_tail = "\n".join(self._stderr_lines[-5:])
                    self.close()
                    raise AgyClientError(
                        "Antigravity CLI 进程意外退出。"
                        + (f"\n错误日志:\n{stderr_tail}" if stderr_tail else "")
                    )

                ev_type = event.get("event")
                if ev_type == "init":
                    continue

                delta = extract_text_delta(event)
                if delta:
                    accumulated.append(delta)
                    if on_delta:
                        on_delta(delta)
                    continue

                if ev_type == "result":
                    final_text, err_msg = extract_final_response(event)
                    if err_msg:
                        raise AgyClientError(f"Helium 返回错误: {err_msg}")
                    if final_text:
                        return final_text
                    return "".join(accumulated).strip()

    def reset(self) -> None:
        """Close and clear the current conversation session."""
        with self._lock:
            self.close()

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._is_first_turn = True
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe and not pipe.closed:
                    pipe.close()
            except OSError:
                pass


class MockAgyClient:
    """Offline mock client for testing the UI and voice workflow without `agy`."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def start(self) -> None:
        pass

    def ask(
        self,
        question: str,
        screenshot_path: Path | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> str:
        shot_note = f"（已收到截图 {screenshot_path.name}）" if screenshot_path else ""
        reply = f"[模拟 Helium]{shot_note} 收到「{question}」：点左侧建筑面板，优先补工具厂和铁矿，赤字太大先暂停扩建。"
        for chunk in [reply[i : i + 8] for i in range(0, len(reply), 8)]:
            if on_delta:
                on_delta(chunk)
            time.sleep(0.05)
        return reply

    def reset(self) -> None:
        pass

    def close(self) -> None:
        pass
