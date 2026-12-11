"""Offline coverage of ticket-bound follow-ups. No real messages, browser, or credentials."""
import datetime as dt
import json
import shlex
import unittest
from unittest.mock import Mock, patch

import prompt_builder as pb
import read_ticket_chat as reader
from ai_task_guard import chat_binding, task_key


TICKET = '12345678'
CHAT = 'oc_' + 'a' * 32
OTHER_CHAT = 'oc_' + 'b' * 32
TRANSFER = '2026-06-01 10:00:11'
START = '2026-06-01T10:00:11+08:00'
KEY = task_key(TICKET, TRANSFER, CHAT)
BINDING = chat_binding(TICKET, CHAT, reader.core.iso_since(TRANSFER))
WHOAMI = {'data': {'users': [{'open_id': 'ou_fixture'}]}}


def row(mid, when, body='fixture', **extra):
    return dict(message_id='om_' + mid, chat_id=CHAT, create_time=when, content=body, **extra)


def page(rows, more=False, token=None):
    return {'data': {'messages': rows, 'has_more': more, 'page_token': token}}


class TicketChatReaderTests(unittest.TestCase):
    def setUp(self):
        self.meta = {'ticket_no': TICKET, 'chat_id': CHAT, 'transfer_time': TRANSFER,
                     'fetched_at': reader.time.time(), 'closed': False}
        self.cache = {TICKET: self.meta}
        self.sessions = {KEY: 'sid_fixture'}
        self.runner = Mock(candidates=['/fixture/lark-cli'])
        p = patch.multiple(reader, read_json=Mock(side_effect=lambda p: self.sessions if str(p).endswith('.ai_sessions.json') else self.cache),
                           get_setting=Mock(side_effect={'lark_cli_bin': '/fixture/lark-cli', 'target_user_id': 'ou_fixture'}.get),
                           get_skill_execution_policy=Mock(return_value={'ai_execution_allowed': True}))
        p.start(); self.addCleanup(p.stop)
        p = patch.object(reader.core, 'LarkRunner', return_value=self.runner)
        self.factory = p.start(); self.addCleanup(p.stop)

    def query(self, *pages, limit=20, check=False):
        self.runner.call.side_effect = [WHOAMI, *pages]
        return reader.read_ticket_chat(TICKET, KEY, BINDING, limit, check_only=check)

    def test_personal_read_bounded_to_ticket_and_page(self):
        url = 'https://example.test/link?q=abc%2Fdef'
        first = row('a', '2026-06-01 11:03', 'message data', message_app_link=url)
        second = row('b', '2026-06-01 11:02', 'synthetic reply')
        result = self.query(page([first], True, 'first'), page([first, second], True, 'second'), limit=2)
        self.assertEqual(result['source'], '飞书本人只读')
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['latest'], '2026-06-01T11:03:00+08:00')
        self.assertTrue(result['has_more'])
        self.assertEqual(result['messages'][0]['url'], url)
        self.assertEqual(result['messages'][1]['text'], 'synthetic reply')
        calls = [c.args[0] for c in self.runner.call.call_args_list]
        self.assertEqual(calls[0][:4], ['contact', '+search-user', '--user-ids', 'me'])
        self.assertEqual(calls[1][:6], ['im', '+chat-messages-list', '--chat-id', CHAT, '--start', START])
        self.assertEqual(calls[2][-2:], ['--page-token', 'first'])
        self.assertNotIn('--download-resources', calls[1])
        self.assertNotIn('--page-all', calls[1])
        self.assertNotIn('--as', calls[1])  # project LarkRunner always enforces --as user.

    def test_service_start_follow_up_reuses_bound_window_without_requiring_welcome(self):
        self.meta.update(transfer_time=None,start_source='service_start',session_start_time=TRANSFER)
        binding=chat_binding(TICKET,CHAT,START)
        m=row('one','2026-06-01 10:00:11',message_position=1)
        self.runner.call.side_effect=[WHOAMI,page([m])]
        result=reader.read_ticket_chat(TICKET,KEY,binding)
        self.assertEqual(result['count'],1)
        args=self.runner.call.call_args_list[1].args[0];self.assertEqual(args[args.index('--start')+1],START)
        self.assertIn('asc',args)

    def test_images_only_when_requested_and_bound_to_each_returned_message(self):
        direct = row('one', '2026-06-01 11:03', '[Image: img_one]', msg_type='image')
        post = row('two', '2026-06-01 11:02', '![Image](img_two) ![Image](img_two) ![Image](img_three)', msg_type='post')
        plain = row('plain', '2026-06-01 11:01', '[Image: img_fake]', msg_type='text')
        before = row('old', '2026-06-01 09:59', '[Image: img_old]', msg_type='image')
        recalled = row('recalled', '2026-06-01 11:00', '[Image: img_recalled]', msg_type='image', deleted=True)
        with patch.object(reader.core, 'read_image_openapi', return_value={'status':'ok','ocr_text':'示例文字'}) as image:
            self.query(page([direct])); image.assert_not_called()
            self.runner.call.side_effect = [WHOAMI,page([direct,post,plain,before,recalled])]
            result = reader.read_ticket_chat(TICKET,KEY,BINDING,with_images=True)
        self.assertEqual([a.args[1:] for a in image.call_args_list], [('om_one','img_one'),('om_two','img_two'),('om_two','img_three')])
        self.assertEqual(result['image_requests'],3)
        self.assertEqual(result['messages'][0]['images'][0]['ocr_text'],'示例文字')
        self.assertNotIn('images',result['messages'][2])

    def test_image_budget_and_denial_do_not_discard_text(self):
        rows = [row(str(i), '2026-06-01 11:03', '[Image: img_one]', msg_type='image') for i in range(6)]
        with patch.object(reader.core,'read_image_openapi',return_value={'status':'download_failed','api_code':'230002'}) as image:
            self.runner.call.side_effect=[WHOAMI,page(rows)]
            result=reader.read_ticket_chat(TICKET,KEY,BINDING,with_images=True)
            self.assertEqual(image.call_count,reader._IMAGE_BUDGET)
            self.assertEqual(result['messages'][0]['images'][0]['api_code'],'230002')
            self.assertEqual(result['messages'][-1]['images_skipped'],1)
            self.runner.call.side_effect=[WHOAMI,page(rows)]
            self.assertNotIn('messages',reader.read_ticket_chat(TICKET,KEY,BINDING,with_images=True,check_only=True))
            self.assertEqual(image.call_count,reader._IMAGE_BUDGET)

    def test_excludes_images_without_matching_group_or_exact_time(self):
        no_group = row('unknown','2026-06-01 10:01:01','[Image: img_one]',msg_type='image')
        del no_group['chat_id']
        too_early = row('too_early','2026-06-01 10:00:10','[Image: img_two]',msg_type='image')
        with patch.object(reader.core,'read_image_openapi') as image:
            self.runner.call.side_effect=[WHOAMI,page([no_group,too_early])]
            result=reader.read_ticket_chat(TICKET,KEY,BINDING,with_images=True)
            self.assertEqual(result['count'],1)
            self.assertEqual(result['messages'][0]['images'],[{'status':'message_scope_unverified'}])
            image.assert_not_called()

    def test_older_image_query_cannot_escape_ticket_window(self):
        with self.assertRaises(reader.ChatReadError):
            reader.read_ticket_chat(TICKET,KEY,BINDING,with_images=True,before='2026-06-01T09:00:00+08:00')
        self.factory.assert_not_called()
        self.runner.call.side_effect=[WHOAMI,page([])]
        reader.read_ticket_chat(TICKET,KEY,BINDING,with_images=True,before='2026-06-01T11:03:00+08:00')
        args=self.runner.call.call_args.args[0]
        self.assertEqual(args[args.index('--end')+1],'2026-06-01T11:03:00+08:00')

    def test_check_mode_never_exposes_content_or_url(self):
        data = self.query(page([row('a', '2026-06-01 11:03', 'do not show', message_app_link='https://example.test/x')]), check=True)
        self.assertEqual(data['count'], 1)
        self.assertNotIn('messages', data)
        self.assertNotIn('do not show', json.dumps(data))
        self.assertNotIn('example.test', json.dumps(data))

    def test_replaced_chat_or_wrong_turn_fails_before_network(self):
        self.meta['chat_id'] = OTHER_CHAT
        with self.assertRaisesRegex(reader.ChatReadError, '不匹配'):
            self.query()
        self.meta['chat_id'] = CHAT
        self.meta['transfer_time'] = '2026-06-01 10:03:00'
        with self.assertRaisesRegex(reader.ChatReadError, '不匹配'):
            self.query()
        self.factory.assert_not_called()

    def test_inactive_binding_fails_before_network(self):
        self.sessions.clear()
        with self.assertRaisesRegex(reader.ChatReadError, '没有可核实'):
            self.query()
        self.factory.assert_not_called()

    def test_aged_binding_fails_before_network(self):
        self.meta['fetched_at'] -= reader.core.TICKET_CACHE_TTL + 1
        with self.assertRaisesRegex(reader.ChatReadError, '已过期'):
            self.query()
        self.factory.assert_not_called()

    def test_explicit_skill_denial_overrides_saved_command(self):
        reader.get_skill_execution_policy.return_value = {'ai_execution_allowed': False}
        with self.assertRaisesRegex(reader.ChatReadError, '策略不允许'):
            self.query()
        self.factory.assert_not_called()

    def test_wrong_identity_or_unpinned_cli_never_reads_group(self):
        self.runner.call.side_effect = [{'data': {'users': [{'open_id': 'ou_other'}]}}]
        with self.assertRaisesRegex(reader.ChatReadError, '身份与项目配置不符'):
            reader.read_ticket_chat(TICKET, KEY, BINDING)
        self.assertEqual(self.runner.call.call_count, 1)
        reader.get_setting.side_effect = {'target_user_id': 'ou_fixture'}.get
        with self.assertRaisesRegex(reader.ChatReadError, '固定飞书 CLI'):
            reader.read_ticket_chat(TICKET, KEY, BINDING)
        self.assertEqual(self.runner.call.call_count, 1)

    def test_other_round_caps_end_and_excludes_ambiguous_minute(self):
        self.cache['99990000'] = dict(self.meta, transfer_time='2026-06-01 11:05:27')
        records = [row('n', '2026-06-01 11:05'), row('y', '2026-06-01 11:04'),
                   row('o', '2026-06-01 09:59'), row('x', '2026-06-01 11:03', deleted=True)]
        result = self.query(page(records))
        self.assertEqual([x['time'] for x in result['messages']], ['2026-06-01T11:04:00+08:00'])
        cmd = self.runner.call.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--end') + 1], '2026-06-01T11:05:27+08:00')

    def test_closed_ticket_without_end_does_not_read(self):
        self.meta['closed'] = True
        with self.assertRaisesRegex(reader.ChatReadError, '缺少群会话截止时间'):
            self.query()
        self.factory.assert_not_called()

    def test_malformed_response_wrong_chat_or_stalled_cursor_fails_closed(self):
        for pages in ([{'data': {'messages': []}}],
                      [page([dict(row('n', '2026-06-01 11:05'), chat_id=OTHER_CHAT)])],
                      [page([], True, 'same'), page([], True, 'same')]):
            with self.subTest(pages=pages), self.assertRaises(reader.ChatReadError):
                self.query(*pages)

    def test_feishu_denial_is_not_retried_on_other_identity(self):
        self.runner.call.side_effect = [WHOAMI, RuntimeError('lark-cli exit 5: 230002')]
        with self.assertRaisesRegex(RuntimeError, '230002'):
            reader.read_ticket_chat(TICKET, KEY, BINDING)
        self.assertEqual(self.runner.call.call_count, 2)
        self.factory.assert_called_once_with()


class ChatReaderPromptTests(unittest.TestCase):
    def test_bound_command_quoted_and_shared_safety_is_preserved(self):
        body = pb.ticket_chat_reader(TICKET, KEY, BINDING, '/bin/path with space/python3', '/test/my project')
        cmd = shlex.split(body.splitlines()[1])
        self.assertEqual(cmd, ['/bin/path with space/python3', '/test/my project/read_ticket_chat.py',
                               '--ticket', TICKET, '--task-key', KEY, '--binding', BINDING])
        text = pb.build_prompt(chat_text='fixture', chat_reader=body)
        self.assertIn('首轮正文是 glata_watch 读取的快照', text)
        self.assertIn('维护者在本对话明确要求', text)
        self.assertIn('不使用 OnCall', text)
        self.assertIn(pb.user_communication_policy(), text)
        self.assertNotIn(CHAT, text)

    def test_malformed_workflow_arguments_do_not_create_command(self):
        self.assertEqual(pb.ticket_chat_reader('123; echo bad', KEY, BINDING, 'python3', '.'), '')
        self.assertEqual(pb.ticket_chat_reader(TICKET, 'bad', BINDING, 'python3', '.'), '')
        self.assertEqual(pb.ticket_chat_reader(TICKET, KEY, 'bad', 'python3', '.'), '')


if __name__ == '__main__':
    unittest.main()
