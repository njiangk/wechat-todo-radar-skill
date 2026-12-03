"""Synthetic analysis/review boundaries; all external sends are intercepted."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import hermes_backend as backend
import watcher as w


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='radar-pipeline-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in {'STATE': 'state.json', 'LOGDIR': '.', 'ERROR_LOG': 'error.log',
                            'TODOIST_SENT': 'sent.jsonl', 'TODOIST_TOKEN': 'todoist_token'}.items():
            patch = mock.patch.object(w, name, str(self.root / value))
            patch.start()
            self.addCleanup(patch.stop)

    def message(self, ident, chat):
        return {'id': ident, 'chat': chat, 'title': chat, 'subtitle': '',
                'time': '2026-11-09 10:00:00', 'ts': 1794189600,
                'body': '提交人工测试材料', 'from_self': False}

    def test_corrupt_state_is_preserved_instead_of_dropping_pending_messages(self):
        path = Path(w.STATE)
        for content in ('{"mark":1,"seen":{},"pending":[', '[]', '{"mark":1,"seen":{},"pending":{}}'):
            with self.subTest(content=content):
                path.write_text(content)
                with self.assertRaises(RuntimeError):
                    w.load_state()
                self.assertEqual(path.read_text(), content)
        saved = {'mark': 1, 'seen': {'held': 1}, 'pending': [self.message('held', 'a')]}
        path.write_text(json.dumps(saved))
        self.assertEqual(w.load_state()['pending'][0]['id'], 'held')

    def test_ambiguous_todoist_timeout_reapproval_does_not_create_second_task(self):
        accepted = {}
        def receive(request, timeout):
            request_id = request.get_header('X-request-id')
            self.assertTrue(request_id, 'server needs a request identity to deduplicate')
            if request_id not in accepted:
                accepted[request_id] = 'server-created-task'
                raise TimeoutError('response lost after server accepted task')
            return io.BytesIO(json.dumps({'id': accepted[request_id]}).encode())
        opener = mock.Mock()
        opener.open.side_effect = receive
        record = dict(self.message('one', 'a'), task_key='stable-candidate',
                      review_approved=True, reviewed_priority=3,
                      task_content='人工测试任务', task_desc='人工资料')
        with mock.patch.object(w.urllib.request, 'build_opener', return_value=opener):
            self.assertFalse(w.todoist_add(record, {}, 'fixture-token'))
            # A restart loses process-local sent state; reapproval still reuses identity.
            sent = {}
            self.assertTrue(w.todoist_add(record, sent, 'fixture-token'))
        self.assertEqual(list(accepted.values()), ['server-created-task'])
        self.assertEqual(sent['stable-candidate'], 'server-created-task')

    def test_ai_update_cannot_claim_other_chat_messages(self):
        messages = [self.message('a-message', 'a'), self.message('b-message', 'b')]
        item = {'task_key': 'a-task', 'status': 'pending', 'time': messages[0]['time'], 'title': 'A事项'}
        review = mock.Mock()
        review.open_items.side_effect = lambda chat, **kw: [item] if chat == 'a' else []
        response = {'tasks': [], 'updates': [{'task': 'T1', 'ids': [0, 1]}], 'maybe': [1]}
        kw = {name: [] for name in w.SECTIONS.values()}
        with mock.patch.object(w, 'REVIEW', review), mock.patch.object(w, 'recent_context', return_value={}), \
                mock.patch.object(w, 'ai_chat', return_value=json.dumps(response)):
            _, maybe, updates, _ = w.ai_analyze(messages, kw)
        self.assertEqual([m['id'] for m in updates[0]['msgs']], ['a-message'])
        self.assertEqual(maybe, {'b-message'})

    def test_unclear_or_other_person_tasks_remain_local_maybe(self):
        kw = {name: [] for name in w.SECTIONS.values()}
        for assignee, action, unresolved in [('others', '提交材料', False), ('unclear', '提交材料', False),
                                              ('me', None, False), ('me', '提交材料', True)]:
            with self.subTest(assignee=assignee, action=action, unresolved=unresolved):
                response = {'tasks': [{'ids': [0], 'title': '人工测试事项', 'assignee': assignee,
                                       'action': action, 'unresolved': unresolved}]}
                with mock.patch.object(w, 'ai_chat', return_value=json.dumps(response)), \
                        mock.patch.object(w, 'REVIEW', None), mock.patch.object(w, 'recent_context', return_value={}):
                    tasks, maybe, _, _ = w.ai_analyze([self.message('new', 'a')], kw)
                self.assertEqual(tasks, [])
                self.assertEqual(maybe, {'new'})

    def test_backend_errors_reach_existing_timeout_and_json_retries(self):
        key = self.root / 'key'
        key.write_text('fixture-only')
        worker = self.root / 'worker.py'
        # Model boundary fixture runs in a real subprocess. Full context fails;
        # compact context succeeds, exercising the actual backend exception mapping.
        worker.write_text('import json,sys\nr=json.load(sys.stdin)\n'
                          'if "【已有事项】" in r["user"]:\n'
                          ' print(json.dumps({"ok":False,"error":"timeout"}))\n'
                          'else:\n'
                          ' print(json.dumps({"ok":True,"text":json.dumps({"tasks":[{"ids":[0],"title":"人工测试待办","assignee":"me","action":"提交材料"}]})}))\n')
        item = {'task_key': 'existing', 'status': 'pending', 'time': '2026-11-09 10:00:00', 'title': '已有事项'}
        review = mock.Mock()
        review.open_items.return_value = [item]
        kw = {name: [] for name in w.SECTIONS.values()}
        with mock.patch.multiple(backend, KEY_FILE=key, WORKER=worker, PYTHON=Path(sys.executable), HERMES_HOME=self.root), \
                mock.patch.object(backend, 'available', return_value=True), \
                mock.patch.object(w, 'REVIEW', review), mock.patch.object(w, 'recent_context', return_value={}):
            tasks, _, _, _ = w.ai_analyze_safe([self.message('new', 'a')], kw)
            self.assertEqual(tasks[0]['title'], '人工测试待办')
            self.assertEqual(tasks[0]['msgs'][0]['id'], 'new')
            worker.write_text('import json; print(json.dumps({"ok":False,"error":"invalid_json"}))')
            with self.assertRaises(ValueError):
                backend.chat('fixture', 'fixture', True)

    def test_runner_failure_backoff_and_reset(self):
        runner = w.Runner.__new__(w.Runner)
        runner.fails = 0
        self.assertEqual(runner.next_interval(), w.INTERVAL)
        runner.fails = 1
        self.assertEqual(runner.next_interval(), w.INTERVAL)
        runner.fails = 2
        self.assertEqual(runner.next_interval(), w.INTERVAL * 2)
        runner.fails = 10
        self.assertEqual(runner.next_interval(), 60)
        runner.fails = 0
        self.assertEqual(runner.next_interval(), w.INTERVAL)

    def test_todoist_prompt_backfill_date_and_auto_review_modes(self):
        from review import ReviewQueue
        from review_policy import save_settings
        queue = ReviewQueue(str(self.root))
        msg = self.message('m1', 'c1')
        msg['is_group'] = False
        prompt, _, _ = w.build_prompt(
            [msg], {name: [] for name in w.SECTIONS.values()},
            with_context=False,
            todoist_tasks=[{'id': 't1', 'content': 'A项目预开票', 'due': '2026-11-30'}],
        )
        self.assertIn('【Todoist 中已有的未完成任务', prompt)
        self.assertIn('D1 A项目预开票 [截止 2026-11-30]', prompt)
        self.assertIn('现在：2026-11-09 10:00', prompt)

        save_settings(str(self.root), {'auto_ignore_duplicates': True, 'auto_approve_high_confidence': True})
        kw = {name: [] for name in w.SECTIONS.values()}
        dup_task = {'msgs': [msg], 'kind': 'ai', 'title': 'A项目预开票', 'due': None,
                    'urgent': False, 'unresolved': False, 'confidence': 'high',
                    'duplicate_of_title': 'A项目预开票', 'reason': '与Todoist重复'}
        msg2 = self.message('m2', 'c2')
        msg2['is_group'] = False
        new_task = {'msgs': [msg2], 'kind': 'ai', 'title': '提交验收材料给张总', 'due': '2026-11-26',
                    'urgent': False, 'unresolved': False, 'confidence': 'high',
                    'duplicate_of_title': None, 'reason': '明确要求'}
        st = {'pending': [msg, msg2]}
        with mock.patch.object(w, 'REVIEW', queue), mock.patch.object(w, 'notify'):
            w.settle([msg, msg2], st, kw, {}, ([dup_task, new_task], set(), [], set()))
        items = {it['task_key']: it for it in queue.items()}
        self.assertEqual(items[w.key_of(msg)]['status'], 'ignored')
        self.assertEqual(items[w.key_of(msg)]['ignore_reason'], 'duplicate')
        self.assertTrue(json.loads(items[w.key_of(msg)]['record'])['auto_reviewed'])
        self.assertEqual(items[w.key_of(msg2)]['status'], 'approved')
        self.assertTrue(json.loads(items[w.key_of(msg2)]['record'])['auto_reviewed'])

    def test_ai_first_review_decision_ignore_and_human(self):
        from review import ReviewQueue
        from review_policy import save_settings
        queue = ReviewQueue(str(self.root))
        save_settings(str(self.root), {'auto_ignore_duplicates': True, 'auto_approve_high_confidence': True})
        kw = {name: [] for name in w.SECTIONS.values()}
        m_ign = self.message('m-ign', 'c3')
        m_hum = self.message('m-hum', 'c4')
        t_ign = {'msgs': [m_ign], 'kind': 'ai', 'title': '群内泛泛通知', 'due': None,
                 'urgent': False, 'unresolved': False, 'confidence': 'low',
                 'duplicate_of_title': None, 'review_decision': 'ignore', 'ignore_reason': 'not_mine',
                 'reason': '群发无关'}
        t_hum = {'msgs': [m_hum], 'kind': 'ai', 'title': '需确认事项', 'due': None,
                 'urgent': False, 'unresolved': False, 'confidence': 'medium',
                 'duplicate_of_title': None, 'review_decision': 'human', 'ignore_reason': None,
                 'reason': '需人工判断'}
        st = {'pending': [m_ign, m_hum]}
        with mock.patch.object(w, 'REVIEW', queue), mock.patch.object(w, 'notify'):
            w.settle([m_ign, m_hum], st, kw, {}, ([t_ign, t_hum], set(), [], set()))
        items = {it['task_key']: it for it in queue.items()}
        self.assertEqual(items[w.key_of(m_ign)]['status'], 'ignored')
        self.assertEqual(items[w.key_of(m_ign)]['ignore_reason'], 'not_mine')
        self.assertEqual(items[w.key_of(m_hum)]['status'], 'pending')

    def test_todoist_transient_ssl_error_retries_with_same_request_id(self):
        import ssl
        import urllib.error
        calls = []

        def receive(request, timeout):
            calls.append(request.get_header('X-request-id'))
            if len(calls) < 2:
                raise urllib.error.URLError(ssl.SSLEOFError('eof'))
            return io.BytesIO(json.dumps({'id': 'retried-task'}).encode())

        opener = mock.Mock()
        opener.open.side_effect = receive
        record = dict(self.message('ssl1', 'a'), task_key='ssl-retry-key',
                      review_approved=True, reviewed_priority=3,
                      task_content='人工重试任务', task_desc='人工资料')
        sent = {}
        with mock.patch.object(w.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(w.time, 'sleep'):
            self.assertTrue(w.todoist_add(record, sent, 'fixture-token'))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(sent['ssl-retry-key'], 'retried-task')

    def test_media_only_messages_are_not_auto_approved(self):
        from review import ReviewQueue
        from review_policy import save_settings
        queue = ReviewQueue(str(self.root))
        save_settings(str(self.root), {'auto_approve_high_confidence': True})
        kw = {name: [] for name in w.SECTIONS.values()}
        msg = self.message('m-voice', 'c-voice')
        msg['is_group'] = False
        msg['body'] = '[语音]'
        task = {'msgs': [msg], 'kind': 'ai', 'title': '听取语音消息', 'due': None,
                'urgent': False, 'unresolved': False, 'confidence': 'high',
                'review_decision': 'approve', 'duplicate_of_title': None, 'reason': '私聊语音'}
        st = {'pending': [msg]}
        with mock.patch.object(w, 'REVIEW', queue), mock.patch.object(w, 'notify'):
            w.settle([msg], st, kw, {}, ([task], set(), [], set()))
        item = queue.items()[0]
        self.assertEqual(item['status'], 'pending')

    def test_format_task_content_deduplicates_source_paren(self):
        self.assertEqual(w._format_task_content('给李明发合同（李明）', '李明'), '给李明发合同（李明）')
        self.assertEqual(w._format_task_content('把资料登记到在线表（王芳）', '研发王芳'), '把资料登记到在线表（研发王芳）')
        self.assertEqual(w._format_task_content('确认付款进度（含税）', '赵强'), '确认付款进度（含税）（赵强）')

    def test_fast_timeout_retries_with_full_context_before_compacting(self):
        calls = []

        def fake_analyze(batch, kw, with_context=True):
            calls.append(with_context)
            if len(calls) == 1:
                raise TimeoutError('fast gateway timeout')
            return ([], set(), [], set())

        kw = {name: [] for name in w.SECTIONS.values()}
        with mock.patch.object(w, 'ai_analyze', side_effect=fake_analyze), \
                mock.patch.object(w.time, 'sleep'):
            w.ai_analyze_safe([self.message('f1', 'c1')], kw)
        self.assertEqual(calls, [True, True])

    def test_ai_summary_timeout_retries_compact(self):
        (self.root / '2026-12-02.jsonl').write_text(
            json.dumps({'id': '1', 'chat': 'c1', 'title': '张三', 'time': '2026-12-02 10:00:00',
                        'body': '请核对材料', 'level': 'strong'}) + '\n',
            encoding='utf-8',
        )
        kw = {name: [] for name in w.SECTIONS.values()}
        calls = []

        def fake_chat(system, user, as_json, timeout=120):
            calls.append(len(user))
            if len(calls) == 1:
                raise TimeoutError('summary timeout')
            return '## 待办\n无\n## 需留意\n无\n## 统计\n消息 1 条，涉及 1 个会话，待办 0 项。'

        with mock.patch.object(w, 'ai_chat', side_effect=fake_chat):
            res = w.ai_summary('2026-12-02', kw)
        self.assertEqual(len(calls), 2)
        self.assertIn('微信待办汇总 2026-12-02', res)

    def test_load_keywords_merges_proj_into_topic(self):
        kw_file = self.root / 'keywords.txt'
        kw_file.write_text('[事项]\n验收\n[在途项目]\nToken\n算力\n', encoding='utf-8')
        with mock.patch.object(w, 'KEYWORDS', str(kw_file)):
            kw = w.load_keywords()
        self.assertIn('token', kw['topic'])
        self.assertIn('算力', kw['topic'])


if __name__ == '__main__':
    unittest.main()
