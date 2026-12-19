"""Comprehensive QA test suite for Victoria 3 Real-Time Voice Assistant.

Covers:
1. Real Antigravity CLI (`agy` 1.5+) nested & flat NDJSON protocol simulation,
   missingTail completion, historical error-leak guard, usage/conversation_id
   extraction, 6-turn/2-screenshot anti-bloat auto-reset, cross-restart history
   injection, deep_keywords one-shot bypass, `--add-dir`, and rolling raw logs.
2. Soft sine/harmonic cue synthesis (zero clipping, zero NaN/Inf, exact zero
   endpoints), Markdown speech cleaning, multi-engine TTS (`edge`/`sapi`/`auto`)
   fallback, echo-suppression `on_speaking_changed` ordering, and `interrupt()`.
3. Local `knowledge/` Markdown folder & `KnowledgeRouter` (all 11 cards <=310
   chars, Sweden opening precision, zero generic false hits, BOM/CRLF & plain
   frontmatter-less `.md`, `save_note()` hot-reload & Windows filename safety).
4. `HistoryStore` multi-campaign persistence, full restart restoration,
   compact `build_restore_context()` budgeting, and corruption recovery.
5. Voice command state machine (including manual-record "一开始" regression),
   TTS echo-mute vs user-pause separation, hotkey normalization, JPEG 1440px
   Q80 screenshot capture, config parity, and full module/syntax integrity.
"""

from __future__ import annotations

import ast
import json
import math
import py_compile
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from src.agy_client import (
    AgyClientError,
    AgyStreamClient,
    MockAgyClient,
    _compute_missing_tail,
    build_user_prompt,
    detect_web_tool_call,
    extract_conversation_id,
    extract_final_response,
    extract_text_delta,
    extract_usage,
)
from src.audio_feedback import (
    AudioCuePlayer,
    LocalTTS,
    VoiceSpeaker,
    clean_text_for_speech,
    play_cue,
    synthesize_cue,
)
from src.config import (
    APP_ROOT,
    DEFAULT_CONFIG,
    load_config,
    resolve_path,
    resolve_ui_font_family,
)
from src.game_profiles import (
    MODEL_PRESETS,
    build_game_profiles,
    format_model_short_name,
    load_last_active_game,
    load_saved_model_selection,
    load_saved_monitor_index,
    load_saved_overlay_anchor,
    load_saved_overlay_enabled,
    match_model_preset_label,
    save_last_active_game,
    save_model_selection,
    save_monitor_index,
    save_overlay_anchor,
    save_overlay_enabled,
)
from src.history_store import HistoryStore, extract_campaign_setup_candidate
from src.hotkeys import (
    GlobalHotkeyManager,
    format_hotkey_label,
    is_grave_binding,
    is_grave_key,
    normalize_hotkey,
    parse_grave_combo,
)
from src.knowledge_router import KnowledgeRouter, sanitize_filename
from src.overlay_tray import (
    STATE_HIDDEN,
    STATE_PINNED,
    STATE_READING,
    STATE_RECORDING,
    STATE_STREAMING,
    STATE_THINKING,
    STATE_TOAST_SHOT,
    STATE_TRANSCRIBING,
    InGameOverlayTray,
    choose_card_height_dp,
    compute_auto_hide_seconds,
    compute_relative_anchor,
    compute_slide_start_y,
    compute_tray_geometry,
)
from src.screen_capture import (
    ScreenCapturer,
    describe_monitors,
    normalize_monitor_choice,
    select_monitor_index,
)
from src.voice_engine import (
    VoiceCommandStateMachine,
    VoiceListener,
    clean_whisper_transcript,
)
from src import win32_overlay


# =============================================================================
# 1. Antigravity CLI (`agy` 1.5+) Protocol & Persistent Client Tests
# =============================================================================


class TestAgyProtocolHelpers(unittest.TestCase):
    """Unit tests for prompt building and nested/flat NDJSON event helpers."""

    def test_build_user_prompt_first_and_subsequent_turns(self) -> None:
        p1 = build_user_prompt(
            question="现在该建什么厂？",
            screenshot_path=Path("/tmp/vic3_test.jpg"),
            system_prompt="简短回答。",
            is_first_turn=True,
            knowledge_block="[参考知识]\n- 【经济】木铁工具",
            prev_summary="存档[瑞典1836]｜问:赤字/答:停建",
        )
        self.assertIn("[系统设定]", p1)
        self.assertIn("[上轮简记]", p1)
        self.assertIn("存档[瑞典1836]", p1)
        self.assertIn("[参考知识]", p1)
        self.assertIn("vic3_test.jpg", p1)
        self.assertIn("玩家提问：现在该建什么厂？", p1)

        p2 = build_user_prompt(
            question="接下来呢？",
            screenshot_path=None,
            system_prompt="简短回答。",
            is_first_turn=False,
            knowledge_block=None,
            prev_summary="不应出现在非首轮",
        )
        self.assertNotIn("[系统设定]", p2)
        self.assertNotIn("[上轮简记]", p2)
        self.assertNotIn("[参考知识]", p2)
        self.assertNotIn("[主屏截图]", p2)
        self.assertEqual(p2, "玩家提问：接下来呢？")

    def test_extract_nested_and_flat_events(self) -> None:
        init_ev = {"event": "init", "init": {"conversation_id": "conv-nested-1"}}
        self.assertEqual(extract_conversation_id(init_ev), "conv-nested-1")
        self.assertIsNone(extract_text_delta(init_ev))

        # Real agy 1.5+ nested step_update with text_delta and usage
        su_active = {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "ACTIVE",
                "text_delta": "先建铁矿",
                "usage": {"input_tokens": 1100, "output_tokens": 20},
            },
        }
        self.assertEqual(extract_text_delta(su_active), "先建铁矿")
        self.assertEqual(extract_usage(su_active), {"input_tokens": 1100, "output_tokens": 20})

        # Non-response step types must be ignored
        for ignored_type in ("tool", "tool_call", "tool_result", "thinking", "thought", "checkpoint", "user_input"):
            ev_noise = {
                "event": "step_update",
                "step_update": {
                    "step_type": ignored_type,
                    "state": "ACTIVE",
                    "text_delta": "SHOULD_IGNORE",
                    "text": "SHOULD_IGNORE",
                },
            }
            self.assertIsNone(extract_text_delta(ev_noise), f"Failed to filter step_type={ignored_type}")

        # DONE snapshot dedup & missing tail
        su_done = {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "DONE",
                "text": "先建铁矿和工具厂。",
            },
        }
        self.assertEqual(extract_text_delta(su_done, streamed_so_far=""), "先建铁矿和工具厂。")
        self.assertEqual(extract_text_delta(su_done, streamed_so_far="先建铁矿"), "和工具厂。")
        self.assertIsNone(extract_text_delta(su_done, streamed_so_far="先建铁矿和工具厂。"))

        # Legacy nested `step.agent_response` and flat top-level delta compatibility
        legacy_ev = {
            "event": "step_update",
            "step": {"agent_response": {"text_delta": "旧版格式"}},
            "usage": {"input_tokens": 200, "output_tokens": 10},
        }
        self.assertEqual(extract_text_delta(legacy_ev), "旧版格式")
        self.assertEqual(extract_usage(legacy_ev), {"input_tokens": 200, "output_tokens": 10})
        self.assertEqual(
            extract_text_delta({"event": "step_update", "text_delta": "平铺增量"}),
            "平铺增量",
        )

    def test_extract_final_response_and_error_leak_guard(self) -> None:
        # Nested stream-json result with SUCCESS
        nested_ok = {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "按F3建工具厂。",
                "error": "",
                "conversation_id": "conv-res-9",
                "usage": {"input_tokens": 1500, "output_tokens": 35},
            },
        }
        self.assertEqual(extract_final_response(nested_ok), ("按F3建工具厂。", None))
        self.assertEqual(extract_usage(nested_ok), {"input_tokens": 1500, "output_tokens": 35})
        self.assertEqual(extract_conversation_id(nested_ok), "conv-res-9")

        # Flat json envelope (agy -p --output-format json)
        flat_ok = {"status": "SUCCESS", "response": "深度战略建议。", "usage": {"input_tokens": 900}}
        self.assertEqual(extract_final_response(flat_ok), ("深度战略建议。", None))
        self.assertEqual(extract_final_response({"status": "ok", "response": "ok格式"}), ("ok格式", None))

        # Historical error leak (agy v1.5.10): error present, but valid response OR accumulated text exists
        leaked_with_response = {
            "event": "result",
            "result": {
                "status": "ERROR",
                "response": "有效回复不被误杀。",
                "error": "previous turn tool error",
            },
        }
        self.assertEqual(extract_final_response(leaked_with_response), ("有效回复不被误杀。", None))

        leaked_with_accumulated = {
            "event": "result",
            "result": {"status": "FAILED", "response": "", "error": "stale error"},
        }
        self.assertEqual(
            extract_final_response(leaked_with_accumulated, accumulated_text="流式已收到内容"),
            ("流式已收到内容", None),
        )

        # Genuine error with empty response & empty accumulated text MUST report error
        real_err = {
            "event": "result",
            "result": {"status": "ERROR", "response": "", "error": {"message": "quota exceeded"}},
        }
        self.assertEqual(extract_final_response(real_err), ("", "quota exceeded"))

        status_only_err = {"event": "result", "result": {"status": "INTERRUPTED", "response": ""}}
        text, err = extract_final_response(status_only_err)
        self.assertEqual(text, "")
        self.assertIn("INTERRUPTED", err or "")

    def test_compute_missing_tail_edge_cases(self) -> None:
        self.assertEqual(_compute_missing_tail("", "短回复"), "短回复")
        self.assertEqual(_compute_missing_tail("先建", "先建工具厂。"), "工具厂。")
        self.assertEqual(_compute_missing_tail("先建工具厂。", "先建工具厂。"), "")
        self.assertEqual(_compute_missing_tail("先建\r\n工具厂", "先建\n工具厂。"), "。")
        self.assertEqual(_compute_missing_tail("   ", "短回复"), "短回复")
        # Non-overlapping post-tool text gets newline separator
        self.assertEqual(_compute_missing_tail("正在查看截图", "建议扩铁矿。"), "\n建议扩铁矿。")


class TestAgyStreamClientIntegration(unittest.TestCase):
    """End-to-end subprocess simulations for `AgyStreamClient` and `MockAgyClient`."""

    def _base_cfg(self, tmp_dir: Path, **overrides: object) -> dict:
        cfg: dict = {
            "executable": sys.executable,
            "model": "gemini-helium",
            "effort": "low",
            "deep_effort": "medium",
            "deep_keywords": ["深度规划", "长期规划", "复盘"],
            "mode": "auto",
            "turn_timeout_seconds": 10,
            "max_turns_per_session": 6,
            "max_screenshots_per_session": 2,
            "prewarm_after_reset": False,
            "knowledge_path": str(resolve_path("knowledge/vic3")),
            "knowledge_dir": str(resolve_path("knowledge/vic3")),
            "raw_log_path": str(tmp_dir / "logs" / "agy_raw.log"),
            "system_prompt": "简短回答。",
        }
        cfg.update(overrides)
        return cfg

    def test_nested_stream_missing_tail_bom_usage_and_raw_log(self) -> None:
        fake_script = (
            "import json, sys\n"
            "print('\\ufeff' + json.dumps({'event': 'init', 'init': {'conversation_id': 'conv-v15'}}, ensure_ascii=False), flush=True)\n"
            "print('startup diagnostic info', file=sys.stderr, flush=True)\n"
            "for line in sys.stdin:\n"
            "    _msg = json.loads(line)\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'thinking', 'state': 'ACTIVE', 'text_delta': '隐藏思考'}}, ensure_ascii=False), flush=True)\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'ACTIVE', 'text_delta': '先在斯韦阿兰'}}, ensure_ascii=False), flush=True)\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'ACTIVE', 'text_delta': '建铁矿'}}, ensure_ascii=False), flush=True)\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE', 'text': '先在斯韦阿兰建铁矿'}}, ensure_ascii=False), flush=True)\n"
            "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'conversation_id': 'conv-v15', 'usage': {'input_tokens': 812, 'output_tokens': 24}, 'response': '先在斯韦阿兰建铁矿和工具厂。', 'error': ''}}, ensure_ascii=False), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            raw_log = tmp_dir / "logs" / "agy_raw.log"
            cfg = self._base_cfg(tmp_dir, raw_log_path=str(raw_log), raw_log_max_bytes=4096)
            client = AgyStreamClient(cfg, screenshots_dir=tmp_dir / "shots")
            self.addCleanup(client.close)

            # Verify --add-dir includes both screenshots_dir and knowledge_dir
            with patch.object(client, "_resolve_executable", return_value="agy"):
                cmd = client._build_command()
                deep_cmd = client._build_deep_command("test")
            self.assertIn(str((tmp_dir / "shots").resolve()), cmd)
            self.assertIn(str(resolve_path("knowledge/vic3").resolve()), cmd)
            self.assertIn(str(resolve_path("knowledge/vic3").resolve()), deep_cmd)

            deltas: list[str] = []
            with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_script]):
                reply = client.ask("一开始选瑞典有哪些好的套路", on_delta=deltas.append)

            self.assertEqual(reply, "先在斯韦阿兰建铁矿和工具厂。")
            # Deltas must include the streamed parts + auto-filled missing tail, with NO duplication or thinking leak
            self.assertEqual(deltas, ["先在斯韦阿兰", "建铁矿", "和工具厂。"])
            self.assertEqual("".join(deltas), reply)
            self.assertEqual(client.conversation_id, "conv-v15")
            self.assertEqual(client.last_usage, {"input_tokens": 812, "output_tokens": 24})

            # Raw log must capture stdout & stderr
            self.assertTrue(raw_log.exists())
            log_text = raw_log.read_text(encoding="utf-8")
            self.assertIn("conv-v15", log_text)
            self.assertIn("startup diagnostic info", log_text)

            # Verify rolling truncation cap works cleanly
            small_log = tmp_dir / "logs" / "tiny.log"
            client.raw_log_path = small_log
            client.raw_log_max_bytes = 256
            for i in range(40):
                client._append_raw_log("stdout", f"line-{i}-" + ("x" * 20))
            self.assertLessEqual(small_log.stat().st_size, 256)

    def test_short_reply_without_deltas_done_and_result_only(self) -> None:
        fake_script = (
            "import json, sys\n"
            "print(json.dumps({'event': 'init', 'init': {'conversation_id': 'conv-short'}}), flush=True)\n"
            "idx = 0\n"
            "for _line in sys.stdin:\n"
            "    idx += 1\n"
            "    if idx == 1:\n"
            "        # Case 1: DONE snapshot + matching result (no ACTIVE delta)\n"
            "        print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE', 'text': '按F3建铁矿'}}, ensure_ascii=False), flush=True)\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '按F3建铁矿'}}, ensure_ascii=False), flush=True)\n"
            "    else:\n"
            "        # Case 2: No step_update at all, only result.result.response\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '按Ctrl+B停建'}}, ensure_ascii=False), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            client = AgyStreamClient(self._base_cfg(tmp_dir), screenshots_dir=tmp_dir / "shots")
            self.addCleanup(client.close)

            with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_script]):
                d1: list[str] = []
                r1 = client.ask("你好", on_delta=d1.append)
                self.assertEqual(r1, "按F3建铁矿")
                self.assertEqual(d1, ["按F3建铁矿"])

                d2: list[str] = []
                r2 = client.ask("怎么停建", on_delta=d2.append)
                self.assertEqual(r2, "按Ctrl+B停建")
                self.assertEqual(d2, ["按Ctrl+B停建"])

    def test_historical_error_leak_does_not_kill_turn_and_empty_result_raises(self) -> None:
        fake_script = (
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    content = json.loads(line)['message']['content']\n"
            "    if '触发空回复' in content:\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': ''}}), flush=True)\n"
            "    elif '检查首轮设定' in content:\n"
            "        has_sp = '[系统设定]' in content\n"
            "        has_prev = '存档[瑞典1836]' in content\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': f'sp={has_sp};prev={has_prev}'}}), flush=True)\n"
            "    else:\n"
            "        # Simulate agy v1.5.10 leaked historical error with valid reply\n"
            "        print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'ACTIVE', 'text_delta': '稳住财政先降税'}}, ensure_ascii=False), flush=True)\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'leaked prior tool error', 'response': '稳住财政先降税。'}}, ensure_ascii=False), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logs: list[str] = []
            client = AgyStreamClient(
                self._base_cfg(tmp_dir),
                screenshots_dir=tmp_dir / "shots",
                on_log=logs.append,
            )
            self.addCleanup(client.close)
            client.set_initial_history_context("存档[瑞典1836]｜问:开局/答:建铁矿")

            with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_script]):
                # Turn 1 empty result raises diagnostic error and closes proc so Turn 1 context isn't lost
                with self.assertRaises(AgyClientError) as ctx:
                    client.ask("触发空回复")
                self.assertIn("logs/agy_raw.log", str(ctx.exception))
                self.assertIn("原始 result", str(ctx.exception))

                # Retry still gets [系统设定] and restored history context!
                r_retry = client.ask("检查首轮设定")
                self.assertEqual(r_retry, "sp=True;prev=True")

                # Turn with leaked historical error succeeds and logs a warning
                deltas: list[str] = []
                r_leaked = client.ask("财政赤字怎么办", on_delta=deltas.append)
                self.assertEqual(r_leaked, "稳住财政先降税。")
                self.assertEqual("".join(deltas), "稳住财政先降税。")
                self.assertTrue(any("[agy warn]" in m for m in logs))

    def test_six_turns_and_two_screenshots_auto_reset_with_restore_context(self) -> None:
        fake_script = (
            "import json, os, sys\n"
            "pid = os.getpid()\n"
            "for line in sys.stdin:\n"
            "    content = json.loads(line)['message']['content']\n"
            "    has_sp = '[系统设定]' in content\n"
            "    has_kb = '[参考知识]' in content\n"
            "    has_prev = '[上轮简记]' in content\n"
            "    has_restore = '存档[瑞典1836]' in content\n"
            "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'usage': {'input_tokens': 400}, "
            "'response': f'pid={pid};sp={has_sp};kb={has_kb};prev={has_prev};restore={has_restore}'}}), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = self._base_cfg(
                tmp_dir,
                max_turns_per_session=6,
                max_screenshots_per_session=2,
                prewarm_after_reset=False,
            )
            client = AgyStreamClient(cfg, screenshots_dir=tmp_dir / "shots")
            self.addCleanup(client.close)
            client.set_initial_history_context("存档[瑞典1836]｜问:瑞典开局/答:斯韦阿兰建铁矿")

            with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_script]):
                # Turn 1: injects initial restore context + Sweden card
                r1 = client.ask("瑞典开局建什么")
                self.assertIn("sp=True;kb=True;prev=True;restore=True", r1)
                pid1 = r1.split(";")[0]

                # Turns 2..6: same process, Sweden card deduped (kb=False), no [系统设定]
                for i in range(2, 7):
                    ri = client.ask(f"瑞典开局第{i}问")
                    self.assertIn(pid1, ri)
                    self.assertIn("sp=False;kb=False;prev=False", ri)

                # Wait briefly for background recycle after turn 6
                deadline = time.monotonic() + 2.0
                while client._proc is not None and time.monotonic() < deadline:
                    time.sleep(0.02)

                # Turn 7: brand-new process, carries zero-cost prev_summary & re-injects Sweden card
                r7 = client.ask("瑞典开局下一步")
                pid2 = r7.split(";")[0]
                self.assertNotEqual(pid1, pid2)
                self.assertIn("sp=True;kb=True;prev=True;restore=False", r7)

                # Screenshot threshold test (2 screenshots trigger recycle even with <6 turns)
                shot1 = tmp_dir / "shots" / "s1.jpg"
                shot2 = tmp_dir / "shots" / "s2.jpg"
                shot1.parent.mkdir(parents=True, exist_ok=True)
                shot1.write_bytes(b"jpg1")
                shot2.write_bytes(b"jpg2")

                r8 = client.ask("看下这图", screenshot_path=shot1)
                self.assertIn(pid2, r8)
                r9 = client.ask("再看下这图", screenshot_path=shot2)
                self.assertIn(pid2, r9)

                deadline = time.monotonic() + 2.0
                while client._proc is not None and time.monotonic() < deadline:
                    time.sleep(0.02)

                r10 = client.ask("重置后测试")
                pid3 = r10.split(";")[0]
                self.assertNotEqual(pid2, pid3)
                self.assertIn("sp=True", r10)

    def test_deep_keyword_oneshot_bypass_and_windows_ps1_skip(self) -> None:
        fake_oneshot = (
            "import json\n"
            "print('diagnostic banner before json')\n"
            "print(json.dumps({'status': 'SUCCESS', 'usage': {'input_tokens': 950}, 'response': '深度战略回复'}, ensure_ascii=False))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            raw_log = tmp_dir / "logs" / "agy_raw.log"
            cfg = self._base_cfg(tmp_dir, raw_log_path=str(raw_log))
            client = AgyStreamClient(cfg, screenshots_dir=tmp_dir / "shots")
            self.addCleanup(client.close)

            with patch.object(client, "_build_deep_command", return_value=[sys.executable, "-c", fake_oneshot]):
                deltas: list[str] = []
                reply = client.ask("帮我做个瑞典长期深度规划", on_delta=deltas.append)

            self.assertEqual(reply, "深度战略回复")
            self.assertEqual(deltas, ["深度战略回复"])
            self.assertEqual(client.last_usage, {"input_tokens": 950})
            self.assertIsNone(client._proc)
            self.assertIn("deep-stdout", raw_log.read_text(encoding="utf-8"))

            # Windows executable resolution must skip .ps1 and prefer .exe/.cmd
            fake_bin = tmp_dir / "bin"
            fake_bin.mkdir()
            ps1_path = fake_bin / "agy.ps1"
            cmd_path = fake_bin / "agy.cmd"
            ps1_path.write_text("# ps1", encoding="utf-8")
            cmd_path.write_text("@echo off", encoding="utf-8")

            client_win = AgyStreamClient(self._base_cfg(tmp_dir, executable="agy"), screenshots_dir=tmp_dir / "shots")
            with patch("src.agy_client.sys.platform", "win32"), patch(
                "src.agy_client.shutil.which",
                side_effect=lambda name: str(ps1_path) if name == "agy" else None,
            ):
                resolved = client_win._resolve_executable()
            self.assertEqual(resolved, str(cmd_path))

    def test_mock_agy_client_contract(self) -> None:
        router = KnowledgeRouter(resolve_path("knowledge/vic3"))
        mock_client = MockAgyClient(router=router)
        self.assertIs(mock_client.router, router)
        mock_client.set_initial_history_context("存档[瑞典1836]｜问:a/答:b")
        deltas: list[str] = []
        with patch("src.agy_client.time.sleep", return_value=None):
            reply = mock_client.ask("怎么造铁矿", on_delta=deltas.append)
        self.assertEqual("".join(deltas), reply)
        self.assertIn("怎么造铁矿", reply)

        stellaris_router = KnowledgeRouter(resolve_path("knowledge/stellaris"))
        mock_client.switch_profile(
            system_prompt="群星测试提示词",
            router=stellaris_router,
            knowledge_dir=resolve_path("knowledge/stellaris"),
            history_context="存档[地球2200]",
        )
        self.assertIs(mock_client.router, stellaris_router)
        mock_client.reset()
        mock_client.close()


# =============================================================================
# 2. Gentle Cue Synthesis & Multi-Engine Chinese TTS Tests
# =============================================================================


class TestAudioFeedbackAndTTS(unittest.TestCase):
    """Tests for click-free sine cues, Markdown cleaning, TTS fallbacks, and echo guard."""

    def test_synthesize_cue_waveforms_no_clipping_no_nan_zero_endpoints(self) -> None:
        expected_ms = {"start": 140, "stop": 140, "screenshot": 75, "error": 205}
        sr = 22050
        vol = 0.18

        for kind, ms in expected_ms.items():
            wave = synthesize_cue(kind, sample_rate=sr, volume=vol)
            self.assertGreater(len(wave), 100, f"Cue {kind} unexpectedly short")
            expected_len = int(round(ms / 1000.0 * sr))
            self.assertAlmostEqual(len(wave), expected_len, delta=5, msg=f"Duration mismatch for {kind}")

            # Exact zero start/end eliminates speaker clicks/pops
            self.assertEqual(float(wave[0]), 0.0, f"{kind} first sample must be 0.0")
            self.assertEqual(float(wave[-1]), 0.0, f"{kind} last sample must be 0.0")

            # No NaN/Inf, no clipping, peak strictly <= vol, non-silent body
            peak = 0.0
            for s in wave:
                fv = float(s)
                self.assertTrue(math.isfinite(fv), f"{kind} contains non-finite sample")
                av = abs(fv)
                if av > peak:
                    peak = av
            self.assertGreater(peak, 0.05, f"{kind} peak too quiet/silent")
            self.assertLessEqual(peak, vol + 1e-4, f"{kind} exceeded target volume")
            self.assertLessEqual(peak, 1.0, f"{kind} clipped above 1.0")

        # Edge cases: zero/NaN volume and unknown cue kind
        zero_wave = synthesize_cue("start", sample_rate=sr, volume=0.0)
        self.assertTrue(all(float(s) == 0.0 for s in zero_wave))
        nan_wave = synthesize_cue("start", sample_rate=sr, volume=float("nan"))
        self.assertTrue(all(float(s) == 0.0 for s in nan_wave))
        self.assertEqual(len(synthesize_cue("nonexistent", sample_rate=sr, volume=vol)), 0)

    def test_play_cue_silent_degradation_and_wrapper(self) -> None:
        # Must never raise or call winsound.Beep even without sounddevice
        play_cue("start", enabled=False)
        play_cue("unknown_kind", enabled=True)
        with patch("src.audio_feedback._play_waveform_sounddevice", return_value=False) as mock_play:
            player = AudioCuePlayer(enabled=True, volume=0.2)
            player.play("stop")
            time.sleep(0.05)
            mock_play.assert_called_once()
            player.set_enabled(False)
            player.set_volume(0.12)
            self.assertFalse(player.enabled)
            self.assertAlmostEqual(player.volume, 0.12)

    def test_clean_text_for_speech_markdown_and_english_parentheses(self) -> None:
        raw = (
            "### 瑞典开局建议\n"
            "- 点 **F3 建筑**（Construction Sectors）先造 `铁矿`（Iron Mine）[1]\n"
            "- 关注生活水平(SoL / Standard of Living)，版本（1.9+）按 (Alt+1) 生产透镜\n"
            "详见 [维基攻略](https://vic3.paradoxwikis.com/Sweden) https://example.com"
        )
        cleaned = clean_text_for_speech(raw)
        for forbidden in ("###", "**", "`", "[1]", "http", "Construction Sectors", "Iron Mine", "SoL"):
            self.assertNotIn(forbidden, cleaned)
        self.assertIn("瑞典开局建议", cleaned)
        self.assertIn("F3 建筑", cleaned)
        self.assertIn("铁矿", cleaned)
        self.assertIn("1.9+", cleaned)
        self.assertIn("Alt+1", cleaned)
        self.assertIn("维基攻略", cleaned)

    def test_voice_speaker_edge_order_and_sapi_mode(self) -> None:
        self.assertIs(LocalTTS, VoiceSpeaker)

        # 1. Edge mode: on_speaking_changed(True) must fire ONLY after synthesis, right before playback
        timeline: list[str] = []
        speaker = VoiceSpeaker(
            enabled=True,
            engine="edge",
            voice="zh-CN-YunxiNeural",
            on_speaking_changed=lambda s: timeline.append(f"speaking:{s}"),
        )
        self.addCleanup(speaker.stop)

        def fake_synth(text: str, _cancel: threading.Event) -> bytes:
            timeline.append(f"synth:{text}")
            return b"FAKE_MP3"

        def fake_play(_mp3: bytes, _cancel: threading.Event) -> None:
            timeline.append("play")

        with patch.object(speaker, "_synthesize_edge_audio", side_effect=fake_synth), patch.object(
            speaker, "_play_mp3_bytes", side_effect=fake_play
        ):
            speaker.speak("**先建铁矿**（Iron Mine）")
            self.assertTrue(speaker.wait_until_idle(timeout=3.0))

        self.assertEqual(timeline, ["synth:先建铁矿", "speaking:True", "play", "speaking:False"])
        self.assertEqual(speaker.active_engine, "edge")
        self.assertFalse(speaker.is_speaking)

        # 2. Pure SAPI mode
        sapi_events: list[bool] = []
        fake_engine = MagicMock()
        sapi_speaker = VoiceSpeaker(
            enabled=True,
            engine="sapi",
            on_speaking_changed=sapi_events.append,
        )
        self.addCleanup(sapi_speaker.stop)

        with patch.object(sapi_speaker, "_init_sapi_engine", return_value=fake_engine):
            sapi_speaker.speak("按 `F2` 调税率")
            self.assertTrue(sapi_speaker.wait_until_idle(timeout=3.0))

        fake_engine.say.assert_called_once_with("按 F2 调税率")
        fake_engine.runAndWait.assert_called_once()
        self.assertEqual(sapi_events, [True, False])
        self.assertEqual(sapi_speaker.active_engine, "sapi")

    def test_voice_speaker_auto_fallback_from_edge_to_sapi(self) -> None:
        # Case A: edge-tts ImportError -> fallback to SAPI
        events_a: list[bool] = []
        statuses_a: list[str] = []
        fake_engine_a = MagicMock()
        sp_a = VoiceSpeaker(
            enabled=True,
            engine="auto",
            on_speaking_changed=events_a.append,
            on_status=statuses_a.append,
        )
        self.addCleanup(sp_a.stop)

        with patch.object(sp_a, "_synthesize_edge_audio", side_effect=ImportError("no edge_tts")), patch.object(
            sp_a, "_init_sapi_engine", return_value=fake_engine_a
        ):
            sp_a.speak("测试缺包降级")
            self.assertTrue(sp_a.wait_until_idle(timeout=3.0))

        fake_engine_a.say.assert_called_once_with("测试缺包降级")
        self.assertEqual(events_a, [True, False])
        self.assertEqual(sp_a.active_engine, "sapi")
        self.assertTrue(any("SAPI" in s for s in statuses_a))

        # Case B: edge-tts network timeout -> fallback to SAPI
        events_b: list[bool] = []
        fake_engine_b = MagicMock()
        sp_b = VoiceSpeaker(
            enabled=True,
            engine="auto",
            on_speaking_changed=events_b.append,
        )
        self.addCleanup(sp_b.stop)

        with patch.object(sp_b, "_synthesize_edge_audio", side_effect=TimeoutError("network down")), patch.object(
            sp_b, "_init_sapi_engine", return_value=fake_engine_b
        ):
            sp_b.speak("测试断网降级")
            self.assertTrue(sp_b.wait_until_idle(timeout=3.0))

        fake_engine_b.say.assert_called_once_with("测试断网降级")
        self.assertEqual(events_b, [True, False])
        self.assertEqual(sp_b.active_engine, "sapi")

    def test_voice_speaker_interrupt_during_playback_and_during_synthesis(self) -> None:
        # 1. Interrupt during active playback cuts playback immediately & guarantees False callback
        events: list[bool] = []
        playback_started = threading.Event()
        playback_cancelled = threading.Event()

        sp = VoiceSpeaker(
            enabled=True,
            engine="edge",
            on_speaking_changed=events.append,
        )
        self.addCleanup(sp.stop)

        def slow_play(_mp3: bytes, cancel_event: threading.Event) -> None:
            playback_started.set()
            if cancel_event.wait(timeout=3.0):
                playback_cancelled.set()

        with patch.object(sp, "_synthesize_edge_audio", return_value=b"MP3"), patch.object(
            sp, "_play_mp3_bytes", side_effect=slow_play
        ):
            sp.speak("一段很长的策略说明")
            self.assertTrue(playback_started.wait(timeout=2.0))
            self.assertTrue(sp.is_speaking)

            t0 = time.monotonic()
            sp.interrupt()
            self.assertTrue(sp.wait_until_idle(timeout=2.0))
            elapsed = time.monotonic() - t0

        self.assertTrue(playback_cancelled.is_set())
        self.assertLess(elapsed, 1.0)
        self.assertEqual(events, [True, False])
        self.assertFalse(sp.is_speaking)

        # 2. Interrupt during Edge synthesis under auto mode MUST NOT trigger SAPI fallback or speaking=True
        events2: list[bool] = []
        synth_entered = threading.Event()
        sapi_mock = MagicMock()
        sp2 = VoiceSpeaker(
            enabled=True,
            engine="auto",
            on_speaking_changed=events2.append,
        )
        self.addCleanup(sp2.stop)

        def slow_synth(_text: str, cancel_event: threading.Event) -> bytes:
            synth_entered.set()
            cancel_event.wait(timeout=3.0)
            return b""

        with patch.object(sp2, "_synthesize_edge_audio", side_effect=slow_synth), patch.object(
            sp2, "_init_sapi_engine", return_value=sapi_mock
        ):
            sp2.speak("网络合成中被打断")
            self.assertTrue(synth_entered.wait(timeout=2.0))
            sp2.interrupt()
            self.assertTrue(sp2.wait_until_idle(timeout=2.0))

        self.assertEqual(events2, [])
        sapi_mock.assert_not_called()

        # 3. Playback exception still guarantees on_speaking_changed(False)
        events3: list[bool] = []
        sp3 = VoiceSpeaker(enabled=True, engine="edge", on_speaking_changed=events3.append)
        self.addCleanup(sp3.stop)
        with patch.object(sp3, "_synthesize_edge_audio", return_value=b"MP3"), patch.object(
            sp3, "_play_mp3_bytes", side_effect=RuntimeError("audio device lost")
        ):
            sp3.speak("异常恢复测试")
            self.assertTrue(sp3.wait_until_idle(timeout=2.0))
        self.assertEqual(events3, [True, False])
        self.assertFalse(sp3.is_speaking)


# =============================================================================
# 3. Local `knowledge/` Folder & `KnowledgeRouter` Tests
# =============================================================================


class TestKnowledgeFolderAndRouter(unittest.TestCase):
    """Tests for all 3 game Markdown packs (Vic3/Stellaris/Civ6), user notes, save_note(), and dedup."""

    def setUp(self) -> None:
        self.router = KnowledgeRouter(resolve_path("knowledge/vic3"))

    def test_builtin_three_game_packs_length_and_readme_ignored(self) -> None:
        expected_packs = {
            "vic3": (12, {"country_sweden", "country_popular_starts", "classic_playstyles_vic3"}),
            "stellaris": (11, {"ui_basics", "classic_builds_tall_tech", "classic_builds_wide_war"}),
            "civ6": (11, {"civ6_ui_basics", "civ6_playstyles_sim", "civ6_playstyles_war"}),
        }
        for game_id, (expected_count, required_ids) in expected_packs.items():
            router = KnowledgeRouter(resolve_path(f"knowledge/{game_id}"))
            self.assertEqual(len(router.cards), expected_count, f"Unexpected card count for {game_id}")
            ids = {c["id"] for c in router.cards}
            for req in required_ids:
                self.assertIn(req, ids, f"Missing required card {req} in {game_id}")

            for card in router.cards:
                self.assertNotIn("readme", str(card.get("source_path", "")).lower())
                self.assertLessEqual(
                    len(card["content"]),
                    310,
                    f"Card {game_id}/{card['id']} exceeds 310 chars ({len(card['content'])})",
                )
            sorted_lens = sorted((len(c["content"]) for c in router.cards), reverse=True)
            self.assertLessEqual(
                sorted_lens[0] + sorted_lens[1],
                router.max_total_chars,
                f"Top-2 cards exceed budget in {game_id}",
            )
            # Generic filler questions MUST return empty list in all 3 games
            for generic_q in ("为什么会这样怎么办啊", "你好呀", "请问一下可以吗", "谢谢帮我看看"):
                self.assertEqual(router.select(generic_q), [], f"False trigger on {generic_q!r} in {game_id}")

    def test_three_games_precision_hits_and_classic_builds(self) -> None:
        # Victoria 3
        sweden_hits = self.router.select("一开始选瑞典有哪些好的套路")
        self.assertGreaterEqual(len(sweden_hits), 1)
        self.assertEqual(sweden_hits[0]["id"], "country_sweden")
        self.assertIn("斯韦阿兰", sweden_hits[0]["content"])

        popular_hits = self.router.select("普鲁士和大清开局怎么玩")
        self.assertTrue(any(c["id"] == "country_popular_starts" for c in popular_hits))

        # Stellaris
        st_router = KnowledgeRouter(resolve_path("knowledge/stellaris"))
        st_virt = st_router.select("虚拟飞升精铺种田科研流开局怎么打")
        self.assertTrue(any("tall" in c["id"] or "ascension" in c["id"] for c in st_virt))
        st_crisis = st_router.select("终末天灾肃正协议和索林原虫怎么配船")
        self.assertTrue(any("crisis" in c["id"] or "fleet" in c["id"] for c in st_crisis))
        st_war = st_router.select("铁心灭绝者战狂流怎么开局")
        self.assertTrue(any("wide_war" in c["id"] for c in st_war))

        # Civilization VI
        c6_router = KnowledgeRouter(resolve_path("knowledge/civ6"))
        c6_sim = c6_router.select("德国汉萨工业区水渠水坝三角怎么摆")
        self.assertTrue(any("districts" in c["id"] or "playstyles_sim" in c["id"] for c in c6_sim))
        c6_gov = c6_router.select("老马马格努斯砍树和平伽拉先点哪个")
        self.assertTrue(any("governors" in c["id"] for c in c6_gov))
        c6_war = c6_router.select("匈牙利征兵一波流和雄伟壮丽爆铺怎么玩")
        self.assertTrue(any("playstyles_war" in c["id"] for c in c6_war))

    def test_top2_scoring_and_session_dedup(self) -> None:
        cards = self.router.select("建筑部门一直亏钱，税收浪费怎么办")
        ids = [c["id"] for c in cards]
        self.assertEqual(len(ids), 2)
        self.assertTrue(set(ids).issubset({"economy_construction", "tax_budget", "troubleshooting"}))

        remaining = self.router.select("建筑部门一直亏钱，税收浪费怎么办", exclude_ids=set(ids))
        for card in remaining:
            self.assertNotIn(card["id"], ids)

    def test_plain_user_markdown_bom_crlf_and_save_note_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "knowledge_vic3"
            shutil.copytree(resolve_path("knowledge/vic3"), kb_dir)

            # Drop a frontmatter-less user .md note with Windows UTF-8 BOM + CRLF
            plain_note = kb_dir / "saved" / "奥地利双元帝国.md"
            plain_note.write_bytes(
                "\ufeff# 奥地利双元帝国心得\r\n开局优先压制普鲁士，拉拢俄国，解决匈牙利民族矛盾。\r\n".encode(
                    "utf-8"
                )
            )
            # Case-insensitive README.MD must be ignored
            (kb_dir / "saved" / "README.MD").write_text("should be ignored", encoding="utf-8")

            router = KnowledgeRouter(kb_dir)
            self.assertEqual(len(router.cards), 13)

            hits = router.select("奥地利怎么处理匈牙利")
            self.assertTrue(any("奥地利" in c["title"] for c in hits))
            self.assertEqual(router.select("为什么会这样怎么办啊"), [])

            # save_note() writes under saved/ and immediately hot-reloads for instant hit
            saved_path = router.save_note(
                title="巴西咖啡出口路线",
                keywords=["巴西咖啡", "巴西开局"],
                content="前期扩咖啡种植园并靠贸易中心出口世界市场，同时尽快废除奴隶制。",
            )
            self.assertTrue(saved_path.exists())
            self.assertEqual(saved_path.parent.resolve(), (kb_dir / "saved").resolve())
            self.assertEqual(len(router.cards), 14)

            hot_hits = router.select("巴西咖啡怎么玩")
            self.assertGreaterEqual(len(hot_hits), 1)
            self.assertEqual(hot_hits[0]["title"], "巴西咖啡出口路线")

            # Windows illegal filename chars, path traversal, and reserved device names
            for dangerous in ("../evil:path*?", "CON", "NUL.txt", "COM1"):
                stem = sanitize_filename(dangerous)
                self.assertNotIn("..", stem)
                self.assertNotIn("/", stem)
                self.assertNotIn("\\", stem)
                self.assertNotIn(":", stem)
                p = router.save_note(title=dangerous, keywords=["测试"], content="安全路径测试内容")
                self.assertEqual(p.parent.resolve(), (kb_dir / "saved").resolve())

    def test_legacy_json_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            json_file = Path(tmp) / "legacy.json"
            json_file.write_text(
                json.dumps(
                    {
                        "max_cards_per_turn": 2,
                        "max_total_chars": 600,
                        "cards": [
                            {
                                "id": "legacy_card",
                                "title": "旧版JSON卡",
                                "phrases_2pt": ["旧版测试"],
                                "keywords_1pt": ["legacy"],
                                "content": "兼容旧版 JSON 格式。",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            router = KnowledgeRouter(json_file)
            hits = router.select("旧版测试怎么用")
            self.assertEqual([c["id"] for c in hits], ["legacy_card"])


# =============================================================================
# 4. `HistoryStore` Multi-Campaign Persistence & Restart Restore Tests
# =============================================================================


class TestHistoryStore(unittest.TestCase):
    """Tests for disk persistence, restart recovery, restore summary budgeting, and corruption."""

    def test_full_restart_restore_and_multi_campaign_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_dir = Path(tmp) / "history"
            store1 = HistoryStore(hist_dir)
            self.assertEqual(store1.get_active_session(), "default")
            self.assertEqual(store1.list_sessions(), ["default"])

            # Create a Chinese-named campaign session and record multiple turns (with screenshot & emoji)
            created = store1.create_session("瑞典1836", switch=True)
            self.assertEqual(created, "瑞典1836")
            store1.append_turn(
                "一开始选瑞典有哪些好的套路",
                "先在斯韦阿兰建铁矿和工具厂，斯科讷挂道路维护法令。",
                screenshot_path=str(Path(tmp) / "vic3_001.jpg"),
            )
            store1.append_turn(
                "煤不够怎么办",
                "建贸易中心从世界市场买煤，等铁路后再扩斯科讷煤矿。",
            )
            store1.append_message("system", "🎮 已保存局势")

            # Also create a second campaign and switch back to 瑞典1836
            store1.create_session("普鲁士统一", switch=True)
            store1.append_turn("普鲁士先打谁", "先抢石荷并组建关税同盟。")
            store1.switch_session("瑞典1836")

            # Simulate complete app restart with a fresh HistoryStore instance
            store2 = HistoryStore(hist_dir)
            self.assertEqual(store2.get_active_session(), "瑞典1836")
            self.assertEqual(set(store2.list_sessions()), {"default", "瑞典1836", "普鲁士统一"})

            msgs = store2.load_messages(limit=50)
            self.assertEqual(len(msgs), 5)
            self.assertEqual(msgs[0]["role"], "user")
            self.assertEqual(msgs[0]["text"], "一开始选瑞典有哪些好的套路")
            self.assertTrue((msgs[0]["screenshot"] or "").endswith("vic3_001.jpg"))
            self.assertEqual(msgs[1]["role"], "assistant")
            self.assertEqual(msgs[4]["role"], "system")
            self.assertIn("🎮", msgs[4]["text"])

            self.assertEqual(
                store2.get_last_turn(),
                ("煤不够怎么办", "建贸易中心从世界市场买煤，等铁路后再扩斯科讷煤矿。"),
            )

            ctx = store2.build_restore_context(max_turns=3, max_chars=240)
            self.assertIsNotNone(ctx)
            assert ctx is not None
            self.assertLessEqual(len(ctx), 240)
            self.assertTrue(ctx.startswith("存档[瑞典1836]｜"))
            self.assertIn("瑞典", ctx)
            self.assertIn("煤不够怎么办", ctx)

            # Switch to 普鲁士统一 after restart and verify isolation
            store2.switch_session("普鲁士统一")
            prussia_msgs = store2.load_messages()
            self.assertEqual(len(prussia_msgs), 2)
            self.assertIn("普鲁士", prussia_msgs[0]["text"])

            # Clear and delete session
            store2.clear_session("普鲁士统一")
            self.assertEqual(store2.load_messages(session="普鲁士统一"), [])
            new_active = store2.delete_session("普鲁士统一")
            self.assertNotEqual(new_active, "普鲁士统一")

    def test_restore_context_budget_and_corruption_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_dir = Path(tmp) / "history"
            store = HistoryStore(hist_dir)
            store.create_session("大清近代化", switch=True)
            for i in range(5):
                store.append_turn(f"第{i}轮超长提问" + "甲" * 120, f"第{i}轮超长回答" + "乙" * 180)

            for max_chars in (240, 120, 60):
                ctx = store.build_restore_context(max_turns=3, max_chars=max_chars)
                self.assertIsNotNone(ctx)
                assert ctx is not None
                self.assertLessEqual(len(ctx), max_chars)

            # Unsafe Windows session names stay confined inside history_dir
            for bad_name in ("../escape:test*", "CON", "NUL"):
                store.create_session(bad_name, switch=True)
                store.append_turn("问", "答")
            for p in hist_dir.iterdir():
                self.assertEqual(p.parent.resolve(), hist_dir.resolve())

            # Corrupt index.json AND inject broken JSONL line -> restart recovers gracefully
            (hist_dir / "index.json").write_text("{corrupted json", encoding="utf-8")
            qing_file = hist_dir / "大清近代化.jsonl"
            with qing_file.open("a", encoding="utf-8") as f:
                f.write("{broken json line\n")

            recovered = HistoryStore(hist_dir)
            self.assertIn("大清近代化", recovered.list_sessions())
            recovered_msgs = recovered.load_messages(session="大清近代化")
            self.assertEqual(len(recovered_msgs), 10)  # 5 valid turns survived, broken line skipped


# =============================================================================
# 5. Voice State Machine, Echo Guard, Hotkeys, Screenshots & Module Integrity
# =============================================================================


class TestVoiceEngineAndHotkeys(unittest.TestCase):
    """Tests for hotkey-default (wake_by_voice=False) & voice-wake modes, echo guard, and `/· hotkey."""

    def _make_sm(self, *, wake_by_voice: bool = False) -> VoiceCommandStateMachine:
        return VoiceCommandStateMachine(
            start_keywords=["开始", "开始提问"],
            stop_keywords=["结束", "发送"],
            screenshot_keywords=["截图", "截屏"],
            wake_by_voice=wake_by_voice,
        )

    def test_default_hotkey_mode_ignores_idle_speech_and_allows_in_recording_commands(self) -> None:
        sm = self._make_sm()  # default wake_by_voice=False
        self.assertFalse(sm.wake_by_voice)

        # Idle speech must NEVER trigger start_record or screenshot (zero false wakes)
        self.assertEqual(sm.process_partial("开始"), [])
        self.assertEqual(sm.process_final("开始 帮我看看 瑞典 怎么 玩 结束"), [])
        self.assertEqual(sm.process_partial("截图"), [])
        self.assertEqual(sm.process_final("截图"), [])
        self.assertFalse(sm.recording)

        # Hotkey starts recording -> in-recording screenshot & stop keywords work cleanly
        self.assertTrue(sm.start_manual_recording())
        self.assertTrue(sm.recording)
        self.assertEqual(sm.process_partial("帮我 截图 看看"), [("screenshot", "截图")])
        # Manual recording MUST NOT strip "一开始" containing "开始"
        actions = sm.process_final("一 开始 选 瑞典 有 哪些 好的 套路 结束")
        self.assertEqual(actions, [("stop_record", "一开始选瑞典有哪些好的套路")])
        self.assertFalse(sm.recording)

        # After stopping, idle speech is ignored again
        self.assertEqual(sm.process_partial("开始"), [])
        self.assertEqual(sm.process_final("开始 测试"), [])
        self.assertFalse(sm.recording)

        # Hotkey start + hotkey stop returns full transcript with trailing partial
        self.assertTrue(sm.start_manual_recording())
        sm.process_final("瑞典 怎么")
        self.assertEqual(sm.stop_manual_recording("解决 缺 煤"), "瑞典怎么解决缺煤")
        self.assertFalse(sm.recording)

    def test_opt_in_voice_wake_mode_and_manual_kaishi_regression(self) -> None:
        sm = self._make_sm(wake_by_voice=True)
        # Separate utterances
        self.assertEqual(sm.process_partial("开始"), [("start_record", "开始")])
        self.assertTrue(sm.recording)
        self.assertEqual(sm.process_final("开始"), [])
        self.assertEqual(sm.process_final("我 现在 财政 赤字 怎么 办"), [])
        self.assertEqual(sm.process_final("结束"), [("stop_record", "我现在财政赤字怎么办")])
        self.assertFalse(sm.recording)

        # Single breath
        self.assertEqual(sm.process_partial("开始 帮我看看"), [("start_record", "开始")])
        self.assertEqual(
            sm.process_final("开始 帮 我 看看 建筑 部门 怎么 建 结束"),
            [("stop_record", "帮我看看建筑部门怎么建")],
        )

        # Screenshot while idle in voice-wake mode
        self.assertEqual(sm.process_partial("截图"), [("screenshot", "截图")])
        self.assertEqual(sm.process_final("截图"), [])
        self.assertFalse(sm.recording)

        # Regression: manual recording even with wake_by_voice=True MUST NOT strip "一开始"
        self.assertTrue(sm.start_manual_recording())
        actions = sm.process_final("一 开始 选 瑞典 有 哪些 好的 套路 结束")
        self.assertEqual(actions, [("stop_record", "一开始选瑞典有哪些好的套路")])
        self.assertFalse(sm.recording)

        # Manual cancel aborts without emitting a question
        self.assertTrue(sm.start_manual_recording())
        sm.process_final("说到一半")
        self.assertTrue(sm.cancel_recording())
        self.assertFalse(sm.recording)
        self.assertEqual(sm.stop_manual_recording("尾巴"), "")

    def test_voice_listener_tts_mute_user_pause_and_manual_override(self) -> None:
        cancelled: list[bool] = []
        stopped: list[str] = []

        listener = VoiceListener(
            voice_cfg={"enabled": True, "tts_cooldown_seconds": 0.08},
            model_dir=Path("/tmp/unused_vosk"),
            on_start_record=lambda: None,
            on_stop_record=stopped.append,
            on_screenshot=lambda: None,
            on_partial_text=lambda _t: None,
            on_level=lambda _v: None,
            on_status=lambda _s: None,
            on_cancel_record=lambda: cancelled.append(True),
        )
        # Default voice mode is hotkey-triggered (wake_by_voice=False)
        self.assertFalse(listener.wake_by_voice)
        self.assertFalse(listener.sm.wake_by_voice)

        wake_listener = VoiceListener(
            voice_cfg={"enabled": True, "wake_by_voice": True},
            model_dir=Path("/tmp/unused_vosk"),
            on_start_record=lambda: None,
            on_stop_record=lambda _t: None,
            on_screenshot=lambda: None,
            on_partial_text=lambda _t: None,
            on_level=lambda _v: None,
            on_status=lambda _s: None,
        )
        self.assertTrue(wake_listener.wake_by_voice)
        self.assertTrue(wake_listener.sm.wake_by_voice)

        # Pausing while recording cancels cleanly and does NOT emit a half-spoken question
        listener.toggle_manual_recording()
        self.assertTrue(listener.is_recording)
        listener.set_paused(True)
        self.assertFalse(listener.is_recording)
        self.assertTrue(listener.paused)
        self.assertEqual(cancelled, [True])
        self.assertEqual(stopped, [])

        # TTS muting/unmuting MUST NOT unpause a user-paused microphone
        listener.set_tts_muted(True)
        self.assertTrue(listener.tts_muted)
        self.assertTrue(listener.paused)
        listener.set_tts_muted(False)
        self.assertFalse(listener.tts_muted)
        self.assertTrue(listener.paused)
        self.assertTrue(listener._is_effectively_muted())

        # When user resumes, TTS mute drains queue, flags recognizer reset, and enforces tail cooldown
        listener.set_paused(False)
        time.sleep(0.10)
        self.assertFalse(listener._is_effectively_muted())

        listener._audio_q.put(b"\x00\x01" * 100)
        listener.set_tts_muted(True)
        self.assertTrue(listener._audio_q.empty())
        self.assertTrue(listener._need_recognizer_reset)
        self.assertTrue(listener._is_effectively_muted())

        listener.set_tts_muted(False)
        self.assertTrue(listener._is_effectively_muted())
        time.sleep(0.11)
        self.assertFalse(listener._is_effectively_muted())

        # Pressing manual hotkey while TTS is muted immediately clears TTS mute/cooldown to start recording
        listener.set_tts_muted(True)
        listener.toggle_manual_recording()
        self.assertTrue(listener.is_recording)
        self.assertFalse(listener.tts_muted)
        self.assertFalse(listener._is_effectively_muted())
        listener.set_paused(True)

    def test_whisper_async_transcription_tail_flush_and_vosk_fallback(self) -> None:
        # 1. Punctuated stop-keyword stripping
        self.assertEqual(
            clean_whisper_transcript("那我现在在打神级，我能否抢得到宗教，结束。", ["结束", "发送"]),
            "那我现在在打神级，我能否抢得到宗教",
        )
        self.assertEqual(
            clean_whisper_transcript("  请问垄断与公司模式是干嘛的？ ", ["结束"]),
            "请问垄断与公司模式是干嘛的？",
        )
        self.assertEqual(clean_whisper_transcript("   ", ["结束"]), "")

        # 2. Async faster-whisper transcription flushes tail _audio_q chunks into PCM and invokes on_transcribing
        done_event = threading.Event()
        transcribing_hits: list[bool] = []
        stopped: list[str] = []
        statuses: list[str] = []
        seen_pcm_lengths: list[int] = []

        listener = VoiceListener(
            voice_cfg={
                "enabled": True,
                "engine": "faster-whisper",
                "sample_rate": 16000,
                "whisper_device": "cpu",
                "whisper_compute_type": "int8",
                "stop_keywords": ["结束"],
            },
            model_dir=Path("/tmp/unused_vosk"),
            on_start_record=lambda: None,
            on_stop_record=lambda t: (stopped.append(t), done_event.set()),
            on_screenshot=lambda: None,
            on_partial_text=lambda _t: None,
            on_level=lambda _v: None,
            on_status=lambda s: statuses.append(s),
            on_transcribing=lambda: transcribing_hits.append(True),
        )

        def _fake_whisper(pcm_bytes: bytes) -> str:
            seen_pcm_lengths.append(len(pcm_bytes))
            return "那我现在在打神级，能否抢得到宗教？"

        with patch.object(listener, "_transcribe_whisper", side_effect=_fake_whisper):
            listener.toggle_manual_recording()
            self.assertTrue(listener.is_recording)
            # 0.25s already buffered + 0.15s still sitting in _audio_q when stop key is pressed
            listener._pcm_buffer.extend(b"\x01\x00" * 4000)
            listener._audio_q.put(b"\x02\x00" * 2400)
            listener._last_partial = "大这个神级厂的到宗教"
            listener.toggle_manual_recording()
            self.assertTrue(done_event.wait(timeout=3.0))

        self.assertEqual(transcribing_hits, [True])
        self.assertEqual(seen_pcm_lengths, [(4000 + 2400) * 2])
        self.assertEqual(stopped, ["那我现在在打神级，能否抢得到宗教？"])

        # 3. Missing faster-whisper gracefully marks unavailable and falls back to Vosk text
        done_event.clear()
        stopped.clear()
        with patch.object(listener, "_transcribe_whisper", side_effect=ImportError("no module faster_whisper")):
            listener.toggle_manual_recording()
            listener._pcm_buffer.extend(b"\x01\x00" * 4000)
            listener._last_partial = "如何解决亏钱"
            listener.toggle_manual_recording()
            self.assertTrue(done_event.wait(timeout=3.0))

        self.assertTrue(listener._whisper_unavailable)
        self.assertEqual(stopped, ["如何解决亏钱"])
        self.assertTrue(any("回退" in s for s in statuses))

    def test_grave_hotkey_helpers_normalization_and_labels(self) -> None:
        for alias in ("`", "~", "·", "grave", "backtick", "tilde", "oem_3", "vk_oem_3", "<grave>"):
            self.assertTrue(is_grave_binding(alias), f"Expected grave binding: {alias!r}")
            self.assertEqual(format_hotkey_label(alias), "`/·键")
            self.assertEqual(normalize_hotkey(alias), "`")

        for non_grave in ("f9", "ctrl+f10", "ctrl+`", "f", "alt+s"):
            self.assertFalse(is_grave_binding(non_grave), f"Should not be bare grave: {non_grave!r}")

        # Windows VK_OEM_3 (192), English IME (` / ~), Chinese IME (· / ～), and X11 keysyms
        self.assertTrue(is_grave_key(vk=192, char=None))
        self.assertTrue(is_grave_key(vk=192, char="`"))
        self.assertTrue(is_grave_key(vk=192, char="~"))
        self.assertTrue(is_grave_key(vk=229, char="·"))  # Windows Chinese IME VK_PROCESSKEY
        self.assertTrue(is_grave_key(vk=None, char="·"))
        self.assertTrue(is_grave_key(vk=None, char="～"))
        self.assertTrue(is_grave_key(vk=0x60, char=None))
        self.assertTrue(is_grave_key(vk=0x7E, char=None))
        self.assertFalse(is_grave_key(vk=65, char="a"))
        self.assertFalse(is_grave_key(vk=None, char=None))

        self.assertEqual(format_hotkey_label("ctrl+f10"), "CTRL+F10")
        self.assertEqual(normalize_hotkey("ctrl+f9"), "<ctrl>+<f9>")
        self.assertEqual(normalize_hotkey("CTRL + Shift + S"), "<ctrl>+<shift>+s")
        self.assertEqual(normalize_hotkey("f10"), "<f10>")
        self.assertEqual(normalize_hotkey("f"), "f")
        self.assertEqual(normalize_hotkey("<alt>+<f8>"), "<alt>+<f8>")

    def test_global_hotkey_manager_grave_vk192_debounce_and_modifier_filter(self) -> None:
        captured_hotkeys: dict[str, object] = {}
        captured_callbacks: dict[str, object] = {}
        started_listeners: list[MagicMock] = []

        class _FakeGlobalHotKeys:
            def __init__(self, mapping: dict[str, object]) -> None:
                captured_hotkeys.update(mapping)
                self.mock = MagicMock()
                started_listeners.append(self.mock)

            def start(self) -> None:
                self.mock.start()

            def stop(self) -> None:
                self.mock.stop()

        class _FakeListener:
            def __init__(self, on_press: object = None, on_release: object = None) -> None:
                captured_callbacks["on_press"] = on_press
                captured_callbacks["on_release"] = on_release
                self.mock = MagicMock()
                started_listeners.append(self.mock)

            def start(self) -> None:
                self.mock.start()

            def stop(self) -> None:
                self.mock.stop()

        fake_keyboard = types.ModuleType("pynput.keyboard")
        fake_keyboard.GlobalHotKeys = _FakeGlobalHotKeys  # type: ignore[attr-defined]
        fake_keyboard.Listener = _FakeListener  # type: ignore[attr-defined]
        fake_pynput = types.ModuleType("pynput")
        fake_pynput.keyboard = fake_keyboard  # type: ignore[attr-defined]

        rec_hits: list[int] = []
        shot_cb = MagicMock()
        listen_cb = MagicMock()
        mgr = GlobalHotkeyManager(
            hotkeys_cfg={
                "toggle_record": "`",
                "take_screenshot": "ctrl+f10",
                "toggle_listen": "ctrl+f8",
            },
            on_toggle_record=lambda: rec_hits.append(1),
            on_screenshot=shot_cb,
            on_toggle_listen=listen_cb,
        )

        with patch.dict(sys.modules, {"pynput": fake_pynput, "pynput.keyboard": fake_keyboard}):
            mgr.start()

        # Non-grave shortcuts registered via GlobalHotKeys; grave routed to VK-aware Listener
        self.assertIn("<ctrl>+<f10>", captured_hotkeys)
        self.assertIn("<ctrl>+<f8>", captured_hotkeys)
        self.assertNotIn("`", captured_hotkeys)
        on_press = captured_callbacks["on_press"]
        on_release = captured_callbacks["on_release"]
        assert callable(on_press) and callable(on_release)

        key_vk192 = types.SimpleNamespace(vk=192, char=None)
        key_cn_dot = types.SimpleNamespace(vk=229, char="·")
        key_ctrl_l = types.SimpleNamespace(name="ctrl_l")
        key_alt_l = types.SimpleNamespace(name="alt_l")
        key_other = types.SimpleNamespace(vk=65, char="a")

        clock = [10.0]
        with patch("src.hotkeys.time.monotonic", side_effect=lambda: clock[0]):
            # 1. Normal Windows VK_OEM_3 press triggers once
            on_press(key_vk192)
            self.assertEqual(len(rec_hits), 1)

            # 2. Release + rapid re-press within 180ms debounce window must NOT fire
            on_release(key_vk192)
            clock[0] += 0.08
            on_press(key_cn_dot)
            self.assertEqual(len(rec_hits), 1)
            on_release(key_cn_dot)

            # 3. Press after >= 180ms under Chinese IME (·) fires
            clock[0] += 0.15  # 10.23 -> 0.23s since last trigger
            on_press(key_cn_dot)
            self.assertEqual(len(rec_hits), 2)

            # 4. Key-hold OS auto-repeat before release (even after >180ms) must NOT double-fire
            clock[0] += 0.50
            on_press(key_cn_dot)
            self.assertEqual(len(rec_hits), 2)
            on_release(key_cn_dot)

            # 5. Held modifier (Ctrl / Alt) suppresses `/· trigger
            clock[0] += 0.50
            on_press(key_ctrl_l)
            on_press(key_vk192)
            on_release(key_vk192)
            on_release(key_ctrl_l)
            self.assertEqual(len(rec_hits), 2)

            on_press(key_alt_l)
            on_press(key_vk192)
            on_release(key_vk192)
            on_release(key_alt_l)
            self.assertEqual(len(rec_hits), 2)

            # 6. Unrelated key ignored; clean press after modifiers released fires again
            on_press(key_other)
            on_release(key_other)
            self.assertEqual(len(rec_hits), 2)

            clock[0] += 0.30
            on_press(key_vk192)
            self.assertEqual(len(rec_hits), 3)

        mgr.stop()
        for m in started_listeners:
            m.stop.assert_called_once()


class TestScreenCapturer(unittest.TestCase):
    """Tests for JPEG 1440px Q80 resize, RGBA handling, Unicode paths, and mixed pruning."""

    def test_jpeg_1440_q80_resize_unicode_dir_and_mixed_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp) / "截图目录_中文"
            tmp_dir.mkdir()
            old_png = tmp_dir / "vic3_20200101_000000_000.png"
            Image.new("RGB", (100, 100), color="red").save(old_png, format="PNG")

            cap = ScreenCapturer(
                {"monitor_index": 1, "max_width": 1440, "format": "jpeg", "quality": 80, "max_history": 2},
                save_dir=tmp_dir,
            )
            p1 = cap.save_image(Image.new("RGBA", (2560, 1440), color=(0, 128, 255, 255)))
            time.sleep(0.02)
            p2 = cap.save_image(Image.new("RGB", (2560, 1440), color="green"))

            self.assertEqual(p1.suffix, ".jpg")
            self.assertEqual(p2.suffix, ".jpg")
            with Image.open(p2) as saved:
                self.assertEqual(saved.size, (1440, 810))
                self.assertEqual(saved.format, "JPEG")

            self.assertFalse(old_png.exists())
            self.assertTrue(p1.exists())
            self.assertTrue(p2.exists())

    def test_smart_monitor_selection_persistence_and_clipboard_image_paste(self) -> None:
        # 1. Monitor choice normalization
        self.assertEqual(normalize_monitor_choice(None), "auto")
        self.assertEqual(normalize_monitor_choice(0), "auto")
        self.assertEqual(normalize_monitor_choice("auto"), "auto")
        self.assertEqual(normalize_monitor_choice(True), "auto")
        self.assertEqual(normalize_monitor_choice("2"), 2)
        self.assertEqual(normalize_monitor_choice(1), 1)
        self.assertEqual(normalize_monitor_choice("invalid"), "auto")

        # 2. Classic Windows dual-monitor trap: monitors[1] is secondary (-1920,0), monitors[2] is primary (0,0)
        dual_flipped = [
            {"left": -1920, "top": 0, "width": 4480, "height": 1440},  # virtual desktop
            {"left": -1920, "top": 0, "width": 1920, "height": 1080},  # secondary screen
            {"left": 0, "top": 0, "width": 2560, "height": 1440},      # Windows primary gaming screen
        ]
        self.assertEqual(select_monitor_index(dual_flipped, "auto", app_window_center=None), 2)
        self.assertEqual(select_monitor_index(dual_flipped, "auto", app_window_center=(-900, 500)), 2)
        self.assertEqual(select_monitor_index(dual_flipped, 1, app_window_center=(-900, 500)), 1)
        self.assertEqual(select_monitor_index(dual_flipped, 2, app_window_center=(1200, 700)), 2)

        # 3. Companion lives on (0,0) laptop screen while game runs on big 4K monitor[2]
        laptop_plus_4k = [
            {"left": 0, "top": 0, "width": 5760, "height": 2160},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},      # laptop screen holding app
            {"left": 1920, "top": 0, "width": 3840, "height": 2160},   # big gaming screen
        ]
        self.assertEqual(select_monitor_index(laptop_plus_4k, "auto", app_window_center=(500, 400)), 2)

        # 4. 3-monitor setup: exclude companion monitor[2], then prefer Windows primary (0,0)
        triple = [
            {"left": -1920, "top": 0, "width": 6400, "height": 1440},
            {"left": -1920, "top": 0, "width": 1920, "height": 1080},
            {"left": 2560, "top": 0, "width": 1920, "height": 1080},   # companion here
            {"left": 0, "top": 0, "width": 2560, "height": 1440},      # Windows primary
        ]
        self.assertEqual(select_monitor_index(triple, "auto", app_window_center=(3200, 500)), 3)

        # 5. Human-readable labels mark Windows primary with "主"
        labels = describe_monitors(dual_flipped)
        self.assertEqual(labels, [(1, "屏1 1920×1080"), (2, "屏2 2560×1440 主")])

        # 6. Monitor persistence merges cleanly with active_game and model in app_state.json
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            save_last_active_game(tmp_dir, "civ6")
            save_model_selection(tmp_dir, "gemini-4-neon", "medium", "high")
            self.assertEqual(load_saved_monitor_index(tmp_dir, "auto"), "auto")

            save_monitor_index(tmp_dir, 2)
            self.assertEqual(load_saved_monitor_index(tmp_dir, "auto"), 2)
            self.assertEqual(load_last_active_game(tmp_dir, ["vic3", "stellaris", "civ6"], "vic3"), "civ6")
            self.assertEqual(
                load_saved_model_selection(tmp_dir, "gemini-helium", "low", "medium"),
                ("gemini-4-neon", "medium", "high"),
            )

            save_monitor_index(tmp_dir, "auto")
            self.assertEqual(load_saved_monitor_index(tmp_dir, 1), "auto")

            # 7. Clipboard image pasting: raw RGBA Image, copied Explorer image path, non-image clipboard, and pruning
            shots_dir = tmp_dir / "shots"
            cap = ScreenCapturer(
                {"monitor_index": "auto", "max_width": 1440, "format": "jpeg", "quality": 80, "max_history": 2},
                save_dir=shots_dir,
            )

            rgba_clip = Image.new("RGBA", (2000, 1000), color=(40, 120, 220, 128))
            res_img = cap.save_clipboard_image(grab_fn=lambda: rgba_clip)
            self.assertIsNotNone(res_img)
            assert res_img is not None
            paste_path1, orig_size1 = res_img
            self.assertEqual(orig_size1, (2000, 1000))
            self.assertTrue(paste_path1.name.startswith("paste_"))
            self.assertEqual(paste_path1.suffix, ".jpg")
            with Image.open(paste_path1) as saved1:
                self.assertEqual(saved1.size, (1440, 720))
                self.assertEqual(saved1.mode, "RGB")

            # Explorer copied file list (skips non-image file, loads valid PNG)
            copied_png = tmp_dir / "copied_from_explorer.png"
            Image.new("RGB", (800, 600), color=(20, 200, 90)).save(copied_png, format="PNG")
            time.sleep(0.02)
            res_file = cap.save_clipboard_image(grab_fn=lambda: [str(tmp_dir / "notes.txt"), str(copied_png)])
            self.assertIsNotNone(res_file)
            assert res_file is not None
            paste_path2, orig_size2 = res_file
            self.assertEqual(orig_size2, (800, 600))
            self.assertTrue(paste_path2.exists())

            # Third paste prunes oldest paste_ file (max_history=2)
            time.sleep(0.02)
            res_img3 = cap.save_clipboard_image(grab_fn=lambda: Image.new("RGB", (640, 480), color="orange"))
            self.assertIsNotNone(res_img3)
            self.assertFalse(paste_path1.exists())
            self.assertTrue(paste_path2.exists())

            # Empty / text-only / error clipboard returns None cleanly
            self.assertIsNone(cap.save_clipboard_image(grab_fn=lambda: None))
            self.assertIsNone(cap.save_clipboard_image(grab_fn=lambda: [str(tmp_dir / "readme.txt")]))
            self.assertIsNone(cap.save_clipboard_image(grab_fn=lambda: (_ for _ in ()).throw(RuntimeError("locked"))))


class TestConfigAndModuleIntegrity(unittest.TestCase):
    """Verifies config parity, 3-game profiles, BOM tolerance, Python 3.9 safety, and UI/main integration."""

    def test_config_json_matches_defaults_and_handles_bom_override(self) -> None:
        cfg = load_config()
        self.assertEqual(cfg, DEFAULT_CONFIG)
        self.assertEqual(cfg["active_game"], "vic3")
        self.assertEqual(set(cfg["games"].keys()), {"vic3", "stellaris", "civ6"})
        self.assertEqual(cfg["agy"]["model"], "gemini-4-neon")
        self.assertEqual(cfg["agy"]["effort"], "medium")
        self.assertEqual(cfg["agy"]["deep_effort"], "high")
        self.assertEqual(cfg["agy"]["turn_timeout_seconds"], 90)
        self.assertEqual(cfg["agy"]["knowledge_path"], "knowledge/vic3")
        self.assertIs(cfg["voice"]["wake_by_voice"], False)
        self.assertEqual(cfg["voice"]["engine"], "faster-whisper")
        self.assertEqual(cfg["voice"]["whisper_model_size"], "small")
        self.assertEqual(cfg["voice"]["whisper_device"], "cpu")
        self.assertEqual(cfg["voice"]["whisper_compute_type"], "int8")
        self.assertEqual(cfg["voice"]["cue_volume"], 0.18)
        self.assertEqual(cfg["hotkeys"]["toggle_record"], "`")
        self.assertEqual(cfg["hotkeys"]["toggle_overlay"], "ctrl+f9")
        self.assertIs(cfg["overlay"]["enabled"], True)
        self.assertIs(cfg["overlay"]["exclude_from_capture"], True)
        self.assertEqual(cfg["overlay"]["width_dp"], 460)
        self.assertEqual(cfg["screenshot"]["monitor_index"], "auto")
        self.assertEqual(cfg["screenshot"]["max_width"], 1440)
        self.assertEqual(cfg["screenshot"]["format"], "jpeg")
        self.assertEqual(cfg["screenshot"]["quality"], 80)
        self.assertIs(cfg["tts"]["enabled"], False)
        self.assertIs(cfg["ui"]["tts_enabled"], False)
        self.assertEqual(cfg["ui"]["font_family"], "auto")
        self.assertEqual(cfg["ui"]["font_size"], 15)
        self.assertEqual(cfg["tts"]["engine"], "auto")

        # Verify CJK-safe sans-serif font auto-selection & custom override
        self.assertEqual(
            resolve_ui_font_family("auto", ["SimSun", "Roboto", "Microsoft YaHei UI", "Segoe UI"]),
            "Microsoft YaHei UI",
        )
        self.assertEqual(
            resolve_ui_font_family("auto", ["Helvetica", "PingFang SC"]),
            "PingFang SC",
        )
        self.assertEqual(
            resolve_ui_font_family("Noto Sans SC", ["SimSun", "Noto Sans SC"]),
            "Noto Sans SC",
        )
        self.assertIsNone(resolve_ui_font_family("auto", []))

        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom.json"
            custom.write_bytes(
                '\ufeff{"tts": {"voice": "zh-CN-YunjianNeural"}, "voice": {"wake_by_voice": true}}'.encode("utf-8")
            )
            merged = load_config(custom)
            self.assertEqual(merged["tts"]["voice"], "zh-CN-YunjianNeural")
            self.assertEqual(merged["tts"]["engine"], "auto")
            self.assertIs(merged["voice"]["wake_by_voice"], True)
            # DEFAULT_CONFIG must never be mutated
            self.assertIs(DEFAULT_CONFIG["voice"]["wake_by_voice"], False)
            self.assertEqual(DEFAULT_CONFIG["tts"]["voice"], "zh-CN-XiaoxiaoNeural")

    def test_model_presets_persistence_and_hot_switch(self) -> None:
        self.assertGreaterEqual(len(MODEL_PRESETS), 4)
        self.assertEqual(MODEL_PRESETS[0][1], "gemini-4-neon")
        self.assertEqual(MODEL_PRESETS[0][2], "medium")
        self.assertEqual(MODEL_PRESETS[0][3], "high")
        self.assertEqual(format_model_short_name("gemini-4-neon"), "Neon")
        self.assertEqual(format_model_short_name("gemini-helium"), "Helium")
        self.assertEqual(match_model_preset_label("gemini-4-neon", "medium"), MODEL_PRESETS[0][0])
        self.assertEqual(match_model_preset_label("gemini-4-carbon", "xhigh"), "Carbon XHIGH")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Without saved model, falls back to defaults even if active_game was saved earlier
            save_last_active_game(tmp_dir, "stellaris")
            self.assertEqual(
                load_saved_model_selection(tmp_dir, "gemini-4-neon", "medium", "high"),
                ("gemini-4-neon", "medium", "high"),
            )
            # Saving model selection preserves active_game, and saving active_game preserves model selection
            save_model_selection(tmp_dir, "gemini-helium", "low", "medium")
            self.assertEqual(load_last_active_game(tmp_dir, ["vic3", "stellaris", "civ6"], "vic3"), "stellaris")
            self.assertEqual(
                load_saved_model_selection(tmp_dir, "gemini-4-neon", "medium", "high"),
                ("gemini-helium", "low", "medium"),
            )
            save_last_active_game(tmp_dir, "civ6")
            self.assertEqual(
                load_saved_model_selection(tmp_dir, "gemini-4-neon", "medium", "high"),
                ("gemini-helium", "low", "medium"),
            )

            # Verify AgyStreamClient.set_model_effort hot-switches CLI flags and deep_effort while keeping setup
            cfg = load_config()
            client_cfg = dict(cfg["agy"])
            client_cfg["raw_log_path"] = str(tmp_dir / "logs" / "agy_raw.log")
            client = AgyStreamClient(client_cfg, screenshots_dir=tmp_dir / "shots")
            self.addCleanup(client.close)
            client.set_campaign_setup("瑞典1836，对手普鲁士")

            with patch.object(client, "_resolve_executable", return_value="agy"):
                cmd1 = client._build_command()
                deep1 = client._build_deep_command("复盘")
            self.assertIn("gemini-4-neon", cmd1)
            self.assertIn("medium", cmd1)
            self.assertIn("high", deep1)

            client.set_model_effort("gemini-helium", "low", deep_effort="medium")
            self.assertEqual(client.model_name, "gemini-helium")
            self.assertEqual(client.effort_level, "low")
            self.assertEqual(client.campaign_setup, "瑞典1836，对手普鲁士")

            with patch.object(client, "_resolve_executable", return_value="agy"):
                cmd2 = client._build_command()
                deep2 = client._build_deep_command("复盘")
            self.assertIn("gemini-helium", cmd2)
            self.assertIn("low", cmd2)
            self.assertIn("gemini-helium", deep2)
            self.assertIn("medium", deep2)

    def test_three_game_profiles_persistence_and_agy_hot_switch(self) -> None:
        cfg = load_config()
        profiles = build_game_profiles(cfg)
        self.assertEqual(list(profiles.keys()), ["vic3", "stellaris", "civ6"])
        for gid, prof in profiles.items():
            self.assertTrue(prof.knowledge_dir.is_dir(), f"Missing knowledge dir for {gid}")
            self.assertTrue(prof.system_prompt.strip())
            self.assertTrue(prof.whisper_initial_prompt.strip())

        # Each game has a distinct dedicated AI prompt
        self.assertEqual(len({p.system_prompt for p in profiles.values()}), 3)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            self.assertEqual(load_last_active_game(tmp_dir, list(profiles.keys()), "vic3"), "vic3")
            save_last_active_game(tmp_dir, "civ6")
            self.assertEqual(load_last_active_game(tmp_dir, list(profiles.keys()), "vic3"), "civ6")
            # Invalid saved value gracefully falls back to default
            save_last_active_game(tmp_dir, "nonexistent_game")
            self.assertEqual(load_last_active_game(tmp_dir, list(profiles.keys()), "stellaris"), "stellaris")

            # Verify AgyStreamClient.switch_profile switches prompt, router, --add-dir, and resets process cleanly
            fake_echo = (
                "import json, sys\n"
                "print(json.dumps({'event': 'init', 'init': {'conversation_id': 'c1'}}), flush=True)\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    content = msg['message']['content']\n"
                "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': content}}), flush=True)\n"
            )
            client_cfg = dict(cfg["agy"])
            client_cfg["raw_log_path"] = str(tmp_dir / "logs" / "agy_raw.log")
            client = AgyStreamClient(client_cfg, screenshots_dir=tmp_dir / "shots")
            self.addCleanup(client.close)

            with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_echo]):
                vic_reply = client.ask("一开始选瑞典有哪些好的套路")
                self.assertIn("维多利亚3", vic_reply)
                self.assertIn("斯韦阿兰", vic_reply)

            civ_prof = profiles["civ6"]
            civ_router = KnowledgeRouter(civ_prof.knowledge_dir)
            client.switch_profile(
                system_prompt=civ_prof.system_prompt,
                router=civ_router,
                knowledge_dir=civ_prof.knowledge_dir,
                history_context="存档[德国飞天]｜问:汉萨/答:水渠水坝",
            )
            with patch.object(client, "_resolve_executable", return_value="agy"):
                cmd_after = client._build_command()
            self.assertIn(str(civ_prof.knowledge_dir.resolve()), cmd_after)

            with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_echo]):
                civ_reply = client.ask("德国汉萨工业区怎么摆")
                self.assertIn("文明6", civ_reply)
                self.assertIn("存档[德国飞天]", civ_reply)
                self.assertNotIn("维多利亚3", civ_reply)

    def test_all_python_files_compile_py39_safe_and_ui_entry_guard(self) -> None:
        py_files = [APP_ROOT / "main.py", *sorted((APP_ROOT / "src").glob("*.py")), Path(__file__).resolve()]
        self.assertGreaterEqual(len(py_files), 11)
        for path in py_files:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            py_compile.compile(str(path), doraise=True)
            # Enforce Python 3.9 compatibility across runtime modules
            if path.parent.name == "src" or path.name == "main.py":
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        if node.func.attr == "write_text":
                            kw_names = {kw.arg for kw in node.keywords}
                            self.assertNotIn(
                                "newline",
                                kw_names,
                                f"Python 3.10+ write_text(newline=...) forbidden in {path}:{node.lineno}",
                            )

        # Verify src.ui & main bind cleanly and _on_global_toggle_record respects text-entry focus
        fake_ctk = types.ModuleType("customtkinter")
        fake_ctk.CTk = type("CTk", (), {})  # type: ignore[attr-defined]
        fake_ctk.CTkImage = type("CTkImage", (), {})  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"customtkinter": fake_ctk}):
            sys.modules.pop("src.ui", None)
            sys.modules.pop("main", None)
            import main as main_mod
            import src.ui as ui_mod

            self.assertTrue(hasattr(ui_mod, "Vic3AssistantApp"))
            self.assertEqual(len(ui_mod.VOICE_PRESETS), 5)
            self.assertTrue(callable(main_mod.main))

            inner_entry = object()
            outer_entry = types.SimpleNamespace(_entry=inner_entry)
            fake_app = types.SimpleNamespace(
                entry=outer_entry,
                toggle_record=MagicMock(),
                focus_get=lambda: inner_entry,
            )
            ui_mod.Vic3AssistantApp._on_global_toggle_record(fake_app)
            fake_app.toggle_record.assert_not_called()

            fake_app.focus_get = lambda: outer_entry
            ui_mod.Vic3AssistantApp._on_global_toggle_record(fake_app)
            fake_app.toggle_record.assert_not_called()

            fake_app.focus_get = lambda: None
            ui_mod.Vic3AssistantApp._on_global_toggle_record(fake_app)
            fake_app.toggle_record.assert_called_once()

            # Verify Ctrl+V returns "break" for images and None for normal text paste
            fake_paste_app = types.SimpleNamespace(
                paste_image_from_clipboard=MagicMock(return_value=True),
            )
            self.assertEqual(ui_mod.Vic3AssistantApp._on_ctrl_v(fake_paste_app), "break")
            fake_paste_app.paste_image_from_clipboard = MagicMock(return_value=False)
            self.assertIsNone(ui_mod.Vic3AssistantApp._on_ctrl_v(fake_paste_app))

            # Verify submitting empty text with a pending image sends a default image-analysis prompt
            sent_prompts: list[str] = []
            fake_submit_app = types.SimpleNamespace(
                _busy=False,
                _pending_screenshot=Path("/tmp/paste_demo.jpg"),
                entry=MagicMock(get=MagicMock(return_value="   ")),
                tts=MagicMock(),
                _send_to_helium=sent_prompts.append,
            )
            ui_mod.Vic3AssistantApp._submit_text_entry(fake_submit_app)
            self.assertEqual(len(sent_prompts), 1)
            self.assertIn("截图", sent_prompts[0])

            # Empty text WITHOUT image must do nothing
            sent_prompts.clear()
            fake_submit_app._pending_screenshot = None
            ui_mod.Vic3AssistantApp._submit_text_entry(fake_submit_app)
            self.assertEqual(sent_prompts, [])

            sys.modules.pop("src.ui", None)
            sys.modules.pop("main", None)


class TestThreeTierGuidesSetupAndAutoCache(unittest.TestCase):
    """Tests 12 deep AAR guides (Tier-2), persistent campaign setup, and zero-token web auto-cache."""

    def test_twelve_deep_guides_indexed_and_excluded_from_tier1(self) -> None:
        expected_guides = {
            "vic3": {
                "version_pitfalls_1_9_plus.md",
                "major_powers_aar.md",
                "mid_minor_starts_aar.md",
                "matchup_diplomacy_war_aar.md",
            },
            "stellaris": {
                "version_pitfalls_4_0.md",
                "meta_builds_aar.md",
                "neighbors_war_matchups_aar.md",
                "crisis_ship_counter_aar.md",
            },
            "civ6": {
                "version_pitfalls_gs.md",
                "sim_science_culture_civs_aar.md",
                "domination_faith_civs_aar.md",
                "neighbor_matchups_survival_aar.md",
            },
        }
        for gid, filenames in expected_guides.items():
            router = KnowledgeRouter(resolve_path(f"knowledge/{gid}"))
            # Deep guides must NOT leak into Tier-1 cards
            for card in router.cards:
                self.assertNotIn("/guides/", str(card.get("source_path", "")).replace("\\", "/"))
            deep_list = router.list_deep_guides()
            self.assertEqual({name for name, _title in deep_list}, filenames)
            idx_line = router.format_deep_guides_index()
            self.assertIn("[本地深度攻略目录", idx_line)
            for fname in filenames:
                self.assertIn(fname, idx_line)

    def test_campaign_setup_extraction_persistence_and_context_boost(self) -> None:
        self.assertIsNotNone(extract_campaign_setup_candidate("这局选瑞典，对手有俄国和普鲁士"))
        self.assertIsNotNone(extract_campaign_setup_candidate("开局选德国，神级难度，邻居是匈牙利"))
        self.assertIsNone(extract_campaign_setup_candidate("你好呀"))
        self.assertIsNone(extract_campaign_setup_candidate("为什么财政赤字"))

        with tempfile.TemporaryDirectory() as tmp:
            store1 = HistoryStore(Path(tmp) / "vic3")
            store1.create_session("瑞典1836")
            saved = store1.set_campaign_setup("这局选瑞典，对手有俄国和普鲁士")
            self.assertEqual(saved, "这局选瑞典，对手有俄国和普鲁士")

            # Restart reloads campaign_setup cleanly
            store2 = HistoryStore(Path(tmp) / "vic3")
            self.assertEqual(store2.get_campaign_setup(), "这局选瑞典，对手有俄国和普鲁士")

        # Campaign setup boosts faction card on strategy questions, NEVER on casual greeting
        vic_router = KnowledgeRouter(resolve_path("knowledge/vic3"))
        hits = vic_router.select("前十年先干嘛？怎么发展？", context_hint="这局选瑞典，对手有俄国和普鲁士")
        self.assertTrue(any(c["id"] == "country_sweden" for c in hits))
        self.assertEqual(vic_router.select("你好呀", context_hint="这局选瑞典，对手有俄国和普鲁士"), [])

    def test_web_tool_detection_sticky_setup_and_zero_token_auto_cache(self) -> None:
        self.assertEqual(
            detect_web_tool_call({"event": "step_update", "step_update": {"tool_name": "google_search"}}),
            "google_search",
        )
        self.assertEqual(
            detect_web_tool_call(
                {"event": "step_update", "step_update": {"tool_info": {"name": "read_url_content"}}}
            ),
            "read_url_content",
        )
        self.assertIsNone(
            detect_web_tool_call({"event": "step_update", "step_update": {"tool_name": "view_file"}})
        )

        # Simulate a turn where Helium calls google_search -> Python auto-caches answer into saved/
        fake_web_cli = (
            "import json, sys\n"
            "print(json.dumps({'event': 'init', 'init': {'conversation_id': 'w1'}}), flush=True)\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    content = msg['message']['content']\n"
            "    if '冷门秘鲁玻利维亚' in content and '秘鲁玻利维亚开局先保联统' not in content:\n"
            "        print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': 'google_search'}}), flush=True)\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '秘鲁玻利维亚开局先保联统十年前别打智利，速吃黄金矿稳定财政。'}}), flush=True)\n"
            "    else:\n"
            "        has_setup = '[本局配置]' in content\n"
            "        has_idx = '[本地深度攻略目录' in content\n"
            "        has_cached = '秘鲁玻利维亚开局先保联统' in content\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': f'setup={has_setup};idx={has_idx};cached={has_cached}'}}), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            kb_dir = tmp_dir / "kb_vic3"
            shutil.copytree(resolve_path("knowledge/vic3"), kb_dir)
            router = KnowledgeRouter(kb_dir)
            cached_events: list[Path] = []
            cfg = dict(load_config()["agy"])
            cfg.update(
                {
                    "knowledge_dir": str(kb_dir),
                    "knowledge_path": str(kb_dir),
                    "raw_log_path": str(tmp_dir / "logs" / "agy_raw.log"),
                    "max_turns_per_session": 1,  # force recycle after turn 1 to test sticky setup + local cache hit
                    "prewarm_after_reset": False,
                    "auto_cache_web_answers": True,
                }
            )
            client = AgyStreamClient(
                cfg,
                screenshots_dir=tmp_dir / "shots",
                router=router,
                on_auto_cached=cached_events.append,
            )
            self.addCleanup(client.close)
            client.set_campaign_setup("这局选冷门秘鲁玻利维亚，对手是巴西")

            with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_web_cli]):
                r1 = client.ask("冷门秘鲁玻利维亚怎么破局")
                self.assertIn("保联统", r1)
                self.assertTrue(client.last_turn_used_web)
                self.assertEqual(len(cached_events), 1)
                self.assertTrue(cached_events[0].exists())

                time.sleep(0.15)  # allow background recycle (max_turns=1)

                # Turn 2 starts fresh session -> retains sticky [本局配置], [本地深度攻略目录], AND hits auto-cached card locally!
                r2 = client.ask("冷门秘鲁玻利维亚怎么破局")
                self.assertEqual(r2, "setup=True;idx=True;cached=True")
                self.assertFalse(client.last_turn_used_web)


class TestInGameOverlayTray(unittest.TestCase):
    """Tests for Win32 overlay safety guards, game-specific safe anchors, persistence, hotkeys, and state machine."""

    def test_win32_overlay_noop_and_build_19041_capture_exclusion_guard(self) -> None:
        # On non-Windows (Linux CI), every helper safely degrades without raising
        self.assertFalse(win32_overlay.is_windows())
        self.assertEqual(win32_overlay.get_windows_build(), 0)
        self.assertFalse(win32_overlay.apply_overlay_styles(12345, click_through=True))
        self.assertFalse(win32_overlay.set_click_through(12345, True))
        self.assertFalse(win32_overlay.set_window_alpha(12345, 0.9))
        self.assertFalse(win32_overlay.set_exclude_from_capture(12345, True))
        self.assertFalse(win32_overlay.apply_win11_rounded_corners(12345))
        self.assertEqual(win32_overlay.get_monitor_dpi_scale(100, 100), 1.0)
        self.assertIsNone(win32_overlay.get_cursor_pos())

        # CRITICAL: Build < 19041 must refuse WDA_EXCLUDEFROMCAPTURE so Win10 1909 never gets a black box
        fake_user32 = MagicMock()
        fake_user32.SetWindowDisplayAffinity.return_value = 1
        with patch.object(win32_overlay, "is_windows", return_value=True), patch.object(
            win32_overlay, "get_windows_build", return_value=18363
        ), patch.object(win32_overlay, "_get_user32", return_value=fake_user32):
            self.assertFalse(win32_overlay.set_exclude_from_capture(999, True))
            fake_user32.SetWindowDisplayAffinity.assert_not_called()

        # Build >= 19041 calls SetWindowDisplayAffinity with WDA_EXCLUDEFROMCAPTURE (0x11)
        with patch.object(win32_overlay, "is_windows", return_value=True), patch.object(
            win32_overlay, "get_windows_build", return_value=22631
        ), patch.object(win32_overlay, "_get_user32", return_value=fake_user32):
            self.assertTrue(win32_overlay.set_exclude_from_capture(999, True))
            fake_user32.SetWindowDisplayAffinity.assert_called_once()
            call_args = fake_user32.SetWindowDisplayAffinity.call_args[0]
            self.assertEqual(call_args[1], win32_overlay.WDA_EXCLUDEFROMCAPTURE)

    def test_overlay_geometry_dpi_negative_coords_tiers_and_countdown(self) -> None:
        mon_1080 = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        x_v, y_v, w_v, h_v = compute_tray_geometry(mon_1080, "vic3", 460, 160, dpi_scale=1.0)
        self.assertEqual((x_v, y_v, w_v, h_v), (730, 58, 460, 160))

        _x_s, y_s, _w_s, _h_s = compute_tray_geometry(mon_1080, "stellaris", 460, 160, dpi_scale=1.0)
        self.assertEqual(y_s, 46)

        _x_c, y_c, _w_c, _h_c = compute_tray_geometry(mon_1080, "civ6", 460, 160, dpi_scale=1.0)
        self.assertEqual(y_c, 12)

        # Slide-in Y must never overflow above monitor["top"] into a stacked monitor
        self.assertEqual(compute_slide_start_y(0, 12, dpi_scale=1.0, slide_dp=16), 2)
        self.assertEqual(compute_slide_start_y(1080, 1092, dpi_scale=1.5, slide_dp=16), 1082)
        self.assertEqual(compute_slide_start_y(0, 58, dpi_scale=1.0, slide_dp=16), 42)

        # Negative X coordinate secondary/left monitor with 1.25x DPI scaling
        mon_left_2k = {"left": -2560, "top": 0, "width": 2560, "height": 1440}
        xl, yl, wl, hl = compute_tray_geometry(mon_left_2k, "vic3", 460, 160, dpi_scale=1.25)
        self.assertEqual(wl, 575)
        self.assertEqual(hl, 200)
        self.assertEqual(yl, round(58 * 1.25))
        self.assertTrue(-2560 < xl < -1000)

        # Relative drag anchor round-trip survives across coordinates
        rx, ry = compute_relative_anchor(mon_left_2k, -1800, 360, wl)
        xr, yr, _wr, _hr = compute_tray_geometry(
            mon_left_2k, "vic3", 460, 160, dpi_scale=1.25, saved_anchor=(rx, ry)
        )
        self.assertAlmostEqual(xr, -1800, delta=2)
        self.assertAlmostEqual(yr, 360, delta=2)

        # 3-tier discrete heights + monotonic streaming guard
        self.assertEqual(choose_card_height_dp(2), 160)
        self.assertEqual(choose_card_height_dp(6), 240)
        self.assertEqual(choose_card_height_dp(12), 310)
        self.assertEqual(choose_card_height_dp(2, current_height_dp=240), 240)

        # Dynamic auto-hide dwell seconds bounded cleanly
        self.assertEqual(compute_auto_hide_seconds("短答"), 10.0)
        self.assertGreater(compute_auto_hide_seconds("一" * 150), 15.0)
        self.assertEqual(compute_auto_hide_seconds("长" * 400), 24.0)

    def test_overlay_persistence_hotkeys_target_monitor_and_state_machine(self) -> None:
        # 1. Persistence merges cleanly without clobbering active_game / model / monitor_index
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            save_last_active_game(tmp_dir, "stellaris")
            save_model_selection(tmp_dir, "gemini-4-neon", "medium", "high")
            save_monitor_index(tmp_dir, 2)

            self.assertTrue(load_saved_overlay_enabled(tmp_dir, True))
            save_overlay_enabled(tmp_dir, False)
            self.assertFalse(load_saved_overlay_enabled(tmp_dir, True))

            self.assertIsNone(load_saved_overlay_anchor(tmp_dir, "vic3"))
            save_overlay_anchor(tmp_dir, "vic3", 0.62, 0.14)
            self.assertEqual(load_saved_overlay_anchor(tmp_dir, "vic3"), (0.62, 0.14))
            save_overlay_anchor(tmp_dir, "vic3", None, None)
            self.assertIsNone(load_saved_overlay_anchor(tmp_dir, "vic3"))

            self.assertEqual(load_last_active_game(tmp_dir, ["vic3", "stellaris", "civ6"], "vic3"), "stellaris")
            self.assertEqual(load_saved_monitor_index(tmp_dir, "auto"), 2)

            # 2. ScreenCapturer.get_target_monitor selects gaming monitor via mocked mss
            fake_monitors = [
                {"left": -1920, "top": 0, "width": 4480, "height": 1440},
                {"left": -1920, "top": 0, "width": 1920, "height": 1080},
                {"left": 0, "top": 0, "width": 2560, "height": 1440},
            ]
            fake_mss_mod = types.ModuleType("mss")

            class _FakeMssCtx:
                monitors = fake_monitors

                def __enter__(self) -> "_FakeMssCtx":
                    return self

                def __exit__(self, *_a: object) -> None:
                    return None

            fake_mss_mod.mss = _FakeMssCtx  # type: ignore[attr-defined]
            cap = ScreenCapturer({"monitor_index": "auto"}, save_dir=tmp_dir / "shots")
            with patch.dict(sys.modules, {"mss": fake_mss_mod}):
                target = cap.get_target_monitor(app_window_center=(-900, 500))
            self.assertEqual(target, {"left": 0, "top": 0, "width": 2560, "height": 1440})

        # 3. Hotkey parsing & toggle_overlay registration (ctrl+f9 AND IME-safe alt+`)
        self.assertEqual(parse_grave_combo("`"), frozenset())
        self.assertEqual(parse_grave_combo("alt+`"), frozenset({"alt"}))
        self.assertIsNone(parse_grave_combo("ctrl+f9"))

        overlay_calls: list[str] = []
        rec_calls: list[str] = []
        registered_combos: dict[str, object] = {}
        captured_handlers: dict[str, object] = {}

        class _FakeGlobalHotKeys:
            def __init__(self, mapping: dict[str, object]) -> None:
                registered_combos.update(mapping)

            def start(self) -> None:
                pass

            def stop(self) -> None:
                pass

        class _FakeListener:
            def __init__(self, on_press: object, on_release: object) -> None:
                captured_handlers["on_press"] = on_press
                captured_handlers["on_release"] = on_release

            def start(self) -> None:
                pass

            def stop(self) -> None:
                pass

        fake_kb = types.SimpleNamespace(GlobalHotKeys=_FakeGlobalHotKeys, Listener=_FakeListener)
        fake_pynput = types.ModuleType("pynput")
        fake_pynput.keyboard = fake_kb  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"pynput": fake_pynput, "pynput.keyboard": fake_kb}):
            mgr1 = GlobalHotkeyManager(
                {"toggle_record": "`", "toggle_overlay": "ctrl+f9"},
                on_toggle_record=lambda: rec_calls.append("rec"),
                on_screenshot=lambda: None,
                on_toggle_listen=lambda: None,
                on_toggle_overlay=lambda: overlay_calls.append("ov"),
            )
            mgr1.start()
            self.assertIn("<ctrl>+<f9>", registered_combos)
            mgr1.stop()

            # Optional alt+` rebinding fires overlay without colliding with bare `
            mgr2 = GlobalHotkeyManager(
                {"toggle_record": "`", "toggle_overlay": "alt+`"},
                on_toggle_record=lambda: rec_calls.append("rec"),
                on_screenshot=lambda: None,
                on_toggle_listen=lambda: None,
                on_toggle_overlay=lambda: overlay_calls.append("alt_ov"),
            )
            mgr2.start()
            on_press = captured_handlers["on_press"]
            on_release = captured_handlers["on_release"]
            assert callable(on_press) and callable(on_release)
            alt_key = types.SimpleNamespace(name="alt_l")
            grave_key = types.SimpleNamespace(vk=192, char="·")
            on_press(alt_key)
            on_press(grave_key)
            on_release(grave_key)
            on_release(alt_key)
            self.assertEqual(overlay_calls, ["alt_ov"])
            self.assertEqual(rec_calls, [])
            mgr2.stop()

        # 4. InGameOverlayTray full lifecycle state machine (headless via stubbed window)
        tray = InGameOverlayTray(
            master=None,
            cfg={"enabled": True, "alpha": 0.9, "pinned_alpha": 0.82},
            game_id="vic3",
            game_short_label="维多利亚3",
            font_family="Microsoft YaHei UI",
            rec_hotkey_label="`/·键",
            toggle_hotkey_label="CTRL+F9",
            get_target_monitor=lambda: {"left": 0, "top": 0, "width": 1920, "height": 1080},
            load_anchor=lambda _g: None,
            save_anchor=lambda _g, _rx, _ry: None,
            enabled=True,
        )
        with patch.object(tray, "_ensure_window", return_value=True), patch.object(
            tray, "_present_geometry", side_effect=lambda **_kw: setattr(tray, "_visible", True)
        ):
            tray.show_screenshot_toast("主屏")
            self.assertEqual(tray.state, STATE_TOAST_SHOT)
            self.assertTrue(tray._click_through)

            tray.show_recording(has_screenshot=True)
            self.assertEqual(tray.state, STATE_RECORDING)
            self.assertTrue(tray._click_through)

            tray.show_transcribing()
            self.assertEqual(tray.state, STATE_TRANSCRIBING)

            tray.show_thinking("瑞典开局怎么玩", model_short="Neon")
            self.assertEqual(tray.state, STATE_THINKING)

            tray.append_reply_delta("先在斯韦阿兰建铁矿和工具厂。")
            self.assertEqual(tray.state, STATE_STREAMING)
            self.assertFalse(tray._click_through)

            tray.finish_reply("瑞典开局怎么玩", "先在斯韦阿兰建铁矿和工具厂。", streamed_any=True)
            self.assertEqual(tray.state, STATE_READING)
            self.assertFalse(tray._click_through)

            # Capture exclusion active -> before_screenshot is a 0ms no-op returning False
            tray.excluded_from_capture = True
            self.assertFalse(tray.before_screenshot())

            # Pinning switches to full click-through
            tray.pin_card()
            self.assertEqual(tray.state, STATE_PINNED)
            self.assertTrue(tray._click_through)

            # Ctrl+F9 hides & unpins; pressing again recalls last reply in interactive READING mode
            tray.toggle_visibility()
            self.assertEqual(tray.state, STATE_HIDDEN)
            self.assertFalse(tray.is_visible)

            tray.toggle_visibility()
            self.assertEqual(tray.state, STATE_READING)
            self.assertTrue(tray.is_visible)
            self.assertFalse(tray._click_through)

            # Disabling overlay immediately hides it and blocks further popups
            tray.set_enabled(False)
            self.assertEqual(tray.state, STATE_HIDDEN)
            tray.show_recording()
            self.assertEqual(tray.state, STATE_HIDDEN)


if __name__ == "__main__":
    unittest.main()
