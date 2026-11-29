#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""历史工单召回回归：同一问题必须召回，泛化词不得误召回。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("GLATA_WATCH_BASE", os.path.dirname(os.path.abspath(__file__)))
import ticket_history as th  # noqa: E402

CHAT = """[2026-11-23 17:47] 牟佳怡: 我的谷歌drive不可访问 ［图中文字］您的连接不是私密连接 NET::ERR_CERT_COMMON_NAME_INVALID drive.google.com 因为此网站使用了 HSTS
[2026-11-23 17:49] 牟佳怡: ［图中文字］没有 高级 重新加载
[2026-11-23 17:52] 牟佳怡: 无痕也不太行
[2026-11-23 17:56] 冯艺荣: 我访问显示的也是一样的报错
"""

TICKET = {
    "ticket_no": "52171547",
    "ticket_title": "谷歌drive无法访问",
    "reporter_name": "牟佳怡",
    "location": "中国大陆-北京-北京大钟寺广场 4号楼",
}


class HistoryRecallTest(unittest.TestCase):
    def setUp(self):
        if not os.path.exists(th.MESSAGES_PATH):
            self.skipTest("缺少 glata_messages.jsonl，跳过本地数据回归")

    def test_same_problem_ticket_is_recalled(self):
        cands = th.recall(CHAT, ticket=TICKET, chat_id="oc_d09230607f468a037dc7a10891a0e6a1")
        if "51645705" not in th.parse_cards():
            self.skipTest("本地卡片里没有 IT-51645705")
        self.assertTrue(cands, "应召回至少一条历史工单")
        self.assertEqual(cands[0]["ticket_no"], "IT-51645705")
        self.assertIn("错误码", "；".join(cands[0]["hits"]))
        self.assertLessEqual(len(cands), th.MAX_CANDIDATES)

    def test_generic_keywords_do_not_match_alone(self):
        # 只有泛化关键词、没有错误码/证书/域名/同群/同报告人的工单不应入选
        cands = th.recall("网速很慢，无线有问题需要重启", ticket={"ticket_no": "99999999",
                                                        "ticket_title": "网速很慢"},
                          chat_id=None)
        for c in cands:
            self.assertTrue(any(k in "；".join(c["hits"]) for k in ("错误码", "证书 CN", "域名", "同一值班号群", "同一报告人")),
                            "弱特征候选不应入选: %s" % c["ticket_no"])

    def test_domain_filter_drops_common_suffix(self):
        feat = th.extract_features("访问 applink.larkoffice.com 和 drive.google.com")
        self.assertNotIn("applink.larkoffice.com", feat["domains"])
        self.assertIn("drive.google.com", feat["domains"])

    def test_block_is_marked_as_reference_only(self):
        block = th.build_block(CHAT, ticket=TICKET, chat_id=None)
        if block.startswith("（"):
            self.skipTest("本地无候选，跳过措辞校验")
        self.assertIn("serviceTicket/detail/", block)
        self.assertIn("历史分析", block)


if __name__ == "__main__":
    unittest.main(verbosity=2)
