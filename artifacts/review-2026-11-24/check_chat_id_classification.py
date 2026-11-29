#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立只读验收检查（2026-11-24 审查产物，对齐当前工作树）。

用途：为修复代理验收提供离线、合成、不触网的回归基线。
- 不调用真实 lark-cli / doubao cli / 浏览器 / 机器人接口，不发消息、不打电话；
- 不读取真实凭据；所有外部依赖以 Mock/合成文本替代；
- 不修改仓库既有 test_*.py，文件名不匹配 CI 的 test_*.py 发现规则。

分组：
  A. parse_fields 页面文本分类
  B. read_ticket 路径（登录 / 告警 / 明确无会话标记 / 关闭无号重试 / 加载失败 / 字段未就绪 / 缺转人工时间）
  C. ticket_info 结果映射（三类失败分类 + 明确无会话标记 + 告警 + 成功；closed 不单独构成无会话）
  D. process_new 分支（pending / seen / 去重 / giveup）
  E. 提醒分类等待语义

标注约定：
  - 「当前行为」用例断言现有代码实际表现，应通过；
  - `ACCEPTANCE` 注释标出仍未满足的修复目标；`@unittest.skip` 占位用例在落地后启用。
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import cdp_client as cdp  # noqa: E402
import read_oncall_chat as core  # noqa: E402
import watch_and_run as watch  # noqa: E402
import ai_task_guard as guard  # noqa: E402

OC_A = "oc_" + "a" * 32
OC_B = "oc_" + "b" * 32
OC_C = "oc_" + "c" * 32

BODY_MANUAL = (
    "Requester\n张三\nForm Type\nService Ticket\n"
    "Helpdesk Session Chat ID\n" + OC_A + "\n"
    "Transfer to agent at\n2026-11-24 11:20:00"
)
BODY_ALERT = "Form Type\nAlert\nRequester\nMonisight"
BODY_CLOSED_NO_SESSION = (
    "Form Type\nService Ticket\nClosure Type\nResolved\n"
    "conversation ended at\n2026-11-24 10:00:00"
)
BODY_LOGIN = "扫码登录 Log In With QR Code Scan this QR code"
BODY_CHATID_ONLY = "Helpdesk Session Chat ID\n" + OC_B
BODY_UNRELATED_OC = "Requester\n李四\n参考群 " + OC_C
BODY_PARTIAL = "工单标题\n某个待处理问题\nForm Type\nRequest"
BODY_EMPTY = ""


def card(pos, ticket="51234567", mid=None):
    return {
        "message_id": mid or "om_fixture_%s" % pos,
        "message_position": str(pos),
        "msg_type": "interactive",
        "create_time": "2026-11-24 11:31",
        "mentions": [{"id": "ou_fixture", "name": "测试本人"}],
        "content": '<card title="%s">https://glata.bytedance.com/ens/engineer/serviceTicket/detail/%s</card>'
        % (core.NEW_TICKET_KEYWORD, ticket),
    }


class FakeConn:
    """按预设文本序列返回页面 body；不建立真实 WebSocket。"""

    def __init__(self, bodies):
        self.bodies = list(bodies)
        self.calls = []

    def call(self, method, params=None):
        self.calls.append(method)
        return {"result": {}}

    def ev(self, expr):
        return self.bodies.pop(0) if self.bodies else ""

    def close(self):
        pass


class ParseFieldsTests(unittest.TestCase):
    """A. parse_fields 对页面文本的分类能力（纯函数，无外部依赖）。"""

    def test_manual_session_full_fields(self):
        f = cdp.parse_fields(BODY_MANUAL)
        self.assertEqual(f["chat_id"], OC_A)
        self.assertEqual(f["transfer_time"], "2026-11-24 11:20:00")
        self.assertFalse(f["closed"])
        self.assertFalse(f["_login_page"])

    def test_alert_form_type_detected(self):
        f = cdp.parse_fields(BODY_ALERT)
        self.assertEqual((f["form_type"] or "").strip(), "Alert")
        self.assertIsNone(f["chat_id"])

    def test_closed_without_session_parse_flags_closed_only(self):
        # 解析层仍可置 closed 标志，但该标志本身不能作为「无值班号」跳过依据。
        f = cdp.parse_fields(BODY_CLOSED_NO_SESSION)
        self.assertTrue(f["closed"])
        self.assertIsNotNone(f["session_end_time"])
        self.assertIsNone(f["chat_id"])
        self.assertNotIn("explicit_no_session", f)

    def test_login_page_flag(self):
        f = cdp.parse_fields(BODY_LOGIN)
        self.assertTrue(f["_login_page"])
        self.assertIsNone(f["chat_id"])

    def test_chat_id_without_transfer_is_incomplete(self):
        f = cdp.parse_fields(BODY_CHATID_ONLY)
        self.assertEqual(f["chat_id"], OC_B)
        self.assertIsNone(f["transfer_time"])

    def test_unrelated_oc_fallback_can_grab_wrong_group(self):
        # ACCEPTANCE（R5 / T5）：标签正则未命中时，不应取正文任意位置的 oc_；
        # 当前实现仍存在误抓风险。
        f = cdp.parse_fields(BODY_UNRELATED_OC)
        self.assertEqual(f["chat_id"], OC_C)

    def test_queued_open_body_is_not_closed(self):
        # 排队中、尚未转人工的开放工单：不得被判定为关闭无会话而跳过。
        f = cdp.parse_fields("Requester\n李四\nForm Type\nService Ticket\nStatus\nQueued")
        self.assertFalse(f["closed"])
        self.assertIsNone(f["closure_type"])
        self.assertIsNone(f["session_end_time"])

    def test_empty_closure_label_does_not_leak_next_field_label(self):
        # 修复复核：Closure Type 后值为空时，不得跨行抓到下一行 "Form Type"，
        # 误置 closed=True。空值不算关闭态。
        f = cdp.parse_fields("Closure Type\n\nForm Type\nService Ticket")
        self.assertFalse(f["closed"])
        self.assertIsNone(f["closure_type"])
        self.assertEqual((f["form_type"] or "").strip(), "Service Ticket")


class ReadTicketTests(unittest.TestCase):
    """B. read_ticket 各路径的返回/抛错分类。"""

    def _run(self, bodies, timeout=1.0, poll=0.1):
        with patch.object(cdp, "ensure_chrome", return_value=True), \
             patch.object(cdp, "_pick_page",
                          return_value={"webSocketDebuggerUrl": "ws://fixture"}), \
             patch.object(cdp, "_Conn", lambda ws: FakeConn(bodies)):
            return cdp.read_ticket("51234567", timeout=timeout, poll=poll)

    def test_login_page_raises_login_required(self):
        with self.assertRaises(cdp.GlataLoginRequired) as ctx:
            self._run([BODY_LOGIN] * 5)
        self.assertIn("重新登录 Glata", str(ctx.exception))

    def test_alert_returns_early_without_waiting_for_chat_id(self):
        meta = self._run([BODY_ALERT])
        self.assertEqual((meta["form_type"] or "").strip(), "Alert")
        self.assertIsNone(meta["chat_id"])

    def test_closed_body_without_chat_id_is_fields_not_ready(self):
        # 第三轮口径：关闭/结束但无会话号、又无明确无会话标记，不能判无会话，
        # 按字段未就绪抛错重试，不得提前返回 no_session。
        with self.assertRaises(cdp.GlataFieldsNotReady):
            self._run([BODY_CLOSED_NO_SESSION] * 20)

    def test_explicit_no_session_marker_returns_meta(self):
        f = cdp.parse_fields(BODY_CLOSED_NO_SESSION)
        f["explicit_no_session"] = True
        body = BODY_CLOSED_NO_SESSION + "\nNo active session\n"
        with patch.object(cdp, "parse_fields", return_value=f):
            meta = self._run([body])
        self.assertTrue(meta["no_session"])
        self.assertIsNone(meta["chat_id"])

    def test_closed_body_with_past_chat_id_still_returns_chat_id(self):
        # 关闭工单若页面仍渲染历史群号：chat_id 分支优先，不能按无会话跳过。
        body = (BODY_MANUAL + "\nClosure Type\nResolved\n"
                "conversation ended at\n2026-11-24 10:30:00")
        meta = self._run([body])
        self.assertEqual(meta["chat_id"], OC_A)
        self.assertFalse(meta.get("no_session"))

    def test_partial_body_times_out_as_fields_not_ready(self):
        with self.assertRaises(cdp.GlataFieldsNotReady) as ctx:
            self._run([BODY_PARTIAL] * 20)
        self.assertIn("页面字段未就绪", str(ctx.exception))

    def test_empty_body_is_page_unavailable(self):
        with self.assertRaises(cdp.GlataPageUnavailable):
            self._run([BODY_EMPTY] * 20)

    def test_chat_id_without_transfer_currently_times_out(self):
        # 当前行为：缺 transfer_time 仍卡到超时（GlataFieldsNotReady）。
        # ACCEPTANCE（R4 / T5）：应区分「chat_id 可读但字段不全」与「页面未就绪」。
        with self.assertRaises(cdp.GlataFieldsNotReady):
            self._run([BODY_CHATID_ONLY] * 20)


class TicketInfoMappingTests(unittest.TestCase):
    """C. ticket_info 把页面结果映射成主循环可用的元数据。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmp.name, ".ticket_cache.json")
        self._cache_patch = patch.object(core, "TICKET_CACHE_FILE", self.cache_path)
        self._cache_patch.start()
        core._ticket_cache = None
        core._recent_ticket_failure.clear()
        self.logs = []
        self._log_patch = patch.object(core, "log", side_effect=lambda m: self.logs.append(m))
        self._log_patch.start()

    def tearDown(self):
        self._log_patch.stop()
        self._cache_patch.stop()
        core._ticket_cache = None
        core._recent_ticket_failure.clear()
        self.tmp.cleanup()

    def test_login_exception_returns_none_and_records_login_reason(self):
        def boom(_no):
            raise cdp.GlataLoginRequired(cdp.login_help())
        with patch.object(cdp, "read_ticket", side_effect=boom):
            meta = core.ticket_info("51234567")
        self.assertIsNone(meta)
        failure = core.ticket_failure("51234567")
        self.assertEqual(failure["reason"], core.TICKET_FAIL_LOGIN)
        self.assertTrue(any("登录态失效" in m for m in self.logs))

    def test_load_exception_records_page_unavailable(self):
        with patch.object(cdp, "read_ticket",
                          side_effect=cdp.GlataPageUnavailable("no page")):
            self.assertIsNone(core.ticket_info("51234568"))
        self.assertEqual(core.ticket_failure("51234568")["reason"],
                         core.TICKET_FAIL_LOAD)

    def test_parse_exception_records_fields_not_ready(self):
        with patch.object(cdp, "read_ticket",
                          side_effect=cdp.GlataFieldsNotReady("fields")):
            self.assertIsNone(core.ticket_info("51234569"))
        self.assertEqual(core.ticket_failure("51234569")["reason"],
                         core.TICKET_FAIL_PARSE)

    def test_alert_meta_marks_alert_only(self):
        with patch.object(cdp, "read_ticket", return_value={"form_type": "Alert"}):
            meta = core.ticket_info("51234570")
        self.assertTrue(meta["alert_only"])
        self.assertIsNone(core.ticket_failure("51234570"))

    def test_success_meta_carries_chat_id_and_clears_failure(self):
        core._recent_ticket_failure["51234571"] = {"reason": core.TICKET_FAIL_PARSE,
                                                   "detail": "stale"}
        with patch.object(cdp, "read_ticket",
                          return_value={"chat_id": OC_A, "transfer_time": "2026-11-24 11:20:00"}):
            meta = core.ticket_info("51234571")
        self.assertEqual(meta["chat_id"], OC_A)
        self.assertIsNone(core.ticket_failure("51234571"))

    def test_closed_meta_without_chat_id_is_not_no_session(self):
        # 第三轮口径：closed/结束状态不能替代明确无会话结论；无号且无标记按解析未就绪
        # 返回 None，记 PARSE 失败，不写入缓存、不置 no_session。
        with patch.object(cdp, "read_ticket",
                          return_value={"closed": True, "closure_type": "Resolved",
                                        "session_end_time": "2026-11-24 10:00:00"}):
            meta = core.ticket_info("51234572")
        self.assertIsNone(meta)
        self.assertEqual(core.ticket_failure("51234572")["reason"],
                         core.TICKET_FAIL_PARSE)
        self.assertNotIn("51234572", core._ticket_cache)

    def test_explicit_no_session_marker_is_skipped(self):
        with patch.object(cdp, "read_ticket",
                          return_value={"explicit_no_session": True}):
            meta = core.ticket_info("51234574")
        self.assertIsNotNone(meta)
        self.assertTrue(meta["no_session"])
        self.assertIsNone(meta.get("chat_id"))
        self.assertIsNone(core.ticket_failure("51234574"))

    def test_loaded_page_without_session_and_not_closed_is_parse_failure(self):
        with patch.object(cdp, "read_ticket", return_value={"form_type": "Request"}):
            self.assertIsNone(core.ticket_info("51234573"))
        self.assertEqual(core.ticket_failure("51234573")["reason"],
                         core.TICKET_FAIL_PARSE)


class ProcessNewBranchTests(unittest.TestCase):
    """D. 主循环 process_new 的定位分支与去重。"""

    def _run(self, cards, locate, state=None, jobs=None):
        state = state or {"seen": [], "pending": {}, "tasks": {}}
        jobs = jobs or {}
        with patch.object(watch, "fetch_cards", return_value=cards), \
             patch.object(watch, "locate_group", side_effect=locate), \
             patch.object(watch, "save_state"), patch.object(watch, "log"), \
             patch.object(watch, "start_ai_job", return_value={"log_path": "fixture.log"}) as ai:
            watch.process_new(Mock(), None, SimpleNamespace(workers=3), state, jobs)
        # 多轮连续重试：回拨下次重试时间，模拟已到重试点（与既有测试约定一致）
        for v in state["pending"].values():
            v["next_retry"] = 0
        return ai, state, jobs

    def locate_failed(self, err, reason=None):
        def _locate(runner, card, cache):
            info = {"ticket_no": "51234567", "ticket_metadata_loaded": False}
            if reason:
                info["ticket_fail_reason"] = reason
            return None, cache, info, err
        return _locate

    def locate_success(self, runner, card, cache):
        info = {"ticket_no": "51234567", "transfer_time": "2026-11-24 11:20:00"}
        return {"chat_id": OC_A, "name": "工单页直取"}, cache, info, "ticket_page"

    def test_page_failed_enters_pending_not_seen(self):
        ai, state, jobs = self._run([card(1)], self.locate_failed("ticket_page_failed"))
        mid = card(1)["message_id"]
        self.assertEqual(state["pending"][mid]["retry"], 1)
        self.assertNotIn(mid, state["seen"])
        ai.assert_not_called()

    def test_login_failure_persists_fail_reason_in_pending(self):
        ai, state, _ = self._run(
            [card(1)], self.locate_failed("ticket_page_failed", core.TICKET_FAIL_LOGIN))
        mid = card(1)["message_id"]
        self.assertEqual(state["pending"][mid]["fail_reason"], core.TICKET_FAIL_LOGIN)
        self.assertNotIn(mid, state["seen"])
        ai.assert_not_called()

    def test_alert_ticket_skipped_to_seen(self):
        ai, state, _ = self._run([card(1)], self.locate_failed("alert_ticket"))
        self.assertIn(card(1)["message_id"], state["seen"])
        ai.assert_not_called()

    def test_resolved_no_session_skipped_to_seen(self):
        ai, state, _ = self._run(
            [card(1)],
            lambda r, c, cache: (None, cache, {"ticket_no": "51234567", "closed": True},
                                 "resolved_no_session"))
        self.assertIn(card(1)["message_id"], state["seen"])
        self.assertEqual(state["pending"], {})
        ai.assert_not_called()

    def test_no_ticket_no_skipped_to_seen(self):
        ai, state, _ = self._run([card(1)], self.locate_failed("no_ticket_no"))
        self.assertIn(card(1)["message_id"], state["seen"])
        ai.assert_not_called()

    def test_giveup_after_budget_marked_seen(self):
        mid = card(1)["message_id"]
        state = {"seen": [], "pending": {mid: {"retry": 5}}, "tasks": {}}
        ai, state, _ = self._run([card(1)], self.locate_failed("ticket_page_failed"), state)
        self.assertIn(mid, state["seen"])
        self.assertNotIn(mid, state["pending"])
        ai.assert_not_called()

    # ---- 登录分流约定（R1）：认证失败单独计数，不烧定位预算、不 giveup、不入 seen ----

    def test_login_does_not_consume_location_budget(self):
        ai, state, _ = self._run(
            [card(1)], self.locate_failed("ticket_page_failed", core.TICKET_FAIL_LOGIN))
        mid = card(1)["message_id"]
        entry = state["pending"][mid]
        self.assertEqual(entry["retry"], 0)
        self.assertEqual(entry["auth_retry"], 1)
        self.assertEqual(entry["fail_reason"], core.TICKET_FAIL_LOGIN)
        self.assertNotIn(mid, state["seen"])
        ai.assert_not_called()

    def test_login_above_location_cap_stays_pending(self):
        mid = card(1)["message_id"]
        state = {"seen": [], "tasks": {},
                 "pending": {mid: {"retry": watch.RETRY_MAX,
                                   "fail_reason": core.TICKET_FAIL_LOGIN}}}
        _, state, _ = self._run(
            [card(1)], self.locate_failed("ticket_page_failed", core.TICKET_FAIL_LOGIN), state)
        self.assertNotIn(mid, state["seen"])
        self.assertEqual(state["pending"][mid]["retry"], watch.RETRY_MAX)
        self.assertEqual(state["pending"][mid]["auth_retry"], 1)

    def test_login_then_parse_transition_drops_auth_counter(self):
        state = {"seen": [], "pending": {}, "tasks": {}}
        _, state, _ = self._run(
            [card(1)], self.locate_failed("ticket_page_failed", core.TICKET_FAIL_LOGIN), state)
        _, state, _ = self._run(
            [card(1)], self.locate_failed("ticket_page_failed", core.TICKET_FAIL_PARSE), state)
        entry = state["pending"][card(1)["message_id"]]
        self.assertEqual(entry["retry"], 1)
        self.assertNotIn("auth_retry", entry)
        self.assertEqual(entry["fail_reason"], core.TICKET_FAIL_PARSE)

    def test_recovery_after_login_failure_marks_running(self):
        state = {"seen": [], "pending": {}, "tasks": {}}
        _, state, _ = self._run(
            [card(1)], self.locate_failed("ticket_page_failed", core.TICKET_FAIL_LOGIN), state)
        ai, state, _ = self._run([card(1)], self.locate_success, state)
        mid = card(1)["message_id"]
        self.assertEqual(state["pending"][mid]["state"], "running")
        self.assertNotIn("auth_retry", state["pending"][mid])
        ai.assert_called_once()

    def test_duplicate_round_does_not_start_second_ai(self):
        key = guard.task_key("51234567", "2026-11-24 11:20:00", OC_A, None)
        state = {"seen": [], "pending": {}, "tasks": {key: {"owner": "om_old", "status": "done"}}}
        ai, state, jobs = self._run([card(2)], self.locate_success, state)
        self.assertIn(card(2)["message_id"], state["seen"])
        ai.assert_not_called()
        self.assertEqual(jobs, {})


class NotifyClassificationTests(unittest.TestCase):
    """E. 提醒分支：人工/告警未确认前不得猜测发送。"""

    def test_human_unknown_type_waits_for_page_confirmation(self):
        from ticket_notify import NotificationManager

        tmp = tempfile.TemporaryDirectory()
        state_path = os.path.join(tmp.name, ".notify_state.json")
        manager = NotificationManager("human", Mock(), state_path, core, lambda m: None)
        mid = card(1)["message_id"]
        manager.state["entries"][mid] = {"status": "awaiting_classification", "ticket_no": "51234567"}

        # 工单页未能加载：info 没有 ticket_metadata_loaded / form_type。
        manager.confirm_manual(card(1), {"ticket_no": "51234567"})
        self.assertEqual(manager.state["entries"][mid]["status"], "awaiting_classification")
        manager.client.send.assert_not_called()
        manager.client.urgent_phone.assert_not_called()
        tmp.cleanup()

    def test_human_alert_only_filtered(self):
        from ticket_notify import NotificationManager

        tmp = tempfile.TemporaryDirectory()
        state_path = os.path.join(tmp.name, ".notify_state.json")
        manager = NotificationManager("human", Mock(), state_path, core, lambda m: None)
        mid = card(1)["message_id"]
        manager.state["entries"][mid] = {"status": "awaiting_classification", "ticket_no": "51234567"}
        manager.confirm_manual(card(1), {"ticket_no": "51234567", "alert_only": True})
        self.assertEqual(manager.state["entries"][mid]["status"], "filtered_alert")
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
