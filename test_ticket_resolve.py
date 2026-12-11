#!/usr/bin/env python3
"""工单页 chat_id 定位分类离线回归。

覆盖：
  - 授权失效 / 加载失败 / 字段未就绪 三类故障都必须按失败重试，不得跳过；
  - 只有页面经确认的明确无会话标记（或告警）才可忽略，关闭/结束状态不自行推导无会话；
  - cdp_client.read_ticket 的故障分类与无会话返回。

不访问真实浏览器、不读取真实 profile 或凭证、不发送飞书消息。
"""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

import cdp_client as cdp
import read_oncall_chat as core
import watch_and_run as watch
from test_ticket_notify import card


class _FakeConn:
    """按脚本依次返回页面文本，不连接真实 CDP 浏览器。"""

    def __init__(self, texts):
        self._texts = list(texts)
        self.closed = False

    def call(self, method, params=None):
        return {}

    def ev(self, expr):
        if self._texts:
            self._last = self._texts.pop(0)
        return getattr(self, "_last", "")

    def close(self):
        self.closed = True


SUCCESS_BODY = ("值班号会话编号\noc_" + "a" * 32 +
                "\n转人工时间\n2026-11-24 11:00:00\n表单类型\nRequest")
CLOSED_BODY = ("Closure Type\nResolved\nconversation ended at\n"
               "2026-11-24 10:30:00\n表单类型\nRequest")
PARTIAL_BODY = "工单标题\n某个待处理问题\n表单类型\nRequest"
LOGIN_BODY = "Log In With QR Code\nScan this QR code with the Doubao/Feishu mobile app"
# 负向样本：关闭标签为空，下一行是 Form Type，不得被抓成 closure_type/closed
EMPTY_LABEL_BODY = "Closure Type\n\nForm Type\nService Ticket"
# 负向样本：开放排队单，无会话号、无结束时间
OPEN_QUEUE_BODY = "Form Type\nRequest\nRequester\nrequester-name\n工单标题\n排队中"
# 负向样本：旧会话结束时间仍在，但已有新一轮转人工和会话号，不得按无会话跳过
OLD_END_NEW_TRANSFER_BODY = ("conversation ended at\n2026-11-24 09:00:00\n"
                             "值班号会话编号\noc_" + "d" * 32 +
                             "\n转人工时间\n2026-11-24 11:00:00\n表单类型\nRequest")


class TicketInfoClassificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="glata-resolve-test-")
        core._ticket_cache = {}
        core._recent_ticket_failure.clear()
        self.save_patch = patch.object(core, "_save_ticket_cache")
        self.save_patch.start()
        self.log_patch = patch.object(core, "log")
        self.log_patch.start()

    def tearDown(self):
        self.save_patch.stop()
        self.log_patch.stop()
        core._ticket_cache = None
        core._recent_ticket_failure.clear()
        self.tmp.cleanup()

    def _meta(self, **over):
        meta = {"chat_id": None, "transfer_time": None, "session_end_time": None,
                "closure_type": None, "closed": False, "form_type": "Request"}
        meta.update(over)
        return meta

    def test_login_failure_is_retryable_not_skipped(self):
        with patch.object(cdp, "read_ticket",
                          side_effect=cdp.GlataLoginRequired("login help")):
            self.assertIsNone(core.ticket_info("52269457"))
        failure = core.ticket_failure("52269457")
        self.assertEqual(failure["reason"], core.TICKET_FAIL_LOGIN)
        self.assertNotIn("52269457", core._ticket_cache)

    def test_load_failure_is_retryable(self):
        with patch.object(cdp, "read_ticket",
                          side_effect=cdp.GlataPageUnavailable("no page")):
            self.assertIsNone(core.ticket_info("52285442"))
        self.assertEqual(core.ticket_failure("52285442")["reason"],
                         core.TICKET_FAIL_LOAD)

    def test_parse_failure_is_retryable(self):
        with patch.object(cdp, "read_ticket",
                          side_effect=cdp.GlataFieldsNotReady("fields missing")):
            self.assertIsNone(core.ticket_info("52285388"))
        self.assertEqual(core.ticket_failure("52285388")["reason"],
                         core.TICKET_FAIL_PARSE)

    def test_closed_meta_without_chat_id_is_not_no_session(self):
        # 关闭/结束但无会话号、又无明确标记：不能替代无会话结论，按解析未就绪重试
        meta = self._meta(closed=True, closure_type="Resolved",
                          session_end_time="2026-11-24 10:30:00")
        with patch.object(cdp, "read_ticket", return_value=meta):
            self.assertIsNone(core.ticket_info("52181547"))
        self.assertEqual(core.ticket_failure("52181547")["reason"],
                         core.TICKET_FAIL_PARSE)
        self.assertNotIn("52181547", core._ticket_cache)

    def test_explicit_no_session_marker_is_skipped(self):
        meta = self._meta(explicit_no_session=True)
        with patch.object(cdp, "read_ticket", return_value=meta):
            result = core.ticket_info("52181547")
        self.assertIsNotNone(result)
        self.assertTrue(result["no_session"])
        self.assertIsNone(result["chat_id"])
        self.assertIsNone(core.ticket_failure("52181547"))
        self.assertIn("52181547", core._ticket_cache)

    def test_alert_meta_is_skipped(self):
        meta = self._meta(form_type="Alert")
        with patch.object(cdp, "read_ticket", return_value=meta):
            result = core.ticket_info("52169626")
        self.assertTrue(result["alert_only"])
        self.assertIsNone(core.ticket_failure("52169626"))

    def test_success_meta_keeps_chat_id_and_clears_failure(self):
        core._recent_ticket_failure["52171547"] = {"reason": core.TICKET_FAIL_PARSE,
                                                   "detail": "stale"}
        meta = self._meta(chat_id="oc_" + "b" * 32,
                          transfer_time="2026-11-24 11:00:00")
        with patch.object(cdp, "read_ticket", return_value=meta):
            result = core.ticket_info("52171547")
        self.assertEqual(result["chat_id"], "oc_" + "b" * 32)
        self.assertIsNone(core.ticket_failure("52171547"))

    def test_loaded_page_without_session_and_not_closed_is_parse_failure(self):
        meta = self._meta()  # 已加载，但无会话编号也无结束状态
        with patch.object(cdp, "read_ticket", return_value=meta):
            self.assertIsNone(core.ticket_info("52245392"))
        self.assertEqual(core.ticket_failure("52245392")["reason"],
                         core.TICKET_FAIL_PARSE)


class WatchResolveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="glata-watch-test-")
        core._ticket_cache = {}
        core._recent_ticket_failure.clear()
        patches = [patch.object(watch, "save_state"), patch.object(watch, "log"),
                   patch.object(watch.core, "log")]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        self.addCleanup(self.tmp.cleanup)

    def _run(self, locate_return, state=None, jobs=None):
        state = state or {"seen": [], "pending": {}, "tasks": {}}
        jobs = jobs or {}
        with patch.object(watch, "fetch_cards", return_value=[card(1)]), \
             patch.object(watch, "locate_group", side_effect=lambda *a: locate_return), \
             patch.object(watch, "start_ai_job", return_value={"log_path": "x"}) as ai:
            watch.process_new(Mock(), None, SimpleNamespace(workers=3), state, jobs)
        # 测试多轮连续重试：回拨下次重试时间，模拟已到重试点
        for v in state["pending"].values():
            v["next_retry"] = 0
        return state, ai

    def _login_info(self, ticket="52269457"):
        return {"ticket_no": ticket, "ticket_fail_reason": core.TICKET_FAIL_LOGIN}

    def test_login_failure_goes_to_pending_retry_not_seen(self):
        state, ai = self._run((None, None, self._login_info(), "ticket_page_failed"))
        entry = state["pending"][card(1)["message_id"]]
        self.assertNotIn(card(1)["message_id"], state["seen"])
        # 登录失败不计入定位预算：retry 不增长，单独 auth_retry 计数
        self.assertEqual(entry["retry"], 0)
        self.assertEqual(entry["auth_retry"], 1)
        self.assertEqual(entry["fail_reason"], core.TICKET_FAIL_LOGIN)
        ai.assert_not_called()

    def test_login_failure_above_budget_cap_stays_pending(self):
        mid = card(1)["message_id"]
        state = {"seen": [], "tasks": {},
                 "pending": {mid: {"retry": watch.RETRY_MAX, "at": "2026-11-24 11:31",
                                   "next_retry": 0, "fail_reason": core.TICKET_FAIL_LOGIN}}}
        state, ai = self._run((None, None, self._login_info(), "ticket_page_failed"), state)
        # 即使旧 retry 已达上限，登录失败也不 giveup、不入 seen
        self.assertNotIn(mid, state["seen"])
        self.assertEqual(state["pending"][mid]["retry"], watch.RETRY_MAX)
        self.assertEqual(state["pending"][mid]["auth_retry"], 1)
        ai.assert_not_called()

    def test_login_failure_many_rounds_never_giveup(self):
        state = {"seen": [], "pending": {}, "tasks": {}}
        for _ in range(watch.RETRY_MAX + 3):
            state, ai = self._run(
                (None, None, self._login_info(), "ticket_page_failed"), state)
        mid = card(1)["message_id"]
        self.assertNotIn(mid, state["seen"])
        self.assertEqual(state["pending"][mid]["auth_retry"], watch.RETRY_MAX + 3)
        self.assertEqual(state["pending"][mid]["retry"], 0)
        ai.assert_not_called()

    def test_recovery_after_login_failure_resumes_and_starts_ai(self):
        state = {"seen": [], "pending": {}, "tasks": {}}
        state, _ = self._run((None, None, self._login_info(), "ticket_page_failed"), state)
        mid = card(1)["message_id"]
        self.assertEqual(state["pending"][mid]["auth_retry"], 1)
        success_info = {"ticket_no": "52269457", "transfer_time": "2026-11-24 11:35:00"}
        state, ai = self._run(
            ({"chat_id": "oc_" + "c" * 32}, None, success_info, "ticket_page"), state)
        self.assertNotIn(mid, state["seen"])
        # 成功后转入后台分析：pending 条目变为 running 态，不再停留为登录失败
        self.assertEqual(state["pending"][mid]["state"], "running")
        self.assertNotIn("auth_retry", state["pending"][mid])
        ai.assert_called_once()

    def test_parse_failure_still_consumes_budget_and_giveups(self):
        state = {"seen": [], "pending": {}, "tasks": {}}
        info = {"ticket_no": "52245392", "ticket_fail_reason": core.TICKET_FAIL_PARSE}
        for _ in range(watch.RETRY_MAX):
            state, ai = self._run((None, None, info, "ticket_page_failed"), state)
        mid = card(1)["message_id"]
        self.assertIn(mid, state["seen"])
        self.assertEqual(state["pending"], {})
        ai.assert_not_called()

    def test_login_then_parse_transition_drops_auth_counter(self):
        state = {"seen": [], "pending": {}, "tasks": {}}
        state, _ = self._run((None, None, self._login_info(), "ticket_page_failed"), state)
        mid = card(1)["message_id"]
        info = {"ticket_no": "52269457", "ticket_fail_reason": core.TICKET_FAIL_PARSE}
        state, _ = self._run((None, None, info, "ticket_page_failed"), state)
        entry = state["pending"][mid]
        self.assertEqual(entry["retry"], 1)
        self.assertNotIn("auth_retry", entry)
        self.assertEqual(entry["fail_reason"], core.TICKET_FAIL_PARSE)

    def test_explicit_no_session_is_marked_seen_without_retry(self):
        info = {"ticket_no": "52181547", "explicit_no_session": True}
        state, ai = self._run((None, None, info, "resolved_no_session"))
        self.assertIn(card(1)["message_id"], state["seen"])
        self.assertEqual(state["pending"], {})
        ai.assert_not_called()

    def test_alert_ticket_is_marked_seen_without_retry(self):
        info = {"ticket_no": "52169626", "alert_only": True}
        state, ai = self._run((None, None, info, "alert_ticket"))
        self.assertIn(card(1)["message_id"], state["seen"])
        self.assertEqual(state["pending"], {})
        ai.assert_not_called()

    def test_locate_group_attaches_login_reason_on_failure(self):
        core._recent_ticket_failure["52269457"] = {"reason": core.TICKET_FAIL_LOGIN,
                                                   "detail": "login help"}
        with patch.object(core, "ticket_info", return_value=None):
            group, _, info, reason = watch.locate_group(Mock(), card(1, ticket="52269457"), None)
        self.assertIsNone(group)
        self.assertEqual(reason, "ticket_page_failed")
        self.assertEqual(info["ticket_fail_reason"], core.TICKET_FAIL_LOGIN)


class TsEscalationTests(unittest.TestCase):
    no = '51234567'
    body = '工单编号\nIT-51234567\n表单类型\nIncident\n工单来源\n本地服务台\n创建方式\n手动'

    def read(self, details, evidence):
        conn = _FakeConn(details)
        with patch.object(cdp, 'ensure_chrome', return_value=True), \
                patch.object(cdp, '_pick_page', return_value={'webSocketDebuggerUrl':'ws://fixture'}), \
                patch.object(cdp, '_Conn', return_value=conn), \
                patch.object(cdp, '_ts_probe', side_effect=evidence) as probe:
            return cdp.read_ticket(self.no, timeout=0.08, poll=0.001), [x.args[2] for x in probe.call_args_list]

    def test_confirmed_transfer_rechecks_same_detail(self):
        meta, calls = self.read([self.body], [{'opened':True}, {'match':True}, None, {'eligible':True}])
        self.assertEqual(calls, ['inspect','read','restore','verify-detail'])
        self.assertTrue(meta['no_session']); self.assertEqual(meta['no_session_reason'], 'ts_escalation')

    def test_partial_stale_and_wrong_form_never_skip(self):
        for text in (self.body.replace('51234567','12345678'), self.body.replace('本地服务台','值班号'),
                     self.body.replace('Incident','Request'), LOGIN_BODY, ''):
            with self.subTest(text=text), self.assertRaises((cdp.GlataLoginRequired,cdp.GlataFieldsNotReady,cdp.GlataPageUnavailable)):
                self.read([text], [])

    def test_positive_session_takes_priority(self):
        meta, calls = self.read([self.body, self.body + '\n' + SUCCESS_BODY], [])
        self.assertTrue(meta['chat_id']); self.assertFalse(calls); self.assertNotIn('no_session', meta)

    def test_no_evidence_remains_retryable(self):
        with self.assertRaises(cdp.GlataFieldsNotReady):
            self.read([self.body], lambda conn,num,action: {'opened':True} if action=='inspect' else {'match':False})

    def test_watcher_skips_without_ai_or_chat_and_preserves_other_pending(self):
        source = card(1, ticket=self.no); mid = source['message_id']
        state = {'seen':[], 'pending':{mid:{'next_retry':0,'retry':3}, 'other':{'next_retry':0,'retry':1}}, 'tasks':{}}
        meta = {'ticket_no':self.no, 'form_type':'Incident', 'explicit_no_session':True,
                'no_session':True, 'no_session_reason':'ts_escalation'}
        with patch.object(core,'_load_ticket_cache',return_value={}), patch.object(core,'_save_ticket_cache') as save_cache, \
                patch.object(cdp,'read_ticket',return_value=meta), patch.object(watch,'fetch_cards',return_value=[source]), \
                patch.object(core,'fetch_chat_messages') as chat, patch.object(watch,'start_ai_job') as ai, \
                patch.object(watch,'save_state'), patch.object(watch,'log') as log, patch.object(core,'log'):
            watch.process_new(Mock(),None,SimpleNamespace(workers=3),state,{})
            self.assertIn(mid,state['seen']); self.assertEqual(set(state['pending']),{'other'})
            self.assertTrue(any('TS 升级' in c.args[0] for c in log.call_args_list))
            ai.assert_not_called(); chat.assert_not_called(); save_cache.assert_not_called()

    def test_actual_dom_predicate_and_counterexamples(self):
        # Run the production JS on a privacy-free representation of the observed Glata field/record rows.
        import json, shutil, subprocess
        node = shutil.which('node')
        if not node: self.skipTest('Node.js unavailable for DOM fixture')
        js = r'''
const flags=JSON.parse(process.argv[1]);
const text=s=>({textContent:s,nodeName:'#text',nodeType:3});
const el=(s,tag='DIV')=>({textContent:s,tagName:tag,nodeName:tag,nodeType:1});
const p=s=>el(s,'P'); const svg=el('','svg');
const row=(k,v)=>({children:[el(k),el(v)]});
const actor=(n,v)=>({...el(n),children:[],parentElement:row(n,v)});
const base=[row('工单编号',flags.other?'IT-12345678':'IT-51234567'),row('表单类型','Incident'),
            row('工单来源',flags.source||'本地服务台'),row('创建方式',flags.method||'手动')];
const d={textContent:'创建时间 更新时间 '+(flags.extra||''),querySelectorAll:q=>q==='div'?
 [actor('报告人','甲'),actor('创建人',flags.different?'乙':'甲')]:base};
const dep={childNodes:[text(flags.wrongField?'操作内容：工单描述（':'操作内容：报告人部门（'),svg,text((flags.dept||'IT-EMEA-Technical Services')+'）')]};
const transfer={childNodes:[text('操作内容：更改经办人（'),...(flags.first?[]:[el('一')]),svg,el('二'),text('）')]};
const events=[{children:[p('操作：设置字段值'),dep]},{children:[p(flags.noTransfer?'操作：创建群组':'操作：转单'),transfer]}];
const h={innerText:'共 '+(flags.partial?17:2)+' 条',querySelectorAll:()=>events};
let selected='操作记录';
const tabs=['工单明细','操作记录'].map(n=>({...el(n),getAttribute:key=>key==='aria-controls'?n:String(selected===n),click:()=>{selected=n;}}));
const document={querySelectorAll:()=>tabs,getElementById:n=>n==='工单明细'?d:h};
const location={pathname:'/ens/engineer/serviceTicket/detail/51234567'};
'''
        code = js+'\nconsole.log(JSON.stringify('+cdp._TS_PROBE_JS % ('"51234567"','"read"')+'));'
        for opts, expected in [({}, True), ({'dept':'IT-Other'},False), ({'wrongField':True},False),
                               ({'partial':True},False), ({'first':True},False), ({'noTransfer':True},False),
                               ({'extra':'值班号会话编号'},False), ({'extra':'转人工时间'},False),
                               ({'other':True},False), ({'source':'值班号'},False), ({'method':'自动'},False),
                               ({'different':True},False)]:
            with self.subTest(opts=opts):
                raw=subprocess.check_output([node,'-e',code,json.dumps(opts)],text=True)
                self.assertIs((json.loads(raw) or {}).get('match',False),expected)


class HelpdeskServiceStartTests(unittest.TestCase):
    def test_invalid_service_start_fails_closed(self):
        fields={'ticket_id':'IT-12345678','chat_id':'oc_'+'a'*32}
        for value in (None, '--', '2025-02-30 12:00:00', '2099-01-01 00:00:00', '12:00:00'):
            conn=Mock(); conn.ev.return_value={'desk':'123','service':value}
            self.assertIsNone(cdp._helpdesk_start(conn,'12345678',fields))
        self.assertIsNone(cdp._helpdesk_start(Mock(),'00000001',fields))

    def test_read_binds_verified_start_without_inventing_transfer(self):
        n='52269457'; chat='oc_'+'a'*32
        body='工单编号\nIT-'+n+'\n值班号会话编号\n'+chat+'\n表单类型\nService Request\n工单来源\nLark值班号\n服务开始时间\n2026-01-02\n10:01:00'
        class Conn(_FakeConn):
            def ev(self,expr):
                if expr=='document.body.innerText': return body
                if expr == cdp._HELPDESK_START_JS % ('"'+n+'"', '"'+chat+'"'):
                    return {'desk':'123','service':'2026-01-02 10:01:00'}
                raise AssertionError('不应打开聊天或读取欢迎卡')
        with patch.object(cdp,'ensure_chrome',return_value=True),patch.object(cdp,'_pick_page',return_value={'webSocketDebuggerUrl':'fixture'}),patch.object(cdp,'_Conn',return_value=Conn([])):
            meta=cdp.read_ticket(n,timeout=.1,poll=.001)
        self.assertIsNone(meta['transfer_time']); self.assertEqual(meta['start_source'],'service_start')
        self.assertEqual(core.round_since(meta),'2026-01-02T10:01:00+08:00')
        self.assertEqual(core.round_since({'transfer_time':'2026-01-02 10:01:00'}),'2026-01-02T09:59:30+08:00')

    def test_service_start_needs_no_welcome_and_keeps_second_precision(self):
        chat='oc_'+'a'*32; start='2026-01-02T14:10:34+08:00'
        def row(i,at,w=False):
            return dict(message_position=i,message_id='om_fixture'+str(i),chat_id=chat,create_time='2026-01-02 '+at,
                        sender={'sender_type':'app' if w else 'user'},msg_type='interactive' if w else 'text',
                        content='<card title="欢迎来到 IT 值班号 🙌">' if w else 'test')
        before,edge,later,welcome,other = row(1,'14:10:33'),row(2,'14:10:34'),row(3,'14:11:12'),row(4,'15:00:00',True),row(5,'15:01:00')
        runner=Mock();runner.call.side_effect=[{'data':{'messages':[before,edge],'has_more':True,'page_token':'next'}},
                                                 {'data':{'messages':[later,welcome,other],'has_more':False}}]
        self.assertEqual(core.fetch_service_messages(runner,chat,start),[later,edge])
        for call in runner.call.call_args_list:
            args=call.args[0];self.assertEqual(args[args.index('--start')+1],start);self.assertEqual(args[args.index('--order')+1],'asc')
        runner.call.side_effect=None;runner.call.return_value={'data':{'messages':[dict(edge,chat_id='elsewhere')],'has_more':False}}
        with self.assertRaises(RuntimeError):core.fetch_service_messages(runner,chat,start)

    def test_refresh_preserves_old_helpdesk_round_for_same_desk_only(self):
        chat='oc_'+'a'*32; n='12345678';old=dict(ticket_no=n,chat_id=chat,closed=False,transfer_time=None,
                         start_source='ticket_chat_welcome',session_start_time='2026-01-02 14:07:58',helpdesk_ticket='123')
        for desk,expected in [('123','ticket_chat_welcome'),('124','service_start')]:
            fresh=dict(old,start_source='service_start',session_start_time='2026-01-02 14:10:34',helpdesk_ticket=desk)
            with patch.object(core,'_load_ticket_cache',return_value={n:old.copy()}),patch.object(core,'_save_ticket_cache'),patch.object(core,'log'),patch.object(cdp,'read_ticket',return_value=fresh):
                self.assertEqual(core.ticket_info(n,force=True)['start_source'],expected)

    def test_actual_messages_cut_at_next_welcome_even_in_reverse_order(self):
        def row(pos,when,card=False):
            return dict(message_position=pos,chat_id='group',create_time=when,sender={'sender_type':'app' if card else 'user'},msg_type='interactive' if card else 'text',content='<card title="欢迎来到 IT 值班号 🙌">' if card else 'data')
        a=row(1,'2026-01-02 09:59',True); b=row(2,'2026-01-02 10:03'); c=row(3,'2026-01-02 10:05',True); d=row(4,'2026-01-02 10:06'); since='2026-01-02T09:59:59+08:00'
        self.assertEqual(core.bound_welcome_messages([d,c,b,a],'group',since),[b,a])
        for rows in ([b], [dict(a,sender={'sender_type':'user'}),b], [a,dict(b,chat_id='other')], [a,dict(c,create_time=a['create_time'])], [dict(a,message_position=None)]):
            with self.assertRaises(RuntimeError):core.bound_welcome_messages(rows,'group',since)


class ReadTicketClassificationTests(unittest.TestCase):
    def _read(self, texts, timeout=1.0, poll=0.01):
        with patch.object(cdp, "ensure_chrome", return_value=True), \
             patch.object(cdp, "_pick_page", return_value={"webSocketDebuggerUrl": "ws://x"}), \
             patch.object(cdp, "_open_page"), \
             patch.object(cdp.time, "sleep"), \
             patch.object(cdp, "_Conn", lambda ws: _FakeConn(texts)):
            return cdp.read_ticket("52269457", timeout=timeout, poll=poll)

    def test_login_page_raises_login_required(self):
        with self.assertRaises(cdp.GlataLoginRequired):
            self._read([LOGIN_BODY] * 5)

    def test_feishu_consent_is_auth_failure_not_fields_not_ready(self):
        url = 'https://accounts.feishu.cn/open-apis/authen/v1/index'
        body = 'Requests permissions from the following account\nPreviously granted permissions\nAuthorize'
        with self.assertRaisesRegex(cdp.GlataLoginRequired, 'Authorize'):
            self._read([body, url, 'Feishu Authorization'] * 3)

    def test_closed_page_without_chat_id_is_fields_not_ready(self):
        # 关闭但无会话号、无明确标记：不能判无会话，按字段未就绪重试
        with self.assertRaises(cdp.GlataFieldsNotReady):
            self._read([CLOSED_BODY], timeout=0.05, poll=0.01)

    def test_empty_closure_label_not_parsed_as_closed(self):
        f = cdp.parse_fields(EMPTY_LABEL_BODY)
        self.assertIsNone(f["closure_type"])
        self.assertFalse(f["closed"])
        self.assertEqual(f["form_type"], "Service Ticket")

    def test_open_queue_without_session_is_fields_not_ready(self):
        with self.assertRaises(cdp.GlataFieldsNotReady):
            self._read([OPEN_QUEUE_BODY], timeout=0.05, poll=0.01)

    def test_old_end_with_new_transfer_keeps_chat_id(self):
        meta = self._read([OLD_END_NEW_TRANSFER_BODY])
        self.assertEqual(meta["chat_id"], "oc_" + "d" * 32)
        self.assertEqual(meta["transfer_time"], "2026-11-24 11:00:00")
        self.assertNotIn("no_session", meta)

    def test_empty_body_timeout_is_load_failure(self):
        with self.assertRaises(cdp.GlataPageUnavailable):
            self._read([""], timeout=0.05, poll=0.01)

    def test_partial_body_timeout_is_parse_failure(self):
        with self.assertRaises(cdp.GlataFieldsNotReady):
            self._read([PARTIAL_BODY], timeout=0.05, poll=0.01)

    def test_success_body_returns_chat_id(self):
        meta = self._read([SUCCESS_BODY])
        self.assertEqual(meta["chat_id"], "oc_" + "a" * 32)
        self.assertEqual(meta["transfer_time"], "2026-11-24 11:00:00")


if __name__ == "__main__":
    unittest.main(verbosity=2)
