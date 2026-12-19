"""Persistent conversation history & campaign session restore store for Victoria 3."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_SESSION_NAME = "default"
VALID_ROLES = frozenset({"user", "assistant", "system"})

_WIN_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WIN_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).strip())


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return text[:1]
    return text[: limit - 1].rstrip() + "…"


def _sanitize_session_stem(name: str, max_len: int = 48) -> str:
    """Convert a session name (including CJK like '瑞典1836') into a safe filename stem."""
    cleaned = name.strip().replace("\r", " ").replace("\n", " ")
    cleaned = cleaned.replace("..", "_")
    cleaned = _WIN_INVALID_CHARS_RE.sub("_", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = cleaned.strip(" ._")

    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")

    if not cleaned:
        cleaned = f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    stem_head = cleaned.split(".", 1)[0].upper()
    if stem_head in _WIN_RESERVED_NAMES:
        cleaned = f"session_{cleaned}"

    return cleaned


class HistoryStore:
    """Manages multi-campaign chat logs in ``history/`` with compact cross-restart restore."""

    def __init__(self, history_dir: Path | str = "history") -> None:
        self.history_dir = Path(history_dir)
        self.index_path = self.history_dir / "index.json"
        self._lock = threading.RLock()
        self._active_session: str = DEFAULT_SESSION_NAME
        self._sessions: dict[str, dict[str, str]] = {}
        self._init_store()

    def _init_store(self) -> None:
        with self._lock:
            self.history_dir.mkdir(parents=True, exist_ok=True)
            loaded = self._load_index()
            if not loaded:
                self._recover_from_disk()
            if DEFAULT_SESSION_NAME not in self._sessions and not self._sessions:
                self._register_session_unlocked(DEFAULT_SESSION_NAME)
            if self._active_session not in self._sessions:
                self._active_session = (
                    DEFAULT_SESSION_NAME
                    if DEFAULT_SESSION_NAME in self._sessions
                    else next(iter(self._sessions))
                )
            self._save_index_unlocked()

    def _is_safe_child_filename(self, filename: str) -> bool:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return False
        candidate = (self.history_dir / filename).resolve()
        return self.history_dir.resolve() in candidate.parents

    def _load_index(self) -> bool:
        if not self.index_path.exists():
            return False
        try:
            raw = self.index_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return False

        if not isinstance(data, dict):
            return False

        raw_sessions = data.get("sessions")
        if not isinstance(raw_sessions, dict) or not raw_sessions:
            return False

        parsed_sessions: dict[str, dict[str, str]] = {}
        for name, meta in raw_sessions.items():
            clean_name = str(name).strip()
            if not clean_name:
                continue
            if isinstance(meta, dict):
                fname = str(meta.get("file", "")).strip()
                created_at = str(meta.get("created_at", "")).strip() or _now_iso()
                updated_at = str(meta.get("updated_at", "")).strip() or created_at
                campaign_setup = str(meta.get("campaign_setup", "")).strip()
            else:
                fname = ""
                created_at = _now_iso()
                updated_at = created_at
                campaign_setup = ""

            if not self._is_safe_child_filename(fname):
                fname = self._allocate_filename_unlocked(clean_name, existing_files={m["file"] for m in parsed_sessions.values()})

            parsed_sessions[clean_name] = {
                "file": fname,
                "created_at": created_at,
                "updated_at": updated_at,
                "campaign_setup": campaign_setup,
            }

        if not parsed_sessions:
            return False

        self._sessions = parsed_sessions
        active = str(data.get("active_session", "")).strip()
        self._active_session = active if active in self._sessions else next(iter(self._sessions))
        return True

    def _recover_from_disk(self) -> None:
        """Rebuild session index from existing ``*.jsonl`` files if ``index.json`` is missing/corrupt."""
        self._sessions = {}
        now = _now_iso()
        for jsonl_file in sorted(self.history_dir.glob("*.jsonl"), key=lambda p: p.name.lower()):
            if not jsonl_file.is_file() or jsonl_file.name.startswith("."):
                continue
            session_name = jsonl_file.stem
            if session_name and session_name not in self._sessions:
                self._sessions[session_name] = {
                    "file": jsonl_file.name,
                    "created_at": now,
                    "updated_at": now,
                    "campaign_setup": "",
                }
        if DEFAULT_SESSION_NAME not in self._sessions:
            self._register_session_unlocked(DEFAULT_SESSION_NAME)
        self._active_session = DEFAULT_SESSION_NAME

    def _allocate_filename_unlocked(self, name: str, existing_files: set[str] | None = None) -> str:
        used = existing_files if existing_files is not None else {
            meta["file"] for meta in self._sessions.values()
        }
        stem = _sanitize_session_stem(name)
        candidate = f"{stem}.jsonl"
        idx = 2
        while candidate in used:
            candidate = f"{stem}_{idx}.jsonl"
            idx += 1
        return candidate

    def _register_session_unlocked(self, name: str) -> Path:
        if name not in self._sessions:
            fname = self._allocate_filename_unlocked(name)
            now = _now_iso()
            self._sessions[name] = {
                "file": fname,
                "created_at": now,
                "updated_at": now,
                "campaign_setup": "",
            }
        path = self._session_file_unlocked(name)
        if not path.exists():
            path.touch()
        return path

    def _session_file_unlocked(self, name: str) -> Path:
        meta = self._sessions[name]
        fname = meta["file"]
        if not self._is_safe_child_filename(fname):
            fname = self._allocate_filename_unlocked(name)
            meta["file"] = fname
        return self.history_dir / fname

    def _save_index_unlocked(self) -> None:
        self.history_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "active_session": self._active_session,
                "sessions": self._sessions,
            },
            ensure_ascii=False,
            indent=2,
        )
        tmp_path = self.history_dir / f".index.json.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
                f.write(payload + "\n")
            os.replace(tmp_path, self.index_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _normalize_session_name(name: str) -> str:
        clean = str(name).replace("\r", " ").replace("\n", " ").strip()
        if not clean:
            raise ValueError("存档局名称不能为空")
        return clean

    # ---- Public Session Management API ----

    def list_sessions(self) -> list[str]:
        """Return all available session names."""
        with self._lock:
            return list(self._sessions.keys())

    def get_active_session(self) -> str:
        """Return the currently active session name."""
        with self._lock:
            return self._active_session

    def get_campaign_setup(self, session: str | None = None) -> str:
        """Return the saved match setup (country/faction, opponents, difficulty) for a session."""
        with self._lock:
            target = self._normalize_session_name(session) if session is not None else self._active_session
            meta = self._sessions.get(target)
            if not meta:
                return ""
            return str(meta.get("campaign_setup", "")).strip()

    def set_campaign_setup(self, setup_text: str, session: str | None = None) -> str:
        """Persist match setup (country/faction, opponents, goal) for a session (<=140 chars)."""
        cleaned = _compact_text(setup_text)[:140].strip()
        with self._lock:
            target = self._normalize_session_name(session) if session is not None else self._active_session
            if target not in self._sessions:
                self._register_session_unlocked(target)
            self._sessions[target]["campaign_setup"] = cleaned
            self._sessions[target]["updated_at"] = _now_iso()
            self._save_index_unlocked()
            return cleaned

    def create_session(self, name: str, switch: bool = True) -> str:
        """Create a new game campaign session (idempotent) and optionally switch to it."""
        clean_name = self._normalize_session_name(name)
        with self._lock:
            self._register_session_unlocked(clean_name)
            if switch:
                self._active_session = clean_name
            self._save_index_unlocked()
            return clean_name

    def switch_session(self, name: str) -> str:
        """Switch the active session to ``name`` (auto-creating it if absent)."""
        clean_name = self._normalize_session_name(name)
        with self._lock:
            self._register_session_unlocked(clean_name)
            self._active_session = clean_name
            self._save_index_unlocked()
            return clean_name

    def clear_session(self, session: str | None = None) -> None:
        """Clear all recorded messages in the specified (or active) session."""
        with self._lock:
            target = self._normalize_session_name(session) if session is not None else self._active_session
            if target not in self._sessions:
                self._register_session_unlocked(target)
            path = self._session_file_unlocked(target)
            tmp_path = self.history_dir / f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
            try:
                with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
                    f.write("")
                os.replace(tmp_path, path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            self._sessions[target]["updated_at"] = _now_iso()
            self._save_index_unlocked()

    def delete_session(self, name: str) -> str:
        """Delete a session and its log file; returns the new active session name."""
        clean_name = self._normalize_session_name(name)
        with self._lock:
            if clean_name in self._sessions:
                path = self._session_file_unlocked(clean_name)
                del self._sessions[clean_name]
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass

            if not self._sessions:
                self._register_session_unlocked(DEFAULT_SESSION_NAME)
            if self._active_session not in self._sessions:
                self._active_session = (
                    DEFAULT_SESSION_NAME
                    if DEFAULT_SESSION_NAME in self._sessions
                    else next(iter(self._sessions))
                )
            self._save_index_unlocked()
            return self._active_session

    # ---- Public Message Persistence & Restore API ----

    def append_message(
        self,
        role: str,
        text: str,
        screenshot_path: str | Path | None = None,
        session: str | None = None,
    ) -> dict[str, Any]:
        """Append a single message (``user`` / ``assistant`` / ``system``) to the session log."""
        clean_role = str(role).strip().lower()
        if clean_role not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role!r}; expected one of {sorted(VALID_ROLES)}")

        shot_str = str(screenshot_path) if screenshot_path else None
        record: dict[str, Any] = {
            "timestamp": _now_iso(),
            "role": clean_role,
            "text": str(text),
            "screenshot": shot_str,
        }

        with self._lock:
            target = self._normalize_session_name(session) if session is not None else self._active_session
            path = self._register_session_unlocked(target)
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
            self._sessions[target]["updated_at"] = record["timestamp"]
            self._save_index_unlocked()
        return record

    def append_turn(
        self,
        question: str,
        reply: str,
        screenshot_path: str | Path | None = None,
        session: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Persist a complete user question + assistant reply turn to the session log."""
        ts = _now_iso()
        shot_str = str(screenshot_path) if screenshot_path else None
        user_rec: dict[str, Any] = {
            "timestamp": ts,
            "role": "user",
            "text": str(question),
            "screenshot": shot_str,
        }
        assistant_rec: dict[str, Any] = {
            "timestamp": ts,
            "role": "assistant",
            "text": str(reply),
            "screenshot": None,
        }

        with self._lock:
            target = self._normalize_session_name(session) if session is not None else self._active_session
            path = self._register_session_unlocked(target)
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(user_rec, ensure_ascii=False) + "\n")
                f.write(json.dumps(assistant_rec, ensure_ascii=False) + "\n")
                f.flush()
            self._sessions[target]["updated_at"] = ts
            self._save_index_unlocked()
        return user_rec, assistant_rec

    def load_messages(self, limit: int = 50, session: str | None = None) -> list[dict[str, Any]]:
        """Load the most recent ``limit`` messages (oldest-first) for UI rendering."""
        with self._lock:
            target = self._normalize_session_name(session) if session is not None else self._active_session
            if target not in self._sessions:
                return []
            path = self._session_file_unlocked(target)
            if not path.exists():
                return []
            try:
                raw_lines = path.read_text(encoding="utf-8-sig").splitlines()
            except OSError:
                return []

        messages: list[dict[str, Any]] = []
        for raw_line in raw_lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            role = str(obj.get("role", "")).strip().lower()
            if role not in VALID_ROLES:
                continue
            messages.append(
                {
                    "timestamp": str(obj.get("timestamp", "")),
                    "role": role,
                    "text": str(obj.get("text", "")),
                    "screenshot": str(obj["screenshot"]) if obj.get("screenshot") else None,
                }
            )

        if limit > 0 and len(messages) > limit:
            return messages[-limit:]
        return messages

    def get_last_turn(self, session: str | None = None) -> tuple[str, str] | None:
        """Return the latest ``(question, reply)`` pair in the session, or ``None``."""
        turns = self._extract_turns(self.load_messages(limit=0, session=session))
        return turns[-1] if turns else None

    @staticmethod
    def _extract_turns(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
        """Pair chronological user/assistant messages into ``(question, reply)`` tuples."""
        turns: list[tuple[str, str]] = []
        pending_q: str | None = None

        for msg in messages:
            role = msg.get("role")
            text = _compact_text(msg.get("text", ""))
            if not text:
                continue
            if role == "user":
                if pending_q is not None:
                    turns.append((pending_q, ""))
                pending_q = text
            elif role == "assistant":
                if pending_q is not None:
                    turns.append((pending_q, text))
                    pending_q = None
                else:
                    turns.append(("", text))

        if pending_q is not None:
            turns.append((pending_q, ""))

        return turns

    def build_restore_context(
        self,
        max_turns: int = 3,
        max_chars: int = 240,
        session: str | None = None,
    ) -> str | None:
        """Build an ultra-compact cross-restart summary (strictly ``<= max_chars``).

        Designed to restore campaign state (country/recent Q&A) into a fresh ``agy``
        process at minimal token cost (~100-150 tokens).
        """
        if max_turns <= 0 or max_chars <= 0:
            return None

        with self._lock:
            target = self._normalize_session_name(session) if session is not None else self._active_session
        messages = self.load_messages(limit=max(max_turns * 4, 20), session=target)
        turns = self._extract_turns(messages)
        if not turns:
            return None

        recent = turns[-max_turns:]

        prefix = f"存档[{target}]｜" if target != DEFAULT_SESSION_NAME else ""
        if len(prefix) >= max_chars - 12:
            prefix = ""

        # Fast path: full recent turns already fit within max_chars
        def _fmt_pair(q: str, a: str) -> str:
            if q and a:
                return f"问:{q}/答:{a}"
            if q:
                return f"问:{q}"
            return f"答:{a}"

        full_text = prefix + "；".join(_fmt_pair(q, a) for q, a in recent)
        if len(full_text) <= max_chars:
            return full_text

        # Drop oldest turns if remaining budget per turn would be too cramped
        budget = max_chars - len(prefix)
        while len(recent) > 1 and (budget - (len(recent) - 1)) // len(recent) < 22:
            recent = recent[1:]

        sep_chars = len(recent) - 1
        per_turn = max(6, (budget - sep_chars) // len(recent))

        formatted_parts: list[str] = []
        for q, a in recent:
            if q and a:
                inner = max(4, per_turn - 5)  # len("问:") + len("/答:") == 5
                q_lim = max(2, int(inner * 0.38))
                a_lim = max(2, inner - q_lim)
                # Give unused budget from one side to the other
                if len(q) < q_lim:
                    a_lim += q_lim - len(q)
                elif len(a) < a_lim:
                    q_lim += a_lim - len(a)
                formatted_parts.append(f"问:{_truncate(q, q_lim)}/答:{_truncate(a, a_lim)}")
            elif q:
                formatted_parts.append(f"问:{_truncate(q, max(2, per_turn - 2))}")
            else:
                formatted_parts.append(f"答:{_truncate(a, max(2, per_turn - 2))}")

        result = prefix + "；".join(formatted_parts)
        if len(result) > max_chars:
            result = _truncate(result, max_chars)
        return result or None


_SETUP_TRIGGERS = (
    "这局选",
    "这把选",
    "本局选",
    "我选了",
    "我选的",
    "开局选",
    "选的是",
    "玩的是",
    "我玩的",
    "本局配置",
    "开局配置",
    "配置是",
    "对手有",
    "对手是",
    "邻居是",
    "邻居有",
    "旁边是",
    "旁边有",
    "神级难度",
    "铁人模式",
)


def extract_campaign_setup_candidate(text: str) -> str | None:
    """Detect when the player states their match setup (country/faction, opponents, difficulty)."""
    cleaned = _compact_text(text)
    if len(cleaned) < 5 or len(cleaned) > 160:
        return None
    if any(trigger in cleaned for trigger in _SETUP_TRIGGERS):
        return cleaned[:140]
    return None

