#!/usr/bin/env python3
"""prompt_builder 纯函数离线测试：不联网、不读凭证、不启动子进程。"""
import datetime
import unittest

import prompt_builder as pb


class PromptBuilderTests(unittest.TestCase):
    def test_sections_fixed_order_and_ids(self):
        sec = pb.build_prompt_sections(chat_text="err")
        self.assertEqual([s["id"] for s in sec], list(pb.SECTION_IDS))
        for s in sec:
            self.assertTrue(s["title"] and s["body"])

    def test_empty_skills_is_deny_all_not_enforced(self):
        text = pb.build_prompt(chat_text="x", skills=[])
        self.assertIn("显式拒绝全部技能", text)
        self.assertNotIn("已在执行层封死", text)

    def test_legacy_skills_states_no_permission_guarantee(self):
        text = pb.build_prompt(chat_text="x", skills=None)
        self.assertIn("legacy", text)
        self.assertIn("未声明权限保障", text)

    def test_configured_skill_renders_purpose_and_read_only(self):
        skills = [{"name": "switch-mcp", "purpose": "站点交换机只读核对",
                   "allowed_actions": ["display"], "mode": "read_only"}]
        text = pb.build_prompt(chat_text="x", skills=skills)
        self.assertIn("switch-mcp", text)
        self.assertIn("display", text)
        self.assertIn("read_only", text)
        self.assertIn("enforced=false", text)

    def test_history_window_boundary_is_rolling(self):
        now = datetime.datetime(2026, 11, 25, 12, 0)
        sec = pb.build_prompt_sections(chat_text="x", history_days=3, now=now)
        window = next(s for s in sec if s["id"] == "history_window")
        self.assertIn("2026-11-22 12:00", window["body"])
        self.assertIn("2026-11-25 12:00", window["body"])

    def test_placeholder_alert_chat_skips_alert_query(self):
        for placeholder in ("", "oc_", "YOUR_CHAT", "替换"):
            sec = pb.build_prompt_sections(chat_text="x", alert_reference_chat_id=placeholder)
            alert = next(s for s in sec if s["id"] == "alert_reference")
            self.assertIn("跳过告警检索", alert["body"])

    def test_history_days_validation(self):
        for bad in (0, 31, "3", None):
            with self.assertRaises(ValueError):
                pb.build_prompt_sections("x", history_days=bad)

    def test_skills_must_be_list_and_have_name(self):
        with self.assertRaises(ValueError):
            pb.build_prompt_sections("x", skills="not-a-list")
        with self.assertRaises(ValueError):
            pb.build_prompt_sections("x", skills=[{"purpose": "no-name"}])

    def test_render_and_build_prompt_are_same_sections(self):
        kwargs = {"chat_text": "x", "history_block": "h", "model": "m"}
        sec = pb.build_prompt_sections(**kwargs)
        self.assertEqual(pb.render_sections(sec), pb.build_prompt(**kwargs))

    def test_policy_view_legacy_allows_ai_but_no_enforcement(self):
        policy = pb._normalize_policy({"state": "legacy"}, None)
        self.assertFalse(policy["execution_supported"])
        self.assertTrue(policy["ai_execution_allowed"])

    def test_policy_view_non_legacy_blocks_whole_ai(self):
        for state in ("deny_all", "requested"):
            policy = pb._normalize_policy({"state": state}, None)
            self.assertFalse(policy["execution_supported"])
            self.assertFalse(policy["ai_execution_allowed"])

    def test_builder_rejects_read_write_bad_purpose_and_dup_actions(self):
        base = {"name": "switch-mcp", "purpose": "只读核对",
                "allowed_actions": ["lookup"], "mode": "read_only"}
        for bad in (
            dict(base, mode="read_write"),
            dict(base, purpose=""),
            dict(base, purpose="a\t\nb"),
            dict(base, allowed_actions=[]),
            dict(base, allowed_actions=["lookup", "lookup"]),
        ):
            with self.assertRaises(ValueError):
                pb.build_prompt_sections("x", skills=[bad])


if __name__ == "__main__":
    unittest.main()
