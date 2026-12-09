#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警历史窗口 helper 合成回归：不跑真实网络 / CLI / AI，全部用合成分页验收边界。

覆盖边界：3 天内 / 恰好起点（闭区间）/ 超窗 / 未来时间 / 缺时间 / 分页混合 /
摘要超窗引用拒绝；另含非法 days、零长度窗、起止下推参数、相关性强特征 gate。
"""
import datetime
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("GLATA_WATCH_BASE", os.path.dirname(os.path.abspath(__file__)))

import alert_history_window as ahw  # noqa: E402

TZ = datetime.timezone(datetime.timedelta(hours=8))
NOW = datetime.datetime(2026, 11, 25, 12, 0, 0, tzinfo=TZ).timestamp()
CHAT_ID = "oc_alert_group_test"


def make_msg(msg_id, epoch=None, wallclock=None, content="", sender="告警机器人",
             chat_id=CHAT_ID, reporter=None, url=None):
    msg = {
        "message_id": msg_id,
        "msg_type": "interactive",
        "content": content,
        "sender": {"name": sender},
        "chat_id": chat_id,
    }
    if reporter:
        msg["reporter"] = reporter
    if url:
        msg["url"] = url
    if wallclock is not None:
        msg["create_time"] = wallclock
    elif epoch is not None:
        msg["create_time"] = int(epoch * 1000)  # 毫秒 epoch 字符串形态
    else:
        msg["create_time"] = None
    return msg


def at(days=0, hours=0, minutes=0):
    return NOW - days * 86400 - hours * 3600 - minutes * 60


class WindowBuildTest(unittest.TestCase):
    def test_window_is_rolling_and_closed(self):
        w = ahw.build_window(CHAT_ID, days=3, now=NOW)
        self.assertEqual(w.end_epoch, NOW)
        self.assertAlmostEqual(w.start_epoch, NOW - 3 * 86400, places=6)
        self.assertEqual(w.days, 3)

    def test_server_range_params_are_pushed_down(self):
        w = ahw.build_window(CHAT_ID, days=3, now=NOW)
        params = w.server_range_params()
        self.assertEqual(params["chat_id"], CHAT_ID)
        self.assertEqual(params["start"], "2026-11-22T12:00:00+08:00")
        self.assertEqual(params["end"], "2026-11-25T12:00:00+08:00")
        self.assertIn(params["start"], w.cli_range_args())
        self.assertIn("--start", w.cli_range_args())
        self.assertIn("--end", w.cli_range_args())

    def test_illegal_days_rejected_explicitly(self):
        for bad in (-1, "3", math.nan, math.inf, None, True):
            with self.assertRaises(ahw.InvalidWindowError, msg="days=%r" % (bad,)):
                ahw.build_window(CHAT_ID, days=bad, now=NOW)

    def test_zero_day_window_is_zero_length_closed(self):
        # days=0 的业务禁用/全量含义由中央冻结；helper 只做算术：[now, now]。
        w = ahw.build_window(CHAT_ID, days=0, now=NOW)
        self.assertEqual(w.start_epoch, w.end_epoch)
        self.assertEqual(ahw.classify_time(NOW, w), "in")
        self.assertEqual(ahw.classify_time(NOW - 1, w), "before")
        self.assertEqual(ahw.classify_time(NOW + 1, w), "after")

    def test_time_parser_unknown_value_is_none(self):
        for bad in (None, "", "   ", "昨天", "not-a-time", float("nan")):
            self.assertIsNone(ahw.parse_epoch(bad), msg="value=%r" % (bad,))

    def test_time_parser_supports_epoch_seconds_ms_and_iso(self):
        self.assertAlmostEqual(ahw.parse_epoch(int(NOW)), NOW, places=3)
        self.assertAlmostEqual(ahw.parse_epoch(str(int(NOW * 1000))), NOW, places=3)
        iso = datetime.datetime.fromtimestamp(NOW, TZ).isoformat()
        self.assertAlmostEqual(ahw.parse_epoch(iso), NOW, places=3)


class AlertPaginationTest(unittest.TestCase):
    def setUp(self):
        import oncall_ai_summary
        from unittest.mock import Mock
        self.read = oncall_ai_summary._read_alert_window
        self.window = ahw.build_window(CHAT_ID, days=3, now=NOW)
        self.runner = Mock()

    @staticmethod
    def page(rows, token=None):
        return {'data': {'messages': rows, 'has_more': token is not None, 'page_token': token}}

    def test_complete_pages_preserve_source_filter_wrong_group_and_recalled(self):
        first = dict(make_msg('om_first', epoch=NOW), message_app_link='https://example.invalid/source')
        recalled = dict(make_msg('om_recalled', epoch=NOW), deleted=True)
        wrong = make_msg('om_wrong', epoch=NOW, chat_id='oc_other')
        last = make_msg('om_last', epoch=NOW)
        self.runner.call.side_effect = [self.page([first], 'cursor'), self.page([first, recalled, wrong, last])]
        rows, error = self.read(self.runner, self.window)
        self.assertIsNone(error)
        self.assertEqual([m['message_id'] for m in rows], ['om_first', 'om_last'])
        self.assertEqual(rows[0]['url'], first['message_app_link'])
        for entry in self.runner.call.call_args_list:
            self.assertLessEqual(entry.kwargs['timeout'], 12)
            self.assertIn('2026-11-22T12:00:00+08:00', entry.args[0])
            self.assertIn('2026-11-25T12:00:00+08:00', entry.args[0])
        self.assertEqual(self.runner.call.call_args.args[0][-2:], ['--page-token', 'cursor'])

    def test_partial_page_failure_retains_rows_not_complete(self):
        first = make_msg('om_first', epoch=NOW)
        self.runner.call.side_effect = [self.page([first], 'next'), TimeoutError()]
        rows, error = self.read(self.runner, self.window)
        self.assertEqual([m['message_id'] for m in rows], ['om_first'])
        self.assertTrue(error)

    def test_repeated_cursor_and_page_limit_are_not_complete(self):
        self.runner.call.return_value = self.page([], 'same')
        self.assertIn('重复', self.read(self.runner, self.window)[1])
        self.assertEqual(self.runner.call.call_count, 2)
        self.assertIn('上限', self.read(self.runner, self.window, page_limit=1)[1])


class ClipBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.window = ahw.build_window(CHAT_ID, days=3, now=NOW)

    def _clip(self, msgs):
        return ahw.clip_messages(msgs, self.window)

    def test_in_window_message_accepted(self):
        msg = make_msg("om_in", epoch=at(hours=2))
        accepted, skipped = self._clip([msg])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["message_id"], "om_in")
        self.assertAlmostEqual(accepted[0]["_epoch"], at(hours=2), places=3)
        self.assertEqual(skipped, [])

    def test_exact_start_is_inclusive(self):
        msg = make_msg("om_start", epoch=self.window.start_epoch)
        accepted, skipped = self._clip([msg])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["message_id"], "om_start")
        self.assertEqual(skipped, [])

    def test_exact_now_is_inclusive(self):
        msg = make_msg("om_now", epoch=NOW)
        accepted, _ = self._clip([msg])
        self.assertEqual(len(accepted), 1)

    def test_out_of_window_message_rejected(self):
        msg = make_msg("om_old", epoch=at(days=4, hours=1))
        accepted, skipped = self._clip([msg])
        self.assertEqual(accepted, [])
        self.assertEqual(skipped[0]["reason"], "out_of_window")

    def test_future_message_rejected(self):
        msg = make_msg("om_future", epoch=NOW + 3600)
        accepted, skipped = self._clip([msg])
        self.assertEqual(accepted, [])
        self.assertEqual(skipped[0]["reason"], "future_time")

    def test_missing_or_unparsable_time_conservative_excluded(self):
        for msg in (make_msg("om_no_time"), make_msg("om_bad_time", wallclock="三天前")):
            accepted, skipped = self._clip([msg])
            self.assertEqual(accepted, [], msg["message_id"])
            self.assertEqual(skipped[0]["reason"], "unknown_time")

    def test_mixed_pagination_strictly_clipped_locally(self):
        # 模拟三页：第 1 页全是超窗旧告警，第 2 页跨边界，第 3 页含未来时间。
        page1 = [make_msg("om_p1_old1", epoch=at(days=10)),
                 make_msg("om_p1_old2", epoch=at(days=5))]
        page2 = [make_msg("om_p2_edge_old", epoch=at(days=3, hours=1)),
                 make_msg("om_p2_in1", epoch=at(days=2, hours=3)),
                 make_msg("om_p2_in2", epoch=at(hours=4))]
        page3 = [make_msg("om_p3_no_time"),
                 make_msg("om_p3_future", epoch=NOW + 7200)]
        mixed = page1 + page2 + page3
        accepted, skipped = self._clip(mixed)

        accepted_ids = {m["message_id"] for m in accepted}
        self.assertEqual(accepted_ids, {"om_p2_in1", "om_p2_in2"})
        reasons = {s["message_id"]: s["reason"] for s in skipped}
        self.assertEqual(reasons["om_p1_old1"], "out_of_window")
        self.assertEqual(reasons["om_p1_old2"], "out_of_window")
        self.assertEqual(reasons["om_p2_edge_old"], "out_of_window")
        self.assertEqual(reasons["om_p3_no_time"], "unknown_time")
        self.assertEqual(reasons["om_p3_future"], "future_time")
        # 超窗 / 未来 / 缺时间条目内容不得进入 accepted 上下文。
        for m in accepted:
            self.assertNotIn("old", m["message_id"])
            self.assertNotIn("future", m["message_id"])


class RelevanceGateTest(unittest.TestCase):
    def setUp(self):
        self.window = ahw.build_window(CHAT_ID, days=3, now=NOW)
        self.context = {
            "chat_text": "drive.google.com 无法访问 NET::ERR_CERT_COMMON_NAME_INVALID",
            "ticket_title": "谷歌 drive 无法访问",
            "chat_id": CHAT_ID,
            "reporter": "牟佳怡",
        }

    def test_strong_feature_match_passes_relevance(self):
        msg = make_msg("om_rel", epoch=at(hours=1),
                       content="drive.google.com 证书告警 ERR_CERT_COMMON_NAME_INVALID")
        result = ahw.select_references([msg], self.window, context=self.context)
        self.assertEqual([m["message_id"] for m in result.accepted], ["om_rel"])

    def test_generic_mention_alone_does_not_pass(self):
        # 只命中泛化关键词 / 偶然提及同一个词，没有强特征，不得纳入。
        msg = make_msg("om_weak", epoch=at(hours=1), content="网速很慢，无线需要重启")
        result = ahw.select_references([msg], self.window, context=self.context)
        self.assertEqual(result.accepted, [])
        self.assertEqual(result.rejected[0]["reason"], "not_directly_relevant")

    def test_missing_context_is_conservative(self):
        msg = make_msg("om_nocxt", epoch=at(hours=1),
                       content="drive.google.com 证书告警")
        result = ahw.select_references([msg], self.window, context=None)
        self.assertEqual(result.accepted, [])
        self.assertEqual(result.rejected[0]["reason"], "not_directly_relevant")

    def test_capacity_overflow_degrades_oldest(self):
        msgs = [make_msg("om_%d" % i, epoch=at(hours=i + 1),
                         content="drive.google.com 证书告警")
                for i in range(4)]
        result = ahw.select_references(msgs, self.window, context=self.context, max_items=2)
        self.assertEqual(len(result.accepted), 2)
        reasons = {r["message_id"]: r["reason"] for r in result.rejected}
        self.assertEqual(reasons["om_3"], "capacity_overflow")

    def test_block_serializes_only_gated_items(self):
        msg = make_msg("om_rel", epoch=at(hours=1),
                       content="drive.google.com 证书告警", url="https://example/om_rel")
        result = ahw.select_references([msg], self.window, context=self.context)
        block = ahw.build_reference_block(result.accepted, self.window)
        self.assertIn(ahw._marker("om_rel"), block)
        self.assertIn("https://example/om_rel", block)
        self.assertIn("窗口内", block)


class SummaryAuditTest(unittest.TestCase):
    def setUp(self):
        self.window = ahw.build_window(CHAT_ID, days=3, now=NOW)
        self.context = {
            "chat_text": "drive.google.com 无法访问",
            "ticket_title": "谷歌 drive 无法访问",
            "chat_id": CHAT_ID,
            "reporter": "牟佳怡",
        }
        inside = make_msg("om_in_ref", epoch=at(hours=2),
                          content="drive.google.com 证书告警",
                          url="https://example/om_in_ref")
        old = make_msg("om_old_ref", epoch=at(days=6),
                       content="drive.google.com 旧告警",
                       url="https://example/om_old_ref")
        self.result = ahw.select_references(
            [inside, old], self.window, context=self.context)

    def test_query_endpoints_are_metadata_not_alerts(self):
        w = ahw.build_window(CHAT_ID, 3, now=NOW + 42)
        pool = ahw.ReferenceResult(window=w, rejected=[
            {'_epoch':w.start_epoch - 20, 'reason':'out_of_window'},
            {'_epoch':w.end_epoch - 20, 'reason':'not_directly_relevant'}])
        for clause in ('按提供的窗口，2026-11-22 12:00 之后、截至 2026-11-25 12:00',
                       '按本轮提供的窗口，2026-11-22 12:00 之后至 2026-11-25 12:00',
                       '查询范围：2026-11-22T04:00:42Z 至 2026-11-25T04:00:42Z',
                       '在 2026-11-22 12:00 ~ 2026-11-25 12:00 窗口内',
                       '**查询窗口**：`2026-11-22 12:00` 至 `2026-11-25 12:00`',
                       '从 2026-11-22 12:00 到 2026-11-25 12:00，未检索到相关告警',
                       '窗口起始时间：2026-11-22 12:00；查询窗口截止时间：2026-11-25 12:00',
                       '以 2026-11-25 12:00 为基准，告警参考群仅采用 2026-11-22 12:00 之后的消息'):
            with self.subTest(clause=clause):
                result = ahw.audit_summary('## 告警参考来源\n' + clause + '，未召回直接相关告警。', pool)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['approved'], [])

    def test_range_exception_only_applies_to_its_own_time_occurrences(self):
        w = self.window
        pool = ahw.ReferenceResult(window=w, rejected=[{'message_id':'om_bad', 'url':'https://example.invalid/bad',
            '_epoch':w.end_epoch, 'reason':'not_directly_relevant'}])
        prefix = '## 告警参考来源\n查询窗口：2026-11-22 12:00 至 2026-11-25 12:00，未召回；'
        for suffix, kinds in [('告警发生于 2026-11-25 12:00', {'alert_time'}),
                              ('证据 [alert-ref:om_bad]，裸 ID om_bad', {'alert_ref','message_id'}),
                              ('见 https://example.invalid/bad', {'alert_url'}),
                              ('另查 [alert-ref:om_unknown]', {'alert_ref'})]:
            with self.subTest(suffix=suffix):
                audit = ahw.audit_summary(prefix + suffix, pool)
                self.assertEqual({b['kind'] for b in audit['blocked']}, kinds)
        # 边界本身作为事件证据（不带范围标签），或标签后的范围不真实，均不豁免。
        for text in ('告警发生在 2026-11-22 12:00 至 2026-11-25 12:00',
                     '告警发生窗口：2026-11-22 12:00 至 2026-11-25 12:00',
                     '告警从 2026-11-22 12:00 到 2026-11-25 12:00，未召回其他告警',
                     '查询窗口：2026-11-22 12:00 至 2026-11-25 12:01',
                     '窗口内未召回；但告警发生于 2026-11-25 12:00'):
            self.assertFalse(ahw.audit_summary('## 告警参考来源\n'+text, pool)['ok'], text)

    def test_out_of_window_marker_rejected(self):
        summary = ("## 五、告警参考来源\n"
                   "已查阅 [alert-ref:om_in_ref]；另参考 [alert-ref:om_old_ref] 的旧结论。")
        audit = ahw.audit_summary(summary, self.result)
        approved = {a["cite"] for a in audit["approved"]}
        blocked = {b["cite"]: b["reason"] for b in audit["blocked"]}
        self.assertEqual(approved, {"om_in_ref"})
        self.assertEqual(blocked["om_old_ref"], "out_of_window")

    def test_unknown_alert_ref_rejected(self):
        audit = ahw.audit_summary("## 五、告警参考来源\n[alert-ref:om_unseen_ref]",
                                  self.result)
        self.assertEqual(audit["approved"], [])
        self.assertEqual(audit["blocked"][0]["reason"], "not_in_context")

    def test_ticket_own_times_and_ids_not_flagged(self):
        # 本单聊天自己的消息 ID 与时间不在告警池内，也不在告警段，不得误杀。
        summary = ("反馈摘要开头 2026-11-25 09:58，消息 om_pre_head_999\n"
                   "## 一、历史工单对齐\n"
                   "[2026-11-25 10:15] 牟佳怡: 反馈问题 om_ticket_own_001\n"
                   "## 五、告警参考来源\n"
                   "[alert-ref:om_in_ref] 窗内证书告警")
        audit = ahw.audit_summary(summary, self.result)
        blocked = {b["cite"] for b in audit["blocked"]}
        self.assertNotIn("om_pre_head_999", blocked)
        self.assertNotIn("om_ticket_own_001", blocked)
        self.assertNotIn("2026-11-25 10:15", blocked)
        self.assertNotIn("2026-11-25 09:58", blocked)
        self.assertIn("om_in_ref", {a["cite"] for a in audit["approved"]})

    def test_legal_alert_time_and_url_pass(self):
        in_epoch = at(hours=2)
        minute_wall = datetime.datetime.fromtimestamp(in_epoch, TZ).strftime("%Y-%m-%d %H:%M")
        summary = ("## 五、告警参考来源\n"
                   "[alert-ref:om_in_ref] %s 证书告警\n"
                   "告警链接：https://example/om_in_ref" % minute_wall)
        audit = ahw.audit_summary(summary, self.result)
        self.assertTrue(audit["ok"], audit["blocked"])
        kinds = {(a["cite"], a["kind"]) for a in audit["approved"]}
        self.assertIn(("om_in_ref", "alert_ref"), kinds)
        self.assertIn(("https://example/om_in_ref", "alert_url"), kinds)
        self.assertTrue(any(kind == "alert_time" for _, kind in kinds))

    def test_out_of_window_alert_link_rejected(self):
        summary = "## 五、告警参考来源\n告警链接：https://example/om_old_ref"
        audit = ahw.audit_summary(summary, self.result)
        blocked = {b["cite"]: b["reason"] for b in audit["blocked"]}
        self.assertEqual(blocked["https://example/om_old_ref"], "out_of_window")

    def test_citation_time_outside_accepted_is_rejected(self):
        old_wall = datetime.datetime.fromtimestamp(at(days=6), TZ).strftime("%Y-%m-%d %H:%M")
        summary = "## 五、告警参考来源\n告警时间 %s" % old_wall
        audit = ahw.audit_summary(summary, self.result)
        self.assertEqual(audit["approved"], [])
        self.assertEqual(audit["blocked"][0]["reason"], "out_of_window")

    def test_gate_cleaned_strips_blocked_refs(self):
        summary = ("## 五、告警参考来源\n"
                   "[alert-ref:om_in_ref] 窗内证书告警\n"
                   "[alert-ref:om_old_ref] 旧结论\n"
                   "告警链接：https://example/om_old_ref")
        gate = ahw.gate_summary(summary, self.result)
        self.assertFalse(gate["ok"])
        self.assertNotIn("om_old_ref", gate["cleaned"])
        self.assertNotIn("https://example/om_old_ref", gate["cleaned"])
        self.assertIn("om_in_ref", gate["cleaned"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
