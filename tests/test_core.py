"""Unit tests for voice command state machine and Antigravity stream-json client."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from src.agy_client import (
    AgyStreamClient,
    build_user_prompt,
    extract_final_response,
    extract_text_delta,
)
from src.voice_engine import VoiceCommandStateMachine


class TestVoiceCommandStateMachine(unittest.TestCase):
    def _make_sm(self) -> VoiceCommandStateMachine:
        return VoiceCommandStateMachine(
            start_keywords=["开始", "开始提问"],
            stop_keywords=["结束", "发送"],
            screenshot_keywords=["截图", "截屏"],
        )

    def test_separate_utterances_start_question_stop(self) -> None:
        sm = self._make_sm()
        # Partial detects "开始" immediately
        self.assertEqual(sm.process_partial("开始"), [("start_record", "开始")])
        self.assertTrue(sm.recording)
        # Finalize the "开始" utterance
        self.assertEqual(sm.process_final("开始"), [])
        self.assertTrue(sm.recording)
        # User speaks question
        self.assertEqual(sm.process_final("我 现在 财政 赤字 怎么 办"), [])
        # User says "结束"
        actions = sm.process_final("结束")
        self.assertEqual(actions, [("stop_record", "我现在财政赤字怎么办")])
        self.assertFalse(sm.recording)

    def test_single_breath_start_question_stop(self) -> None:
        sm = self._make_sm()
        self.assertEqual(sm.process_partial("开始 帮我看看"), [("start_record", "开始")])
        actions = sm.process_final("开始 帮 我 看看 建筑 部门 怎么 建 结束")
        self.assertEqual(actions, [("stop_record", "帮我看看建筑部门怎么建")])
        self.assertFalse(sm.recording)

    def test_screenshot_while_idle_and_during_recording(self) -> None:
        sm = self._make_sm()
        self.assertEqual(sm.process_partial("截图"), [("screenshot", "截图")])
        self.assertEqual(sm.process_final("截图"), [])
        self.assertFalse(sm.recording)

        # Screenshot mid-recording
        sm.start_manual_recording()
        self.assertEqual(sm.process_partial("帮我 截图 看看 这个 面板"), [("screenshot", "截图")])
        actions = sm.process_final("帮我 截图 看看 这个 面板 结束")
        self.assertEqual(actions, [("stop_record", "帮我截图看看这个面板")])

    def test_manual_hotkey_toggle(self) -> None:
        sm = self._make_sm()
        self.assertTrue(sm.start_manual_recording())
        sm.process_final("怎么 降低 激进 派")
        text = sm.stop_manual_recording("数量")
        self.assertEqual(text, "怎么降低激进派数量")
        self.assertFalse(sm.recording)


class TestAgyClientHelpers(unittest.TestCase):
    def test_build_user_prompt_with_screenshot_and_system(self) -> None:
        prompt = build_user_prompt(
            question="现在该建什么厂？",
            screenshot_path=Path("/tmp/vic3_test.png"),
            system_prompt="简短回答。",
            is_first_turn=True,
        )
        self.assertIn("[系统设定]", prompt)
        self.assertIn("简短回答。", prompt)
        self.assertIn("vic3_test.png", prompt)
        self.assertIn("现在该建什么厂？", prompt)

    def test_extract_text_delta_and_final_response(self) -> None:
        ev = {
            "event": "step_update",
            "step": {"agent_response": {"text_delta": "先建工具厂"}},
        }
        self.assertEqual(extract_text_delta(ev), "先建工具厂")

        res_ev = {"event": "result", "status": "ok", "response": "先建工具厂和铁矿。"}
        self.assertEqual(extract_final_response(res_ev), ("先建工具厂和铁矿。", None))

        err_ev = {"event": "result", "status": "error", "error": {"message": "quota exceeded"}}
        self.assertEqual(extract_final_response(err_ev), ("", "quota exceeded"))

    def test_persistent_stream_json_roundtrip_with_fake_cli(self) -> None:
        """Spawn a tiny Python subprocess mimicking `agy --input-format stream-json --output-format stream-json`."""
        fake_script = (
            "import json, sys\n"
            "print(json.dumps({'event': 'init'}), flush=True)\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    content = msg['message']['content']\n"
            "    print(json.dumps({'event': 'step_update', 'text_delta': '收到:'}), flush=True)\n"
            "    print(json.dumps({'event': 'result', 'status': 'ok', 'response': '收到:' + content.splitlines()[-1]}), flush=True)\n"
        )
        cfg = {
            "executable": sys.executable,
            "model": "gemini-helium",
            "effort": "low",
            "mode": "auto",
            "turn_timeout_seconds": 10,
            "system_prompt": "简短回答",
        }
        client = AgyStreamClient(cfg, screenshots_dir=Path("/tmp/vic3_test_shots"))
        with patch.object(client, "_build_command", return_value=[sys.executable, "-u", "-c", fake_script]):
            deltas: list[str] = []
            r1 = client.ask("怎么降赤字", on_delta=deltas.append)
            self.assertEqual(deltas, ["收到:"])
            self.assertEqual(r1, "收到:玩家提问：怎么降赤字")

            # Second turn reuses the same persistent process
            r2 = client.ask("那关税呢")
            self.assertEqual(r2, "收到:玩家提问：那关税呢")
            client.close()


if __name__ == "__main__":
    unittest.main()
