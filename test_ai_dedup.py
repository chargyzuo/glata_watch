"""同工单去重、进程锁、完成凭据和会话保存回归；仅合成数据，无真实CLI/电话。"""
from contextlib import ExitStack, redirect_stdout
import io
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock
import ai_task_guard as guard
import oncall_ai_summary as ai
import prompt_builder as pb
import read_oncall_chat as core
import watch_and_run as watch
from test_ticket_notify import card

ROOT = Path(__file__).resolve().parent


class DedupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='glata-ai-dedup-')
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def process(self, batches, meta, state=None, jobs=None):
        state = state if state is not None else {'seen':[], 'pending':{}}
        jobs = jobs if jobs is not None else {}
        with patch.object(watch,'fetch_cards',side_effect=batches),patch.object(watch,'locate_group',side_effect=meta),\
             patch.object(watch,'save_state'),patch.object(watch,'log'),\
             patch.object(watch,'start_ai_job',side_effect=lambda *a,**kw:{'log_path':'fixture.log'}) as start:
            for _ in batches:
                watch.process_new(Mock(),None,SimpleNamespace(workers=3),state,jobs)
            return start.call_count, state, jobs

    def locate(self, runner, c, cache):
        return ({'chat_id':'oc_fixture'}, None,
                {'ticket_no':'51234567','transfer_time':'2026-11-20 15:04:31'}, 'ticket_page')

    def test_same_ticket_different_messages_same_batch_once(self):
        calls,state,jobs=self.process([[card(1),card(2)]],self.locate)
        self.assertEqual(calls,1);self.assertEqual(len(jobs),1)
        self.assertEqual(len(state['seen']),1)

    def test_duplicate_across_rounds_once(self):
        calls,state,jobs=self.process([[card(1)],[card(2)]],self.locate)
        self.assertEqual(calls,1);self.assertEqual(len(jobs),1)

    def test_completed_task_after_restart_ignores_new_message(self):
        key=guard.task_key('51234567','2026-11-20 15:04:31')
        state={'seen':[], 'pending':{}, 'tasks':{key:{'owner':'om_old','status':'done'}}}
        calls,state,jobs=self.process([[card(2)]],self.locate,state)
        self.assertEqual(calls,0);self.assertIn(card(2)['message_id'],state['seen'])

    def test_new_transfer_time_is_new_task_same_chat(self):
        def locate(r,c,cache):
            group,_,info,err=self.locate(r,c,cache)
            info['transfer_time']='2026-11-20 15:04:3'+c['message_position']
            return group,None,info,err
        calls,state,jobs=self.process([[card(1),card(2)]],locate)
        self.assertEqual(calls,2);self.assertEqual(len(state['tasks']),2)

    def test_retry_budget_preserved_and_duplicate_does_not_bypass_backoff(self):
        key=guard.task_key('51234567','2026-11-20 15:04:31')
        original=card(1)
        state={'seen':[], 'pending':{original['message_id']:{'retry':4,'next_retry':0,'task_key':key}},
               'tasks':{key:{'owner':original['message_id'],'status':'retry'}}}
        calls,state,jobs=self.process([[card(2),original]],self.locate,state)
        self.assertEqual(calls,1)
        self.assertEqual(state['pending'][original['message_id']]['retry'],4)
        self.assertIn(card(2)['message_id'],state['seen'])

    def test_locate_failures_do_not_consume_first_analysis_repair(self):
        original=card(1); mid=original['message_id']
        state={'seen':[], 'pending':{mid:{'retry':5,'fail_reason':'fields_not_ready','next_retry':0}},'tasks':{}}
        _,state,jobs=self.process([[original]],self.locate,state)
        self.assertEqual(state['pending'][mid]['retry'],0)
        jobs[mid].update(p=Mock(poll=lambda:11),fh=Mock(),chat_id='oc_fixture',started=0,forced=False)
        with patch.object(watch,'save_state'),patch.object(watch,'log'):
            watch.collect_jobs(jobs,state,SimpleNamespace(timeout=300))
        self.assertEqual(state['pending'][mid]['retry'],1);self.assertNotIn(mid,state['seen'])

    def test_repeated_failures_reach_limit_without_reset(self):
        key=guard.task_key('51234567','2026-11-20 15:04:31')
        original=card(1);mid=original['message_id']
        state={'seen':[], 'pending':{mid:{'retry':5,'next_retry':0,'task_key':key}},
               'tasks':{key:{'owner':mid,'status':'retry'}}}
        calls,state,jobs=self.process([[original]],self.locate,state)
        self.assertEqual(calls,1)
        jobs[mid].update(p=Mock(poll=lambda:7),fh=Mock(),chat_id='oc_fixture',started=0,forced=False)
        with patch.object(watch,'save_state'),patch.object(watch,'log'):
            watch.collect_jobs(jobs,state,SimpleNamespace(timeout=300))
        self.assertIn(mid,state['seen'])
        self.assertNotIn(mid,state['pending'])
        self.assertEqual(state['tasks'][key]['status'],'giveup')

    def test_state_atomic_write_roundtrip_preserves_existing_fields(self):
        state={'seen':['om_fixture'],'pending':{},'tasks':{},'legacy':'keep'}
        with patch.object(watch,'STATE_PATH',str(self.root/'state.json')):
            watch.save_state(state)
            self.assertEqual(watch.load_state(),state)

    def test_busy_result_does_not_consume_retry(self):
        key=guard.task_key('51234567','2026-11-20 15:04:31')
        mid='om_fixture'
        state={'seen':[], 'pending':{mid:{'retry':2,'state':'running','task_key':key}},
               'tasks':{key:{'owner':mid,'status':'running'}}}
        jobs={mid:{'p':Mock(poll=lambda:9),'fh':Mock(),'chat_id':'oc_fixture',
                   'task_key':key,'started':0,'forced':False}}
        with patch.object(watch,'save_state'),patch.object(watch,'log'),patch.object(watch.time,'time',return_value=100):
            watch.collect_jobs(jobs,state,SimpleNamespace(timeout=300))
        self.assertEqual(state['pending'][mid]['retry'],2)
        self.assertEqual(state['pending'][mid]['next_retry'],110)
        self.assertNotIn(mid,state['seen'])

    def test_real_process_lock_blocks_duplicate_and_completion_reuses_report(self):
        key=guard.task_key('51234567','fixture_time')
        code='''
import sys,time
from pathlib import Path
from unittest.mock import patch
import oncall_ai_summary as ai
import read_oncall_chat as core
from ai_task_guard import atomic_text
root=Path(sys.argv[1]); key=sys.argv[2]
def analyze(args,t0,runner,cid,name,outkey,ticket):
    with open(root/'calls','a') as f:f.write('call\\n')
    (root/'started').write_text('yes')
    time.sleep(0.8)
    atomic_text(root/(outkey+'_summary.md'),'synthetic report')
    return 0
with patch.object(core,'ONCALL_DIR',str(root)),patch.object(core,'log'),patch.object(core,'LarkRunner'),patch.object(ai,'resolve_target',return_value=('oc_fixture','fixture','oc_fixture',{})),patch.object(ai,'analyze',side_effect=analyze),patch('sys.argv',['ai','--chat-id','oc_fixture','--task-key',key]):
    sys.exit(ai.main())
'''
        command=[sys.executable,'-c',code,str(self.root),key]
        env=dict(os.environ,PYTHONPATH=str(ROOT))
        p=subprocess.Popen(command,cwd=ROOT,env=env)
        try:
            deadline=time.monotonic()+5
            while not (self.root/'started').exists() and time.monotonic()<deadline:time.sleep(.02)
            self.assertTrue((self.root/'started').exists())
            busy=subprocess.run(command,cwd=ROOT,env=env,timeout=5)
            self.assertEqual(busy.returncode,9)
            self.assertEqual(p.wait(timeout=5),0)
            cached=subprocess.run(command,cwd=ROOT,env=env,timeout=5)
            self.assertEqual(cached.returncode,0)
            self.assertEqual((self.root/'calls').read_text().splitlines(),['call'])
        finally:
            if p.poll() is None:p.terminate();p.wait(timeout=5)

    def test_other_task_lock_not_blocked(self):
        with guard.task_lock(self.root,'fixture1'):
            with guard.task_lock(self.root,'fixture2'):pass
            with self.assertRaises(guard.TaskBusy):
                with guard.task_lock(self.root,'fixture1'):pass

    def test_completed_receipt_checks_report_hash(self):
        p=self.root/'fixture_summary.md';p.write_text('original')
        guard.record_completed(self.root,'fixture',p)
        self.assertEqual(guard.completed_report(self.root,'fixture'),str(p))
        p.write_text('changed')
        with self.assertRaises(guard.StateError):guard.completed_report(self.root,'fixture')

    def test_parallel_process_session_updates_not_lost(self):
        path=self.root/'sessions.json'
        code='from ai_task_guard import merge_json; import sys; merge_json(sys.argv[1],{sys.argv[2]:sys.argv[2]})'
        def run(i):
            return subprocess.run([sys.executable,'-c',code,str(path),'fixture_'+str(i)],cwd=ROOT,check=True).returncode
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(run,range(16)))
        self.assertEqual(len(guard.read_json(path)),16)

    def test_corrupt_sessions_not_silently_overwritten(self):
        path=self.root/'sessions.json';path.write_text('bad json')
        with self.assertRaises(guard.StateError):guard.merge_json(path,{'fixture':'value'})
        self.assertEqual(path.read_text(),'bad json')

    def test_corrupt_monitor_state_not_treated_as_new_install(self):
        path=self.root/'watch.json';path.write_text('{broken')
        with patch.object(watch,'STATE_PATH',str(path)):
            with self.assertRaises(guard.StateError):watch.load_state()
        self.assertEqual(path.read_text(),'{broken')

    def test_real_subprocess_timeout_metadata_saved(self):
        code='import sys,time; print(\'{"type":"session","session_id":"fixture_real_timeout"}\',file=sys.stderr,flush=True); time.sleep(10)'
        with patch.object(ai,'SESS_FILE',str(self.root/'sessions.json')):
            with self.assertRaises(subprocess.TimeoutExpired):
                ai.run_doubao([sys.executable,'-c',code],1,'fixture_real')
            self.assertEqual(ai.session_state(ai.load_sessions()['fixture_real']),
                             ('fixture_real_timeout', True))

    def test_timeout_saves_byte_metadata_and_next_attempt_resumes(self):
        with patch.object(ai,'SESS_FILE',str(self.root/'sessions.json')),patch.object(core,'log'):
            timeout=subprocess.TimeoutExpired(['fixture'],420,output=b'',stderr=b'{"type": "session", "session_id": "fixture_timeout"}\n')
            with patch.object(ai.subprocess,'run',side_effect=timeout):
                with self.assertRaises(subprocess.TimeoutExpired):ai.run_doubao(['fixture'],420,'fixture_key')
            self.assertEqual(ai.session_state(ai.load_sessions()['fixture_key']),
                             ('fixture_timeout', True))
            msgs=[{'content':'synthetic', 'sender':{'name':'fixture'}, 'create_time':'fixture'}]
            args=SimpleNamespace(since=None,no_session=True,no_ocr=True,limit=0,dry_run=False,
                                 model='fixture',timeout=420,raw=False)
            result=SimpleNamespace(returncode=0,stdout='synthetic answer',stderr='{"type":"session","session_id":"fixture_timeout"}')
            with patch.object(core,'ONCALL_DIR',str(self.root)),patch.object(ai,'load_stage2_messages',return_value=msgs),\
                 patch.object(ai.subprocess,'run',return_value=result) as run:
                self.assertEqual(ai.analyze(args,time.time(),Mock(),'oc_fixture','fixture','fixture_key',{}),0)
                argv=run.call_args.args[0]
                self.assertIn('--resume',argv)
                self.assertIn('fixture_timeout',argv)
                self.assertEqual(argv[1:3], ['-C', core.BASE_DIR])
                self.assertLess(argv.index('-C'), argv.index('--resume'))
                self.assertLess(argv.index('-C'), argv.index('-p'))
                # 关键：超时重试只续写，不把完整聊天记录/问题重发到同一会话；
                # 保留原续写指令、本轮窗口边界与共享安全段，不再要求整段提示词等同旧常量。
                continue_prompt = argv[argv.index('-p')+1]
                self.assertIn(ai.TIMEOUT_CONTINUE_PROMPT, continue_prompt)
                self.assertIn('本轮检索/引用边界', continue_prompt)
                self.assertIn(pb.user_communication_policy(), continue_prompt)
                self.assertNotIn('聊天记录内容', continue_prompt)

    def test_new_session_native_directory_precedes_business_args(self):
        msgs=[{'content':'synthetic', 'sender':{'name':'fixture'}, 'create_time':'fixture'}]
        args=SimpleNamespace(since=None,no_session=True,no_ocr=True,limit=0,dry_run=False,
                             model=ai.MODEL,timeout=300,raw=False)
        result=SimpleNamespace(returncode=0,stdout='synthetic answer',stderr='')
        with patch.object(core,'ONCALL_DIR',str(self.root)),patch.object(core,'log'),\
             patch.object(ai,'load_stage2_messages',return_value=msgs),\
             patch.object(ai,'load_sessions',return_value={}),\
             patch.object(ai,'run_doubao',return_value=result) as run:
            self.assertEqual(ai.analyze(args,time.time(),Mock(),'oc_fixture','fixture','fixture_key',{}),0)
            argv=run.call_args.args[0]
            self.assertEqual(argv[:4],[ai.DOUBAO_BIN,'-C',core.BASE_DIR,'-p'])
            self.assertNotIn('--resume',argv)
            self.assertEqual(argv[argv.index('--model')+1],ai.MODEL)
            self.assertEqual(argv.count('-C'),1)


class AlertRepairFlowTests(unittest.TestCase):
    """入口至完成凭据的跨次重试：用真实文件和 argv、合成 CLI 返回，不碰业务状态。"""
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.key = guard.task_key('synthetic-ticket', 'round-1')
        self.report = self.root / (self.key + '_summary.md')
        self.chat = 'fixture chat snapshot; never resend this'
        self.history = 'fixture history; never resend this'
        self.fixed = ai.ahw.parse_epoch('2026-01-20 11:34:47')
        self.window = ai.ahw.build_window('oc_fixture_alert', 3, now=self.fixed)
        self.alerts = ai.ahw.ReferenceResult(window=self.window, rejected=[
            {'message_id':'om_bad', '_epoch':self.fixed-25, 'reason':'not_directly_relevant'}])
        def mocked(obj, name, **kwargs):
            return stack.enter_context(patch.object(obj, name, **kwargs))
        mocked(ai.core, 'ONCALL_DIR', new=str(self.root))
        mocked(ai, 'SESS_FILE', new=str(self.root / 'sessions.json'))
        mocked(ai.core, 'LarkRunner'); mocked(ai.core, 'log')
        mocked(ai, 'get_skill_execution_policy', return_value={'state':'legacy','reason':'fixture','ai_execution_allowed':True})
        mocked(ai, 'get_alert_history_days', return_value=3)
        mocked(ai, 'resolve_target', return_value=('oc_fixture', 'fixture', 'oc_fixture', {'ticket_no':'synthetic-ticket'}))
        self.chats = mocked(ai, 'load_stage2_messages', return_value=[{'content':self.chat}])
        mocked(ai.core, 'fetch_chat_messages', side_effect=AssertionError('no external calls'))
        mocked(ai, 'history_mod', new=Mock(build_block=Mock(return_value=self.history)))
        self.refs = mocked(ai, '_fetch_alert_references', return_value=('（没有合格告警）', self.alerts))
        mocked(ai, 'ALERT_REFERENCE_CHAT_ID', new='oc_fixture_alert')
        self.cli = mocked(ai.subprocess, 'run')
        mocked(sys, 'argv', new=['ai', '--chat-id', 'oc_fixture', '--no-ocr', '--task-key', self.key])
        stack.enter_context(redirect_stdout(io.StringIO()))

    def run_turn(self, answer='', sid='original', rc=0):
        meta = json.dumps({'type':'session', 'session_id':sid}) if sid else ''
        self.cli.return_value = SimpleNamespace(stdout=answer, stderr=meta, returncode=rc)
        return ai.main()

    def prompt(self, i):
        argv = self.cli.call_args_list[i].args[0]
        return argv[argv.index('-p')+1]

    def block(self, sid='original'):
        self.assertEqual(self.run_turn('错误证据 [alert-ref:om_bad]', sid), 11)
        self.assertFalse(self.report.exists())
        self.assertIsNone(guard.completed_report(self.root, self.key))

    def test_window_only_completes_with_one_opener(self):
        rendered = '查询窗口：2026-01-17 11:34 至 2026-01-20 11:34，未召回直接相关告警。'
        self.assertEqual(self.run_turn('## 五、告警参考来源\n'+rendered), 0)
        self.assertEqual(self.run_turn(), 0)
        self.assertEqual(self.cli.call_count, 1)
        self.assertIn('2026-01-20 11:34', self.prompt(0))
        self.assertIn('2026-01-17 11:34', self.prompt(0))
        self.assertIn(rendered, self.report.read_text())

    def test_reject_then_only_repair_original_until_approved(self):
        self.block()
        self.assertIn(self.chat, self.prompt(0))
        self.assertIn(self.history, self.prompt(0))
        self.assertEqual(self.run_turn('仍然错误 [alert-ref:om_other]'), 11)
        self.assertFalse(self.report.exists())
        self.refs.return_value = ('[alert-ref:om_allowed] 合成告警', ai.ahw.ReferenceResult(
            accepted=[{'message_id':'om_allowed'}], window=self.window))
        self.assertEqual(self.run_turn('## 五、告警参考来源\n已修订 [alert-ref:om_allowed]。'), 0)
        self.assertEqual(self.run_turn(), 0)  # 完成凭据抑制进一步调用
        self.assertEqual(self.cli.call_count, 3)
        self.assertEqual(self.chats.call_count, 1)
        self.assertEqual(ai.history_mod.build_block.call_count, 1)
        for index in (1, 2):
            argv = self.cli.call_args_list[index].args[0]; p = self.prompt(index)
            self.assertEqual(argv[argv.index('--resume')+1], 'original')
            self.assertIn('只修订', p); self.assertIn(pb.user_communication_policy(), p)
            for unrelated in (self.chat, self.history, '你现在是一个', 'om_bad'):
                self.assertNotIn(unrelated, p)
        self.assertIn('om_allowed', self.prompt(2)); self.assertNotIn('om_bad', self.report.read_text())
        self.assertEqual(guard.completed_report(self.root, self.key), str(self.report))
        self.assertFalse(ai._repair_path(self.key).exists())

    def test_acknowledgment_cannot_replace_original_report(self):
        outline = '## 四、内部资料检索结果\n合成资料\n## 五、告警参考来源\n'
        self.assertEqual(self.run_turn(outline+'[alert-ref:om_bad]'), 11)
        self.assertEqual(self.run_turn('已删除不相关告警。'), 11)
        self.assertFalse(self.report.exists())
        self.assertEqual(self.run_turn(outline+'未取得直接相关告警。'), 0)
        self.assertEqual(self.chats.call_count, 1)

    def test_missing_initial_session_id_never_reopens(self):
        self.block(sid=None)
        self.assertEqual(self.run_turn(), 11)
        self.assertEqual(self.cli.call_count, 1); self.assertFalse(self.report.exists())

    def test_rebound_session_refused_before_even_reading_alerts(self):
        self.block(); ai.save_sessions({self.key:'different'})
        self.assertEqual(self.run_turn(), 11)
        self.assertEqual(self.cli.call_count, 1); self.assertEqual(self.refs.call_count, 1)

    def test_repair_rejects_unconfirmed_or_changed_cli_session(self):
        self.block()
        for sid in (None, 'different'):
            self.assertEqual(self.run_turn('not acceptable', sid=sid), 10)
            self.assertFalse(self.report.exists()); self.assertTrue(ai._repair_path(self.key).exists())
            self.assertEqual(ai.session_id_for(self.key), 'original')
        self.assertEqual(self.run_turn('CLI error', sid=None, rc=1), 6)
        self.assertEqual(self.run_turn('修订完毕；无可用引用。'), 0)
        for i in range(1,self.cli.call_count): self.assertIn('只修订',self.prompt(i))

    def test_timeout_during_repair_does_not_revert_to_full_or_normal_continuation(self):
        self.block()
        self.cli.side_effect = subprocess.TimeoutExpired(['fixture'], 1)
        self.assertEqual(ai.main(), 4)
        self.cli.side_effect = None
        self.assertEqual(self.run_turn('修订完毕，无可用告警。'), 0)
        self.assertIn('只修订', self.prompt(2)); self.assertNotIn(self.chat, self.prompt(2))
        self.assertEqual(self.chats.call_count, 1)

    def test_corrupt_repair_state_or_snapshot_never_triggers_cli(self):
        self.block()
        (self.root / (self.key+'_chat.txt')).write_text('changed')
        self.assertEqual(self.run_turn(), 10)
        ai._repair_path(self.key).write_text('{}')
        self.assertEqual(self.run_turn(), 10)
        self.assertEqual(self.cli.call_count, 1); self.assertFalse(self.report.exists())


if __name__=='__main__':unittest.main()
