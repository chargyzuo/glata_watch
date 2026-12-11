"""主循环离线回归：新装基线、后续处理、并发与失败收集。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import watch_and_run as watch
import read_oncall_chat as core
from test_ticket_notify import card


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='glata-workflow-test-')
        self.root = Path(self.tmp.name)
        self.identity = patch.multiple(core, TARGET_USER_ID='ou_fixture', TARGET_USER_IDS={'ou_fixture'},
                                       TARGET_USER_NAME='测试本人')
        self.identity.start()

    def tearDown(self):
        self.identity.stop();self.tmp.cleanup()

    def test_new_install_baseline_before_save_then_resume(self):
        path = self.root / 'state.json'
        flags = []
        def process(*args, **kwargs):
            flags.append(kwargs['baseline_only'])
            return None
        with patch.object(watch, 'STATE_PATH', str(path)),patch.object(watch.core, 'ONCALL_DIR', str(self.root)),\
             patch.object(watch, 'acquire_single_instance'),patch.object(watch.core, 'LarkRunner'),\
             patch.object(watch, 'log'),patch.object(watch, 'process_new', side_effect=process),\
             patch.object(sys, 'argv', ['watch_and_run.py','--once']):
            watch.main()
            self.assertTrue(path.exists())
            watch.main()
        self.assertEqual(flags, [True, False])

    def test_baseline_registers_existing_without_page_or_ai(self):
        state = {'seen':[], 'pending':{}}
        with patch.object(watch,'fetch_cards',return_value=[card(1)]),patch.object(watch,'save_state'),\
             patch.object(watch,'log'),patch.object(watch,'locate_group') as page,patch.object(watch,'start_ai_job') as ai:
            watch.process_new(Mock(),None,SimpleNamespace(workers=3),state,{},baseline_only=True)
        page.assert_not_called();ai.assert_not_called()
        self.assertIn(card(1)['message_id'],state['seen'])

    def test_two_tickets_start_concurrently_without_wait(self):
        state={'seen':[], 'pending':{}};jobs={}
        def locate(runner,c,cache):
            return {'chat_id':'oc_fixture'+c['message_position']},None,{'transfer_time':'2026-11-15 10:00:00'},'ticket_page'
        with patch.object(watch,'fetch_cards',return_value=[card(1),card(2)]),\
             patch.object(watch,'locate_group',side_effect=locate),patch.object(watch,'save_state'),\
             patch.object(watch,'log'),patch.object(watch,'start_ai_job',return_value={'log_path':'synthetic.log'}) as ai:
            watch.process_new(Mock(),None,SimpleNamespace(workers=3),state,jobs)
        self.assertEqual(ai.call_count,2);self.assertEqual(len(jobs),2)
        self.assertTrue(all(entry['state']=='running' for entry in state['pending'].values()))

    def test_failed_ai_not_marked_success_and_is_retryable(self):
        p=Mock();p.poll.return_value=7
        jobs={'om_fixture':{'p':p,'fh':Mock(),'chat_id':'oc_fixture','started':0,'forced':False,'log_path':'fixture.log'}}
        state={'seen':[], 'pending':{'om_fixture':{'retry':0}}}
        with patch.object(watch,'log'),patch.object(watch,'save_state'),patch.object(watch.time,'time',return_value=100):
            watch.collect_jobs(jobs,state,SimpleNamespace(timeout=300))
        self.assertEqual(jobs,{})
        self.assertNotIn('om_fixture',state['seen'])
        self.assertEqual(state['pending']['om_fixture']['next_retry'],220)

    def test_old_cards_recovered_even_if_latest_page_unavailable(self):
        a = dict(card(1), chat_id='oc_glata_fixture'); mid = a['message_id']
        b = dict(card(2), chat_id='oc_wrong'); c = dict(card(3), chat_id='oc_glata_fixture', deleted=True)
        state = {'seen': [], 'pending': {x['message_id']: {'retry': 2} for x in (a, b, c)}}
        runner, notifier = Mock(), Mock()
        runner.call.return_value = {'data': {'messages': [a, b, c, dict(card(4), chat_id='oc_glata_fixture')]}}
        with patch.object(core, 'CHAT_ID', 'oc_glata_fixture'), patch.object(core, 'ONCALL_DIR', str(self.root)), \
             patch.object(watch, 'fetch_cards', side_effect=RuntimeError('synthetic read error')), \
             patch.object(watch, 'save_state'), patch.object(watch, 'log'), \
             patch.object(core, 'ticket_info', return_value={'chat_id': 'oc_fixture', 'transfer_time': '2026-11-15 10:00:00'}) as page, \
             patch.object(watch, 'start_ai_job', return_value={'log_path': 'fixture.log'}) as start:
            watch.process_new(runner, None, SimpleNamespace(workers=3), state, {}, notifier=notifier)
        page.assert_called_once_with('51234567', force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs['ticket']['ticket_no'], '51234567')
        self.assertEqual(state['pending'][mid]['state'], 'running')
        self.assertEqual(state['seen'], [])
        for x in (b, c):
            self.assertEqual(state['pending'][x['message_id']]['retry'], 2)
            self.assertGreater(state['pending'][x['message_id']]['next_retry'], 0)
        self.assertEqual(notifier.mock_calls, [])
        self.assertEqual(runner.call.call_args.kwargs['timeout'], 25)

    def test_receipt_is_reused_without_worker_and_corrupt_receipt_is_not(self):
        import ai_task_guard as guard
        c = card(1); mid = c['message_id']; at = '2026-11-15 10:00:00'
        key = guard.task_key('51234567', at)
        p = self.root / (key + '_summary.md')
        p.write_text('synthetic report')
        guard.record_completed(self.root, key, p)
        with patch.object(watch, 'fetch_cards', return_value=[c]), patch.object(watch, 'save_state'), \
             patch.object(watch, 'log'), patch.object(core, 'ONCALL_DIR', str(self.root)), \
             patch.object(watch, 'locate_group', return_value=({'chat_id': 'oc_fixture'}, None,
                 {'ticket_no': '51234567', 'transfer_time': at}, 'ticket_page')), \
             patch.object(watch, 'start_ai_job') as start:
            for valid in (True, False):
                if not valid:
                    p.write_text('modified')
                state = {'seen': [], 'pending': {mid: {'retry': 2}}}
                watch.process_new(Mock(), None, SimpleNamespace(workers=3), state, {})
                if valid:
                    self.assertEqual(state['tasks'][key]['status'], 'done')
                    self.assertNotIn(mid, state['pending'])
                else:
                    self.assertEqual(state['seen'], [])
                    self.assertEqual(state['pending'][mid]['fail_reason'], 'report_state_invalid')
            start.assert_not_called()

    def test_unreadable_group_is_pending_and_does_not_consume_budget(self):
        mid, key = 'om_fixture', 'ai_fixture'
        state = {'seen': [], 'pending': {mid: {'retry': 2, 'state': 'running', 'task_key': key}},
                 'tasks': {key: {'owner': mid, 'status': 'running'}}}
        jobs = {mid: {'p': Mock(poll=lambda: 8), 'fh': Mock(), 'chat_id': 'oc_fixture',
                      'task_key': key, 'started': 0, 'forced': False}}
        with patch.object(watch, 'save_state'), patch.object(watch, 'log'), patch.object(watch.time, 'time', return_value=100):
            watch.collect_jobs(jobs, state, SimpleNamespace(timeout=300))
        self.assertEqual(state['seen'], [])
        self.assertEqual(state['tasks'][key]['status'], 'retry')
        self.assertEqual(state['pending'][mid]['retry'], 2)
        self.assertEqual(state['pending'][mid]['fail_reason'], 'group_unreadable')
        self.assertEqual(state['pending'][mid]['next_retry'], 100 + watch.RETRY_GAP)

    def test_guard_stops_only_overdue_process_group(self):
        overdue = Mock(pid=111); overdue.poll.side_effect = [None, -9]
        active = Mock(pid=222); active.poll.return_value = None
        job = lambda proc, at: {'p': proc, 'fh': Mock(), 'chat_id': 'oc_fixture',
                                'started': at, 'forced': False, 'log_path': 'fixture.log'}
        jobs = {'om_overdue': job(overdue, 0), 'om_active': job(active, 500)}
        state = {'seen': [], 'pending': {m: {'retry': 0} for m in jobs}}
        with patch.object(watch, 'save_state'), patch.object(watch, 'log'), \
             patch.object(watch.time, 'time', return_value=501), patch.object(watch.os, 'killpg') as stop:
            watch.collect_jobs(jobs, state, SimpleNamespace(timeout=300))
        stop.assert_called_once_with(111, watch.signal.SIGKILL)
        self.assertEqual(set(jobs), {'om_active'})
        self.assertEqual(state['pending']['om_overdue']['retry'], 1)

    def test_monitor_worker_does_not_prompt_with_empty_conversation(self):
        import oncall_ai_summary as ai
        args = SimpleNamespace(since='2026-11-15T10:00:00+08:00', page_size=50, ticket_context_stdin=True)
        with patch.object(core, 'fetch_chat_messages', return_value=[]), patch.object(core, 'log'), \
             patch.object(ai, 'run_doubao') as run:
            rc = ai.analyze(args, 0, Mock(), 'oc_fixture', 'fixture', 'fixture', {'ticket_no': '51234567'})
        self.assertEqual(rc, 14)
        run.assert_not_called()

    def test_worker_uses_exact_service_start_without_welcome_or_cached_history(self):
        import oncall_ai_summary as ai
        ticket={'ticket_no':'12345678','start_source':'service_start','session_start_time':'2026-01-02 14:10:34'}
        start='2026-01-02T14:10:34+08:00'
        args=SimpleNamespace(since=start,page_size=50,no_session=False,no_ocr=True,limit=0,dry_run=True)
        runner=Mock()
        chat='oc_'+'a'*32
        messages=[{'create_time':'2026-01-02 14:10:35','content':'本轮第一条消息'}]
        with patch.object(core,'fetch_service_messages',return_value=messages) as read, \
             patch.object(core,'fetch_chat_messages') as unbounded, patch.object(core,'find_session_start') as welcome, \
             patch.object(ai,'history_mod',None), patch.object(core,'log'):
            output=ai._collect_input(args,runner,chat,'fixture',ticket,start,self.root/'unused.txt')
            self.assertIn(messages[0]['content'],output[0]); self.assertEqual(output[2],1)
            self.assertEqual(ai._collect_input(args,runner,chat,'fixture',ticket,'2026-01-02T14:10:00+08:00',self.root/'unused.txt'),14)
            read.assert_called_once_with(runner,chat,start,page_size=50)
            unbounded.assert_not_called(); welcome.assert_not_called()

    def test_worker_gets_ticket_context_from_stdin_not_command_line(self):
        import oncall_ai_summary as ai
        from io import StringIO
        ticket = {'ticket_no': '51234567', 'ticket_title': '内部样例 "标题"', 'reporter_name': '测试人',
                  'not_needed': 'private field'}
        args = SimpleNamespace(limit=None, no_ocr=False, no_session=False, model='Synthetic Model', timeout=1)
        runner = Mock()
        def launch(cmd, **kw):
            self.assertIn('--ticket-context-stdin', cmd)
            self.assertNotIn(ticket['ticket_title'], ' '.join(cmd))
            with patch.object(sys, 'stdin', StringIO(kw['stdin'].read())):
                parsed = ai.resolve_target(SimpleNamespace(chat_id='oc_fixture', ticket_context_stdin=True), runner)
            self.assertEqual(parsed[3], {k: v for k, v in ticket.items() if k != 'not_needed'})
            return Mock()
        with patch.object(watch, 'LOG_DIR', str(self.root)), patch.object(watch.subprocess, 'Popen', side_effect=launch):
            job = watch.start_ai_job('oc_fixture', args, ticket=ticket)
            job['fh'].close()
        runner.call.assert_not_called()


if __name__ == '__main__':unittest.main()
