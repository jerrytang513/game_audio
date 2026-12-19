"""Persistent streaming client for Antigravity CLI (`agy`) with Local Micro-RAG & anti-bloat reset."""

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

from .config import resolve_path
from .knowledge_router import KnowledgeRouter

_ERROR_STATUSES = frozenset(
    {"error", "failed", "canceled", "cancelled", "interrupted", "invalid"}
)
_NON_RESPONSE_STEP_TYPES = frozenset(
    {"tool", "tool_call", "tool_result", "user_input", "checkpoint", "thinking", "thought"}
)
_DEFAULT_RAW_LOG_MAX_BYTES = 512 * 1024  # 512 KiB rolling cap


class AgyClientError(RuntimeError):
    """Raised when the Antigravity CLI process fails or times out."""


def build_user_prompt(
    question: str,
    screenshot_path: Path | None = None,
    system_prompt: str | None = None,
    is_first_turn: bool = False,
    knowledge_block: str | None = None,
    prev_summary: str | None = None,
    campaign_setup: str | None = None,
    deep_guides_index: str | None = None,
) -> str:
    """Build the compact text payload sent to `agy` for a turn."""
    parts: list[str] = []
    if is_first_turn and system_prompt:
        parts.append(f"[系统设定]\n{system_prompt.strip()}")
    if is_first_turn and campaign_setup and campaign_setup.strip():
        parts.append(f"[本局配置]\n{campaign_setup.strip()}")
    if is_first_turn and deep_guides_index and deep_guides_index.strip():
        parts.append(deep_guides_index.strip())
    if is_first_turn and prev_summary:
        parts.append(f"[上轮简记]\n{prev_summary.strip()}")
    if knowledge_block:
        parts.append(knowledge_block.strip())
    if screenshot_path is not None:
        abs_path = str(screenshot_path.resolve())
        parts.append(f"[主屏截图] 仅用文件读取工具查看一次: {abs_path}")
    parts.append(f"玩家提问：{question.strip()}")
    return "\n\n".join(parts)


_WEB_TOOL_NAMES = {
    "google_search",
    "search_web",
    "web_search",
    "read_url_content",
    "browse",
    "fetch_url",
    "web_fetch",
}


def detect_web_tool_call(event: dict[str, Any]) -> str | None:
    """Return the web-tool name if a `step_update` event executed a web search/browse tool."""
    if event.get("event") != "step_update":
        return None
    for container in (event.get("step_update"), event.get("step"), event):
        if not isinstance(container, dict):
            continue
        candidates = [container.get("tool_name")]
        tool_info = container.get("tool_info")
        if isinstance(tool_info, dict):
            candidates.append(tool_info.get("name"))
        for raw_name in candidates:
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            name = raw_name.strip().lower()
            if name in _WEB_TOOL_NAMES or "search" in name and "web" in name or name.endswith(":browse"):
                return name
    return None


def _extract_text_value(value: Any) -> str:
    """Normalize string / dict / content-block list payloads to plain text."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "content", "response"):
            v = value.get(key)
            if isinstance(v, str) and v:
                return v
        return ""
    if isinstance(value, list):
        chunks: list[str] = []
        for item in value:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    chunks.append(text)
        return "".join(chunks)
    return ""


def _compute_missing_tail(accumulated_text: str, full_text: str) -> str:
    """Compute the un-streamed suffix of `full_text` relative to `accumulated_text`.

    Prevents duplicate emission when `DONE` or `result` carries text that overlaps
    previously streamed deltas, while emitting any missing tail (or the full reply
    when no deltas arrived).
    """
    if not full_text:
        return ""
    norm_full = full_text.replace("\r\n", "\n")
    full_stripped = norm_full.strip()
    if not full_stripped:
        return ""
    if not accumulated_text:
        return norm_full

    norm_acc = accumulated_text.replace("\r\n", "\n")
    acc_stripped = norm_acc.strip()
    if not acc_stripped:
        return norm_full
    if full_stripped == acc_stripped or full_stripped in norm_acc:
        return ""
    if norm_full.startswith(norm_acc):
        return norm_full[len(norm_acc) :]
    if norm_full.startswith(acc_stripped):
        return norm_full[len(acc_stripped) :]
    if full_stripped.startswith(acc_stripped):
        return full_stripped[len(acc_stripped) :]

    # Final text does not overlap previously streamed chunks (e.g., post-tool answer without deltas).
    sep = "" if norm_acc.endswith("\n") else "\n"
    return sep + full_stripped


def _summarize_raw_event(event: Any, max_len: int = 240) -> str:
    """Return a compact, single-line diagnostic summary of a raw CLI event."""
    if event is None:
        return "<none>"
    try:
        raw = json.dumps(event, ensure_ascii=False)
    except TypeError:
        raw = str(event)
    raw = raw.replace("\r", " ").replace("\n", " ").strip()
    if len(raw) > max_len:
        return raw[: max_len - 3] + "..."
    return raw


def _build_subprocess_env() -> dict[str, str]:
    """Create a UTF-8, no-color environment for `agy` subprocesses on Windows & POSIX."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.setdefault("NO_COLOR", "1")
    return env


def extract_conversation_id(event: dict[str, Any]) -> str | None:
    """Extract `conversation_id` from `init`, `step_update`, `result`, or flat envelopes."""
    if not isinstance(event, dict):
        return None
    for nested_key in ("init", "result", "step_update", "step"):
        nested = event.get(nested_key)
        if isinstance(nested, dict):
            cid = nested.get("conversation_id")
            if isinstance(cid, str) and cid.strip():
                return cid.strip()
    top_cid = event.get("conversation_id")
    if isinstance(top_cid, str) and top_cid.strip():
        return top_cid.strip()
    return None


def extract_text_delta(
    event: dict[str, Any],
    streamed_so_far: str | None = None,
) -> str | None:
    """Defensively extract streaming text delta from an `agy` stream-json event.

    Prioritizes the real Antigravity CLI nested `step_update` payload
    (`event["step_update"]["text_delta"]` / `delta`), falls back to `text`/`content`
    on `agent_response` `DONE` steps (computing only the un-streamed tail when
    `streamed_so_far` is provided to avoid duplication), and remains backward
    compatible with legacy `step` and flat top-level fields.
    """
    if not isinstance(event, dict) or event.get("event") != "step_update":
        return None

    # 1. Primary: real Antigravity CLI nested `step_update` object
    su = event.get("step_update")
    if isinstance(su, dict):
        step_type = str(su.get("step_type") or "").strip().lower()
        state = str(su.get("state") or "").strip().upper()

        if step_type in _NON_RESPONSE_STEP_TYPES:
            return None

        for key in ("text_delta", "delta"):
            val = su.get(key)
            if isinstance(val, str) and val:
                return val

        su_resp = su.get("agent_response")
        if isinstance(su_resp, dict):
            for key in ("text_delta", "delta"):
                val = su_resp.get(key)
                if isinstance(val, str) and val:
                    return val

        # Fallback: `DONE` `agent_response` snapshot when no explicit delta was emitted
        if step_type == "agent_response" and state == "DONE":
            for container in (su, su_resp if isinstance(su_resp, dict) else None):
                if not container:
                    continue
                for key in ("text", "content"):
                    val = _extract_text_value(container.get(key))
                    if val:
                        if streamed_so_far is None:
                            return val
                        tail = _compute_missing_tail(streamed_so_far, val)
                        return tail or None

    # 2. Backward compatibility: legacy `step`, `agent_response`, and flat top-level fields
    candidates: list[Any] = [
        event.get("text_delta"),
        event.get("delta"),
    ]
    step = event.get("step")
    if isinstance(step, dict):
        step_type = str(step.get("step_type") or "").strip().lower()
        if step_type not in _NON_RESPONSE_STEP_TYPES:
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

    # Legacy `DONE` `agent_response` fallback on `step`
    if isinstance(step, dict):
        step_type = str(step.get("step_type") or "").strip().lower()
        state = str(step.get("state") or "").strip().upper()
        if step_type == "agent_response" and state == "DONE":
            for key in ("text", "content"):
                val = _extract_text_value(step.get(key))
                if val:
                    if streamed_so_far is None:
                        return val
                    tail = _compute_missing_tail(streamed_so_far, val)
                    return tail or None

    return None


def extract_usage(event: dict[str, Any]) -> dict[str, Any] | None:
    """Passively extract token usage metadata from nested or flat CLI events."""
    if not isinstance(event, dict):
        return None
    for nested_key in ("result", "step_update"):
        nested = event.get(nested_key)
        if isinstance(nested, dict):
            usage = nested.get("usage")
            if isinstance(usage, dict) and usage:
                return usage
    usage = event.get("usage")
    if isinstance(usage, dict) and usage:
        return usage
    step = event.get("step")
    if isinstance(step, dict) and isinstance(step.get("usage"), dict) and step["usage"]:
        return step["usage"]
    return None


def _parse_error_field(error: Any) -> str | None:
    """Convert string or dict error field into a non-empty message, or None."""
    if not error:
        return None
    if isinstance(error, dict):
        msg = error.get("message") or error.get("error") or json.dumps(error, ensure_ascii=False)
        text = str(msg).strip()
        return text or None
    text = str(error).strip()
    return text or None


def _result_has_leaked_error(event: dict[str, Any]) -> str | None:
    """Inspect whether a `result` event carries an error string or error status."""
    if not isinstance(event, dict):
        return None
    nested = event.get("result")
    payload = nested if isinstance(nested, dict) else event
    raw_err = payload.get("error")
    if raw_err in (None, "", {}):
        raw_err = event.get("error")
    err_msg = _parse_error_field(raw_err)
    if err_msg:
        return err_msg
    raw_status = payload.get("status")
    if raw_status is None:
        raw_status = event.get("status", "")
    status = str(raw_status or "").strip().lower()
    if status in _ERROR_STATUSES:
        return f"status={str(raw_status).strip() or status}"
    return None


def extract_final_response(
    event: dict[str, Any],
    accumulated_text: str = "",
) -> tuple[str, str | None]:
    """Extract `(response_text, error_message)` from a `result` event or flat json envelope.

    Supports both nested `{"event": "result", "result": {...}}` (from `stream-json`)
    and flat top-level `{"status": "SUCCESS", "response": ...}` (from `-p --output-format json`).
    Treats `SUCCESS` and `ok` as success, and avoids false failures from the `agy` v1.5.10
    historical-error leak regression whenever valid response text exists for the current turn.
    """
    if not isinstance(event, dict):
        return accumulated_text.strip(), None

    nested = event.get("result")
    payload = nested if isinstance(nested, dict) else event

    raw_status = payload.get("status")
    if raw_status is None:
        raw_status = event.get("status", "")
    status = str(raw_status or "").strip().lower()

    raw_error = payload.get("error")
    if raw_error in (None, "", {}):
        raw_error = event.get("error")
    err_msg = _parse_error_field(raw_error)
    if not err_msg and status in _ERROR_STATUSES:
        err_msg = f"Antigravity CLI returned status={str(raw_status).strip() or status}"

    raw_response = payload.get("response")
    if raw_response is None:
        raw_response = event.get("response")
    if raw_response is None:
        raw_response = payload.get("text")
    if raw_response is None:
        raw_response = payload.get("content")
    response_text = _extract_text_value(raw_response).strip()

    effective_text = response_text or accumulated_text.strip()
    if err_msg and not effective_text:
        return "", err_msg

    return effective_text, None


class AgyStreamClient:
    """Persistent `agy` stream-json client with Micro-RAG, session dedup, and dual-threshold auto-reset."""

    def __init__(
        self,
        agy_cfg: dict[str, Any],
        screenshots_dir: Path,
        on_log: Callable[[str], None] | None = None,
        router: KnowledgeRouter | None = None,
        raw_log_path: Path | str | None = None,
        on_auto_cached: Callable[[Path], None] | None = None,
    ) -> None:
        self.cfg = dict(agy_cfg)
        self.screenshots_dir = screenshots_dir.resolve()
        self.on_log = on_log or (lambda _msg: None)
        self.on_auto_cached = on_auto_cached

        self.knowledge_dir: Path | None = self._resolve_knowledge_dir(agy_cfg)
        if router is not None:
            self._router: KnowledgeRouter | None = router
        else:
            self._router = self._create_default_router(agy_cfg)

        if raw_log_path is not None:
            self.raw_log_path = Path(raw_log_path).resolve()
        elif agy_cfg.get("raw_log_path"):
            self.raw_log_path = resolve_path(str(agy_cfg["raw_log_path"]))
        else:
            self.raw_log_path = resolve_path("logs/agy_raw.log")
        self.raw_log_max_bytes = int(agy_cfg.get("raw_log_max_bytes", _DEFAULT_RAW_LOG_MAX_BYTES))
        self._raw_log_lock = threading.Lock()

        self.max_turns = int(agy_cfg.get("max_turns_per_session", 6))
        self.max_screenshots = int(agy_cfg.get("max_screenshots_per_session", 2))
        self.prewarm_after_reset = bool(agy_cfg.get("prewarm_after_reset", True))
        self.auto_cache_web_answers = bool(agy_cfg.get("auto_cache_web_answers", True))
        self.deep_effort = str(agy_cfg.get("deep_effort", "high"))
        self.deep_keywords = [
            str(k).strip().lower() for k in (agy_cfg.get("deep_keywords") or []) if str(k).strip()
        ]

        self._proc: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lines: list[str] = []
        self._lock = threading.Lock()
        self._session_generation = 0

        # Session anti-bloat & dedup state
        self._is_first_turn = True
        self._turn_count = 0
        self._screenshot_count = 0
        self._injected_cards: set[str] = set()
        self._last_turn_summary: str | None = None
        self._campaign_setup: str | None = None
        self.last_usage: dict[str, Any] | None = None
        self.conversation_id: str | None = None
        self.last_turn_used_web: bool = False
        self.last_auto_cached_path: Path | None = None

    @property
    def router(self) -> KnowledgeRouter | None:
        return self._router

    @property
    def campaign_setup(self) -> str | None:
        return self._campaign_setup

    @property
    def model_name(self) -> str:
        return str(self.cfg.get("model", "gemini-4-neon"))

    @property
    def effort_level(self) -> str:
        return str(self.cfg.get("effort", "medium"))

    @staticmethod
    def _resolve_knowledge_dir(agy_cfg: dict[str, Any]) -> Path | None:
        raw_dir = agy_cfg.get("knowledge_dir")
        if raw_dir:
            return resolve_path(str(raw_dir))
        raw_path = agy_cfg.get("knowledge_path")
        if raw_path:
            p = resolve_path(str(raw_path))
            if p.is_dir():
                return p
        return None

    def _create_default_router(self, agy_cfg: dict[str, Any]) -> KnowledgeRouter | None:
        candidates: list[Path] = []
        if agy_cfg.get("knowledge_dir"):
            candidates.append(resolve_path(str(agy_cfg["knowledge_dir"])))
        if agy_cfg.get("knowledge_path"):
            kp = resolve_path(str(agy_cfg["knowledge_path"]))
            if kp not in candidates:
                candidates.append(kp)

        for path in candidates:
            if not path.exists():
                continue
            try:
                return KnowledgeRouter(path)
            except (IsADirectoryError, PermissionError, OSError, json.JSONDecodeError) as exc:
                self.on_log(f"[knowledge] 加载 {path} 失败，尝试回退: {exc}")

        if candidates:
            try:
                return KnowledgeRouter(candidates[0])
            except OSError:
                return None
        return None

    def set_initial_history_context(self, summary_text: str | None) -> None:
        """Seed a compact restored-game summary to inject into the next session's first turn."""
        cleaned = (
            summary_text.strip()
            if isinstance(summary_text, str) and summary_text.strip()
            else None
        )
        with self._lock:
            self._last_turn_summary = cleaned
            if self._turn_count > 0:
                self.close()

    def set_campaign_setup(self, setup_text: str | None) -> None:
        """Set sticky match setup (country/faction, opponents, difficulty) preserved across auto-resets."""
        cleaned = (
            setup_text.strip()
            if isinstance(setup_text, str) and setup_text.strip()
            else None
        )
        with self._lock:
            changed = cleaned != self._campaign_setup
            self._campaign_setup = cleaned
            # If setup changed mid-session, clear dedup so faction cards can re-trigger
            if changed:
                self._injected_cards.clear()

    def set_model_effort(
        self,
        model: str,
        effort: str,
        deep_effort: str | None = None,
        history_context: str | None = None,
    ) -> None:
        """Hot-switch Antigravity model and thinking effort and restart the CLI session cleanly."""
        clean_model = str(model).strip()
        clean_effort = str(effort).strip().lower()
        clean_deep = str(deep_effort).strip().lower() if deep_effort else None
        cleaned_hist = (
            history_context.strip()
            if isinstance(history_context, str) and history_context.strip()
            else None
        )
        with self._lock:
            self.cfg = dict(self.cfg)
            if clean_model:
                self.cfg["model"] = clean_model
            if clean_effort:
                self.cfg["effort"] = clean_effort
            if clean_deep:
                self.cfg["deep_effort"] = clean_deep
                self.deep_effort = clean_deep
            if cleaned_hist is not None:
                self._last_turn_summary = cleaned_hist
            self.close()

    def switch_profile(
        self,
        *,
        system_prompt: str,
        router: KnowledgeRouter | None,
        knowledge_dir: Path | None = None,
        history_context: str | None = None,
        campaign_setup: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        deep_effort: str | None = None,
    ) -> None:
        """Hot-switch AI persona, system prompt, knowledge directory, and restart session cleanly."""
        cleaned_hist = (
            history_context.strip()
            if isinstance(history_context, str) and history_context.strip()
            else None
        )
        cleaned_setup = (
            campaign_setup.strip()
            if isinstance(campaign_setup, str) and campaign_setup.strip()
            else None
        )
        with self._lock:
            self.cfg = dict(self.cfg)
            self.cfg["system_prompt"] = system_prompt
            if model:
                self.cfg["model"] = model
            if effort:
                self.cfg["effort"] = effort
            if deep_effort:
                self.cfg["deep_effort"] = deep_effort
                self.deep_effort = deep_effort
            self._router = router
            self.knowledge_dir = knowledge_dir.resolve() if knowledge_dir is not None else None
            self._last_turn_summary = cleaned_hist
            self._campaign_setup = cleaned_setup
            self.close()

    def _append_raw_log(self, stream: str, line: str) -> None:
        if not line:
            return
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = f"[{ts}] [{stream}] {line}\n"
        with self._raw_log_lock:
            try:
                self.raw_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.raw_log_path.open("a", encoding="utf-8", errors="replace") as f:
                    f.write(entry)
                self._truncate_raw_log_if_needed()
            except OSError:
                pass

    def _truncate_raw_log_if_needed(self) -> None:
        max_bytes = self.raw_log_max_bytes
        if max_bytes <= 0:
            return
        try:
            size = self.raw_log_path.stat().st_size
            if size <= max_bytes:
                return
            keep_bytes = max(max_bytes // 2, 1024) if max_bytes >= 2048 else max(max_bytes // 2, 1)
            with self.raw_log_path.open("rb") as f:
                f.seek(max(0, size - keep_bytes))
                tail = f.read()
            nl_idx = tail.find(b"\n")
            if 0 <= nl_idx < len(tail) - 1:
                tail = tail[nl_idx + 1 :]
            else:
                tail = tail.decode("utf-8", errors="ignore").encode("utf-8")
            with self.raw_log_path.open("wb") as f:
                f.write(tail)
        except OSError:
            pass

    def _resolve_executable(self) -> str:
        exe = str(self.cfg.get("executable", "agy")).strip() or "agy"
        if sys.platform == "win32":
            exe_lower = exe.lower()
            if not exe_lower.endswith((".exe", ".cmd", ".bat")):
                for suffix in (".exe", ".cmd", ".bat"):
                    found_ext = shutil.which(f"{exe}{suffix}")
                    if found_ext:
                        return found_ext
            found = shutil.which(exe)
            if found:
                if not found.lower().endswith(".ps1"):
                    return found
                p = Path(found)
                for suffix in (".exe", ".cmd", ".bat"):
                    sibling = p.with_suffix(suffix)
                    if sibling.is_file():
                        return str(sibling)
        else:
            found = shutil.which(exe)
            if found:
                return found
        raise AgyClientError(
            f"未找到 Antigravity CLI (`{exe}`)。请先安装 Antigravity CLI 并运行 `agy` 完成 Google 账号登录。"
        )

    def _extra_add_dir_args(self) -> list[str]:
        args = ["--add-dir", str(self.screenshots_dir)]
        if (
            self.knowledge_dir is not None
            and self.knowledge_dir.exists()
            and self.knowledge_dir.is_dir()
        ):
            kb_abs = self.knowledge_dir.resolve()
            if kb_abs != self.screenshots_dir:
                args.extend(["--add-dir", str(kb_abs)])
        return args

    def _build_command(self) -> list[str]:
        exe = self._resolve_executable()
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            exe,
            "--model",
            str(self.cfg.get("model", "gemini-4-neon")),
            "--effort",
            str(self.cfg.get("effort", "medium")),
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            *self._extra_add_dir_args(),
        ]
        mode = self.cfg.get("mode")
        if mode:
            cmd.extend(["--mode", str(mode)])
        extra = self.cfg.get("extra_args") or []
        cmd.extend(str(a) for a in extra)
        return cmd

    def _build_deep_command(self, prompt: str) -> list[str]:
        exe = self._resolve_executable()
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            exe,
            "-p",
            prompt,
            "--model",
            str(self.cfg.get("model", "gemini-4-neon")),
            "--effort",
            self.deep_effort,
            "--output-format",
            "json",
            *self._extra_add_dir_args(),
        ]
        mode = self.cfg.get("mode")
        if mode:
            cmd.extend(["--mode", str(mode)])
        extra = self.cfg.get("extra_args") or []
        cmd.extend(str(a) for a in extra)
        return cmd

    def _is_deep_question(self, question: str) -> bool:
        q = question.strip().lower()
        return any(kw in q for kw in self.deep_keywords)

    def _select_knowledge(self, question: str, dedup: bool = True) -> tuple[str | None, list[str]]:
        if self._router is None:
            return None, []
        exclude = self._injected_cards if dedup else None
        cards = self._router.select(
            question,
            exclude_ids=exclude,
            context_hint=self._campaign_setup,
        )
        if not cards:
            return None, []
        card_ids = [str(c.get("id", "")) for c in cards if str(c.get("id", ""))]
        return self._router.format_cards(cards), card_ids

    def _get_deep_guides_index(self) -> str | None:
        if self._router is None:
            return None
        try:
            idx = self._router.format_deep_guides_index()
            return idx or None
        except Exception:
            return None

    def _auto_cache_web_answer(self, question: str, reply: str) -> Path | None:
        """Zero-token local caching when Helium escalated to web search during a turn."""
        if not self.auto_cache_web_answers or self._router is None:
            return None
        clean_q = question.strip()
        clean_r = reply.strip()
        if not clean_q or len(clean_r) < 12:
            return None
        title = clean_q[:24]
        keywords: list[str] = [title]
        if self._campaign_setup:
            keywords.append(self._campaign_setup[:20])
        content = f"问：{clean_q}\n答：{clean_r}"
        if self._campaign_setup:
            content = f"配置：{self._campaign_setup}\n{content}"
        try:
            saved = self._router.save_note(title=title, keywords=keywords, content=content)
            self.on_log(f"[knowledge] 已自动将联网查到的攻略缓存到本地: {saved.name}")
            return saved
        except Exception as exc:
            self.on_log(f"[knowledge] 自动缓存联网攻略失败: {exc}")
            return None

    def _select_knowledge_block(self, question: str, dedup: bool = True) -> str | None:
        block, card_ids = self._select_knowledge(question, dedup=dedup)
        if block and dedup and card_ids:
            self._injected_cards.update(card_ids)
        return block

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if self._proc is not None:
            self.close()

        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        cmd = self._build_command()
        self.on_log(f"启动 Antigravity CLI: {' '.join(cmd)}")
        self._append_raw_log("meta", f"spawn stream-json: {' '.join(cmd)}")

        out_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        stderr_buf: list[str] = []
        self._stdout_queue = out_q
        self._stderr_lines = stderr_buf
        self._is_first_turn = True
        self._turn_count = 0
        self._screenshot_count = 0
        self._injected_cards.clear()
        self.conversation_id = None

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        env = _build_subprocess_env()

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
            args=(self._proc, out_q),
            daemon=True,
        )
        self._reader_thread.start()

        self._stderr_thread = threading.Thread(
            target=self._read_stderr_loop,
            args=(self._proc, stderr_buf),
            daemon=True,
        )
        self._stderr_thread.start()

    def _read_stdout_loop(
        self,
        proc: subprocess.Popen[str],
        out_q: queue.Queue[dict[str, Any] | None],
    ) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                line = raw_line.lstrip("\ufeff").strip()
                if not line:
                    continue
                self._append_raw_log("stdout", line)
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        out_q.put(event)
                except json.JSONDecodeError:
                    self.on_log(f"[agy stdout] {line}")
        except (OSError, ValueError):
            pass
        finally:
            out_q.put(None)

    def _read_stderr_loop(
        self,
        proc: subprocess.Popen[str],
        stderr_buf: list[str],
    ) -> None:
        assert proc.stderr is not None
        try:
            for raw_line in proc.stderr:
                line = raw_line.lstrip("\ufeff").strip()
                if line:
                    self._append_raw_log("stderr", line)
                    stderr_buf.append(line)
                    if len(stderr_buf) > 50:
                        stderr_buf.pop(0)
                    self.on_log(f"[agy stderr] {line}")
        except (OSError, ValueError):
            pass

    def _ask_deep_oneshot(
        self,
        question: str,
        screenshot_path: Path | None,
        on_delta: Callable[[str], None] | None,
    ) -> str:
        """Run an isolated one-shot `agy -p --effort medium` without polluting the main session."""
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        knowledge_block, _card_ids = self._select_knowledge(question, dedup=False)
        prompt = build_user_prompt(
            question=question,
            screenshot_path=screenshot_path,
            system_prompt=self.cfg.get("system_prompt"),
            is_first_turn=True,
            knowledge_block=knowledge_block,
            prev_summary=self._last_turn_summary,
            campaign_setup=self._campaign_setup,
            deep_guides_index=self._get_deep_guides_index(),
        )
        cmd = self._build_deep_command(prompt)
        self.on_log(f"触发深度战略模式 ({self.deep_effort})")
        self._append_raw_log("meta", f"spawn deep one-shot ({self.deep_effort})")

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        timeout = float(self.cfg.get("turn_timeout_seconds", 60))

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=str(self.screenshots_dir.parent),
                env=_build_subprocess_env(),
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            self._append_raw_log("deep-stderr", f"timeout after {int(timeout)}s")
            raise AgyClientError(f"深度模式回复超时 ({int(timeout)}秒)。") from exc

        raw_out = (proc.stdout or "").lstrip("\ufeff").strip()
        raw_err = (proc.stderr or "").lstrip("\ufeff").strip()
        if raw_out:
            self._append_raw_log("deep-stdout", raw_out)
        if raw_err:
            self._append_raw_log("deep-stderr", raw_err)

        envelope: dict[str, Any] | None = None
        if raw_out:
            try:
                parsed = json.loads(raw_out)
                if isinstance(parsed, dict):
                    envelope = parsed
            except json.JSONDecodeError:
                # Fallback if diagnostics preceded a JSON line
                for line in reversed(raw_out.splitlines()):
                    line_s = line.strip()
                    if not line_s:
                        continue
                    try:
                        parsed_line = json.loads(line_s)
                        if isinstance(parsed_line, dict):
                            envelope = parsed_line
                            break
                    except json.JSONDecodeError:
                        continue

        if proc.returncode != 0:
            if envelope is not None:
                _r, err_msg = extract_final_response(envelope)
                if err_msg:
                    raise AgyClientError(f"深度模式调用失败: {err_msg}（详见 logs/agy_raw.log）")
            err = raw_err or raw_out
            raise AgyClientError(f"深度模式调用失败: {err[:240]}")

        if envelope is not None:
            usage = extract_usage(envelope)
            if usage:
                self.last_usage = usage
                self.on_log(f"[agy usage] {json.dumps(usage, ensure_ascii=False)}")
            reply, err_msg = extract_final_response(envelope)
            if err_msg:
                raise AgyClientError(f"{self.model_name} 深度模式返回错误: {err_msg}（详见 logs/agy_raw.log）")
            if not reply:
                summary = _summarize_raw_event(envelope)
                raise AgyClientError(
                    f"{self.model_name} 深度模式未返回有效回复内容（原始输出: {summary}；详见 logs/agy_raw.log）"
                )
        else:
            reply = raw_out
            if not reply:
                detail = f"stderr: {raw_err[:160]}" if raw_err else "stdout 为空"
                raise AgyClientError(
                    f"{self.model_name} 深度模式未返回有效回复内容（{detail}；详见 logs/agy_raw.log）"
                )

        if on_delta and reply:
            on_delta(reply)
        self._update_summary(question, reply)
        return reply

    def _update_summary(self, question: str, reply: str) -> None:
        q_short = question.strip().replace("\n", " ")[:30]
        r_short = reply.strip().replace("\n", " ")[:50]
        self._last_turn_summary = f"问:{q_short}｜答:{r_short}"

    def _schedule_background_recycle(self, target_gen: int) -> None:
        def _recycle() -> None:
            with self._lock:
                if self._session_generation != target_gen:
                    return
                self.on_log(f"达到防膨胀阈值，后台重置并预热新 {self.model_name} 会话...")
                self.close()
                if self.prewarm_after_reset:
                    try:
                        self.start()
                    except Exception as exc:
                        self.on_log(f"后台预热失败（下次提问将自动重试）: {exc}")

        threading.Thread(target=_recycle, daemon=True).start()

    def ask(
        self,
        question: str,
        screenshot_path: Path | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> str:
        """Send a turn to `agy` (or isolated deep one-shot) and return the final response text."""
        if self._is_deep_question(question):
            with self._lock:
                return self._ask_deep_oneshot(question, screenshot_path, on_delta)

        should_recycle = False
        recycle_gen = 0
        cached_path: Path | None = None
        with self._lock:
            self.start()
            assert self._proc is not None and self._proc.stdin is not None
            out_q = self._stdout_queue
            stderr_buf = self._stderr_lines
            self.last_turn_used_web = False
            self.last_auto_cached_path = None

            was_first_turn = self._is_first_turn
            knowledge_block, pending_card_ids = self._select_knowledge(question, dedup=True)
            prompt = build_user_prompt(
                question=question,
                screenshot_path=screenshot_path,
                system_prompt=self.cfg.get("system_prompt"),
                is_first_turn=was_first_turn,
                knowledge_block=knowledge_block,
                prev_summary=self._last_turn_summary if was_first_turn else None,
                campaign_setup=self._campaign_setup if was_first_turn else None,
                deep_guides_index=self._get_deep_guides_index() if was_first_turn else None,
            )
            payload = {"event": "user", "message": {"content": prompt}}
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except OSError as exc:
                self.close()
                raise AgyClientError(f"无法写入 Antigravity CLI stdin: {exc}") from exc

            timeout = float(self.cfg.get("turn_timeout_seconds", 90))
            deadline = time.monotonic() + timeout
            accumulated: list[str] = []
            final_reply = ""
            last_result_event: dict[str, Any] | None = None
            turn_used_web = False

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    raise AgyClientError(f"等待 {self.model_name} 回复超时 ({int(timeout)}秒)。已重置会话。")

                try:
                    event = out_q.get(timeout=min(remaining, 0.5))
                except queue.Empty:
                    continue

                if event is None:
                    stderr_tail = "\n".join(stderr_buf[-5:])
                    self.close()
                    raise AgyClientError(
                        "Antigravity CLI 进程意外退出。"
                        + (f"\n错误日志:\n{stderr_tail}" if stderr_tail else "")
                        + "（详见 logs/agy_raw.log）"
                    )

                conv_id = extract_conversation_id(event)
                if conv_id and conv_id != self.conversation_id:
                    self.conversation_id = conv_id
                    self.on_log(f"[agy session] conversation_id={conv_id}")

                usage = extract_usage(event)
                if usage:
                    self.last_usage = usage
                    self.on_log(f"[agy usage] {json.dumps(usage, ensure_ascii=False)}")

                ev_type = event.get("event")
                if ev_type == "init":
                    continue

                if ev_type == "step_update":
                    web_tool = detect_web_tool_call(event)
                    if web_tool:
                        turn_used_web = True
                        self.on_log(f"[agy web] 检测到联网查最新攻略 ({web_tool})")
                    delta = extract_text_delta(event, streamed_so_far="".join(accumulated))
                    if delta:
                        accumulated.append(delta)
                        if on_delta:
                            on_delta(delta)
                    continue

                if ev_type == "result":
                    last_result_event = event
                    acc_text = "".join(accumulated)
                    final_text, err_msg = extract_final_response(event, accumulated_text=acc_text)
                    if err_msg:
                        if was_first_turn:
                            self.close()
                        raise AgyClientError(f"{self.model_name} 返回错误: {err_msg}（详见 logs/agy_raw.log）")

                    leaked = _result_has_leaked_error(event)
                    if leaked and final_text:
                        self.on_log(
                            f"[agy warn] 忽略 result 中的历史错误残留（本轮已有有效回复）: {leaked[:120]}"
                        )
                        self._append_raw_log(
                            "warn",
                            f"ignored leaked error with valid reply: {leaked[:200]}",
                        )

                    if not final_text:
                        raw_summary = _summarize_raw_event(last_result_event)
                        stderr_tail = " | ".join(stderr_buf[-3:])
                        detail = f"原始 result: {raw_summary}"
                        if stderr_tail:
                            detail += f"；stderr: {stderr_tail[:160]}"
                        if was_first_turn:
                            self.close()
                        raise AgyClientError(
                            f"{self.model_name} 未返回有效回复内容（{detail}；完整原始流见 logs/agy_raw.log）"
                        )

                    missing_tail = _compute_missing_tail(acc_text, final_text)
                    if missing_tail:
                        accumulated.append(missing_tail)
                        if on_delta:
                            on_delta(missing_tail)

                    final_reply = final_text
                    break

            # Commit turn counters & card dedup only after a successful turn
            self._is_first_turn = False
            self._turn_count += 1
            if screenshot_path is not None:
                self._screenshot_count += 1
            if pending_card_ids:
                self._injected_cards.update(pending_card_ids)

            self.last_turn_used_web = turn_used_web
            if turn_used_web:
                cached_path = self._auto_cache_web_answer(question, final_reply)
                self.last_auto_cached_path = cached_path

            self._update_summary(question, final_reply)
            if (
                (self.max_turns > 0 and self._turn_count >= self.max_turns)
                or (self.max_screenshots > 0 and self._screenshot_count >= self.max_screenshots)
            ):
                should_recycle = True
                recycle_gen = self._session_generation

        if cached_path is not None and self.on_auto_cached is not None:
            try:
                self.on_auto_cached(cached_path)
            except Exception:
                pass

        if should_recycle:
            self._schedule_background_recycle(recycle_gen)

        return final_reply

    def reset(self) -> None:
        """Close and clear the current conversation session and summary."""
        with self._lock:
            self._last_turn_summary = None
            self.close()

    def close(self) -> None:
        self._session_generation += 1
        proc = self._proc
        reader_thread = self._reader_thread
        stderr_thread = self._stderr_thread
        self._proc = None
        self._reader_thread = None
        self._stderr_thread = None
        self._is_first_turn = True
        self._turn_count = 0
        self._screenshot_count = 0
        self._injected_cards.clear()
        self.conversation_id = None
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
        current = threading.current_thread()
        for t in (reader_thread, stderr_thread):
            if t is not None and t is not current and t.is_alive():
                t.join(timeout=0.5)
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe and not pipe.closed:
                    pipe.close()
            except OSError:
                pass


class MockAgyClient:
    """Offline mock client for testing the UI and voice workflow without `agy`."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.last_usage: dict[str, Any] | None = None
        self.conversation_id: str | None = "mock-session"
        self._initial_history: str | None = None
        self._campaign_setup: str | None = None
        self._router: KnowledgeRouter | None = _kwargs.get("router")
        self._system_prompt: str = str(_kwargs.get("system_prompt", ""))
        self._model: str = str(_kwargs.get("model", "gemini-4-neon"))
        self._effort: str = str(_kwargs.get("effort", "medium"))
        self.deep_effort: str = str(_kwargs.get("deep_effort", "high"))
        self.knowledge_dir: Path | None = None
        self.last_turn_used_web: bool = False
        self.last_auto_cached_path: Path | None = None

    @property
    def router(self) -> KnowledgeRouter | None:
        return self._router

    @property
    def campaign_setup(self) -> str | None:
        return self._campaign_setup

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def effort_level(self) -> str:
        return self._effort

    def set_initial_history_context(self, summary_text: str | None) -> None:
        self._initial_history = (
            summary_text.strip()
            if isinstance(summary_text, str) and summary_text.strip()
            else None
        )

    def set_campaign_setup(self, setup_text: str | None) -> None:
        self._campaign_setup = (
            setup_text.strip()
            if isinstance(setup_text, str) and setup_text.strip()
            else None
        )

    def set_model_effort(
        self,
        model: str,
        effort: str,
        deep_effort: str | None = None,
        history_context: str | None = None,
    ) -> None:
        if model:
            self._model = str(model).strip()
        if effort:
            self._effort = str(effort).strip().lower()
        if deep_effort:
            self.deep_effort = str(deep_effort).strip().lower()
        if history_context is not None:
            self.set_initial_history_context(history_context)

    def switch_profile(
        self,
        *,
        system_prompt: str,
        router: KnowledgeRouter | None,
        knowledge_dir: Path | None = None,
        history_context: str | None = None,
        campaign_setup: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        deep_effort: str | None = None,
    ) -> None:
        self._system_prompt = system_prompt
        self._router = router
        self.knowledge_dir = knowledge_dir.resolve() if knowledge_dir is not None else None
        if model:
            self._model = str(model).strip()
        if effort:
            self._effort = str(effort).strip().lower()
        if deep_effort:
            self.deep_effort = str(deep_effort).strip().lower()
        self.set_initial_history_context(history_context)
        self.set_campaign_setup(campaign_setup)

    def start(self) -> None:
        pass

    def ask(
        self,
        question: str,
        screenshot_path: Path | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> str:
        shot_note = f"（已收到截图 {screenshot_path.name}）" if screenshot_path else ""
        setup_note = f" [配置:{self._campaign_setup[:16]}]" if self._campaign_setup else ""
        kb_note = ""
        if self._router is not None:
            hits = self._router.select(question, context_hint=self._campaign_setup)
            if hits:
                kb_note = f" [命中本地卡: {', '.join(str(c.get('title', c.get('id'))) for c in hits)}]"
        reply = f"[模拟 {self._model} ({self._effort})]{shot_note}{setup_note}{kb_note} 收到「{question}」：请按当前模式面板检查核心产出并推进关键科技。"
        for chunk in [reply[i : i + 8] for i in range(0, len(reply), 8)]:
            if on_delta:
                on_delta(chunk)
            time.sleep(0.05)
        return reply

    def reset(self) -> None:
        self._initial_history = None

    def close(self) -> None:
        pass
