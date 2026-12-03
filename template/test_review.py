"""Synthetic local review data only; no model calls or external sends."""
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import review
from review_policy import IGNORE_REASONS, demotion_reason, preference_profiles


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='radar-review-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.now = datetime.now().replace(microsecond=0)
        self.queue = review.ReviewQueue(self.base)

    def add(self, key, chat='fixture-chat', **record):
        message = {'chat': chat, 'title': '人工测试会话', 'body': 'private-fixture-body',
                   'time': self.now.isoformat(timespec='seconds'), **record}
        self.queue.add(message, key, '人工测试事项')
        return hashlib.sha256(key.encode()).hexdigest()

    def row(self, ident):
        with closing(self.queue.connect()) as db:
            return dict(db.execute('SELECT * FROM candidates WHERE id=?', (ident,)).fetchone())

    def update(self, ident, **fields):
        with closing(self.queue.connect()) as db, db:
            db.execute('UPDATE candidates SET ' + ','.join(name + '=?' for name in fields) + ' WHERE id=?',
                       (*fields.values(), ident))

    def approve(self, ident, **fields):
        self.queue.decide(ident, 'approve', {'title': '人工确认事项', 'priority': 3, **fields})

    def test_migration_preserves_legacy_history_without_feedback_labels(self):
        legacy = self.base / 'legacy'
        legacy.mkdir()
        path = legacy / 'review.sqlite3'
        original = json.dumps({'chat': 'legacy', 'body': 'untouched original'}, ensure_ascii=False)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE candidates (id TEXT PRIMARY KEY,task_key TEXT UNIQUE NOT NULL,record TEXT NOT NULL,title TEXT NOT NULL,due TEXT,priority INTEGER NOT NULL,status TEXT NOT NULL DEFAULT "pending",task_id TEXT,error TEXT,created TEXT NOT NULL)')
            for status in ('pending', 'ignored', 'approved', 'error', 'sent'):
                db.execute('INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (status, status, original, 'old title', None, 3, status, 'old-task-id',
                            'old-error', '2020-01-01T10:00:00'))
        queue = review.ReviewQueue(legacy)
        # A second startup is an idempotent migration.
        review.ReviewQueue(legacy)
        rows = queue.items()
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertEqual(row['record'], original)
            self.assertEqual(row['status'], row['id'])
            self.assertEqual(row['task_id'], 'old-task-id')
            self.assertEqual(row['error'], 'old-error')
            self.assertEqual(row['created'], '2020-01-01T10:00:00')
            for field in ('ignore_reason', 'decision', 'decided_at', 'promoted_at'):
                self.assertIsNone(row[field])
        metrics = queue.metrics(now=self.now)
        self.assertEqual(metrics['legacy_ignored'], 1)
        self.assertEqual(metrics['accepted'], 0)
        self.assertEqual(metrics['ignored'], 0)
        self.assertIsNone(metrics['adoption_rate'])
        self.assertIsNone(demotion_reason({'chat': 'legacy'}, preference_profiles(rows, now=self.now)))

    def test_ignore_requires_valid_explicit_reason_and_undo_clears_feedback(self):
        for index, reason in enumerate(IGNORE_REASONS):
            with self.subTest(reason=reason):
                ident = self.add(str(index))
                original = self.row(ident)
                for invalid in (None, '', 'legacy', [], 1):
                    with self.assertRaises(ValueError):
                        self.queue.decide(ident, 'ignore', {'ignore_reason': invalid})
                    self.assertEqual(self.row(ident), original)
                self.queue.decide(ident, 'ignore', {'ignore_reason': reason})
                ignored = self.row(ident)
                self.assertEqual(ignored['status'], 'ignored')
                self.assertEqual(ignored['decision'], 'ignore')
                self.assertEqual(ignored['ignore_reason'], reason)
                self.assertIsNotNone(ignored['decided_at'])
                # Duplicate decisions preserve their original event timestamp and label.
                self.queue.decide(ident, 'ignore', {'ignore_reason': 'other'})
                self.assertEqual(self.row(ident), ignored)
                self.queue.decide(ident, 'unignore', {})
                restored = self.row(ident)
                self.assertEqual(restored['status'], 'pending')
                for field in ('decision', 'ignore_reason', 'decided_at'):
                    self.assertIsNone(restored[field])
                self.assertEqual(restored['record'], original['record'])
        self.assertEqual(self.queue.metrics()['ignored'], 0)

    def test_approval_statistics_use_current_manual_decisions_not_creation_or_model(self):
        ident = self.add('old-candidate', level='strong', review_approved=True)
        self.update(ident, created=(self.now - timedelta(days=40)).isoformat())
        self.assertEqual(self.queue.metrics()['accepted'], 0)
        before = self.row(ident)
        with self.assertRaises(ValueError):
            self.approve(ident, priority=9)
        self.assertEqual(self.row(ident), before)
        self.approve(ident)
        approved = self.row(ident)
        self.assertEqual(approved['decision'], 'approve')
        self.assertIsNotNone(approved['decided_at'])
        self.approve(ident)
        self.assertEqual(self.row(ident), approved)
        # Dispatch failure does not erase the human acceptance or create another sample.
        self.queue.dispatch(lambda *_: self.fail('must not send without token'), {}, None)
        self.assertEqual(self.row(ident)['status'], 'error')
        self.assertEqual(self.queue.metrics()['accepted'], 1)
        self.approve(ident)
        self.assertEqual(self.queue.metrics()['accepted'], 1)
        self.update(ident, decided_at=(self.now - timedelta(days=8)).isoformat())
        self.assertEqual(self.queue.metrics()['accepted'], 0)

    def test_promotion_is_stable_preserves_weak_provenance_and_counts_once(self):
        logs = self.base / 'logs'
        logs.mkdir()
        message = {'id': 'weak-fixture', 'level': 'weak', 'chat': 'weak-chat',
                   'title': '弱消息会话', 'body': 'weak original', 'hit': 'uncertain fixture',
                   'time': self.now.isoformat(timespec='seconds')}
        path = logs / (self.now.date().isoformat() + '.jsonl')
        path.write_text(json.dumps(message) + '\n', encoding='utf-8')
        original_log = path.read_bytes()
        ident = self.queue.promote('weak:weak-fixture')
        promoted = self.row(ident)
        self.assertEqual(json.loads(promoted['record'])['level'], 'weak')
        self.assertEqual(json.loads(promoted['record'])['body'], 'weak original')
        self.assertEqual(promoted['status'], 'pending')
        self.assertIsNone(promoted['decision'])
        self.assertIsNotNone(promoted['promoted_at'])
        path.unlink()  # Repeat remains idempotent even after the retained source expires.
        self.assertEqual(self.queue.promote('weak:weak-fixture'), ident)
        self.assertEqual(self.row(ident), promoted)
        self.assertEqual(self.queue.metrics()['promoted'], 1)
        self.assertEqual(self.queue.metrics()['accepted'], 0)
        self.assertTrue(original_log)

    def test_learned_and_stale_digests_restore_without_approval_or_deletion(self):
        learned = self.add('learned', review_digest='学习到的低相关来源')
        stale = self.add('stale')
        self.update(stale, created=(self.now - timedelta(days=4)).isoformat())
        rows = {row['id']: row for row in self.queue.items()}
        self.assertTrue(rows[learned]['digest_reason'])
        self.assertTrue(rows[stale]['digest_reason'])
        for ident in (learned, stale):
            self.queue.decide(ident, 'restore', {})
            restored = self.row(ident)
            record = json.loads(restored['record'])
            self.assertEqual(restored['status'], 'pending')
            self.assertIsNone(restored['decision'])
            self.assertNotIn('review_digest', record)
            self.assertIn('review_restored_at', record)
            self.assertEqual(record['body'], 'private-fixture-body')
            self.queue.decide(ident, 'restore', {})
            self.assertEqual(self.row(ident), restored)
        self.assertFalse(self.queue.wake.is_set())
        self.assertIsNotNone(self.row(learned)['promoted_at'])
        self.assertIsNone(self.row(stale)['promoted_at'])
        self.assertEqual(self.queue.metrics()['promoted'], 1)
        self.assertEqual(self.queue.metrics()['accepted'], 0)
        self.assertEqual(self.queue.metrics()['digest_pending'], 0)
        self.assertEqual(len(self.queue.items()), 2)
        for row in self.queue.items():
            self.assertIsNone(row['digest_reason'])
        self.update(stale, record=json.dumps({'chat': 'fixture-chat', 'review_restored_at':
                                            (self.now - timedelta(days=4)).isoformat()}))
        self.assertTrue(next(row for row in self.queue.items() if row['id'] == stale)['digest_reason'])

    def test_protected_followup_resurfaces_digest_without_human_feedback(self):
        ident = self.add('followup', review_digest='learned')
        message = {'time': self.now.strftime('%Y-%m-%d %H:%M:%S'), 'body': '请尽快处理人工测试材料'}
        self.assertIsNotNone(next(row for row in self.queue.items() if row['id'] == ident)['digest_reason'])
        self.queue.append('followup', [message], protect=True)
        row = next(row for row in self.queue.items() if row['id'] == ident)
        self.assertIsNone(row['digest_reason'])
        self.assertEqual(row['status'], 'pending')
        self.assertIn(message['body'], json.loads(row['record'])['task_desc'])
        self.assertIsNone(row['decision'])
        self.assertIsNone(row['promoted_at'])
        self.assertFalse(self.queue.wake.is_set())

    def test_digest_protection_and_direct_approval(self):
        direct = self.add('direct', review_digest='learned')
        for key, record, fields in (
                ('urgent', {'urgent': True}, {}),
                ('explicit-due', {'due': '2030-01-01'}, {}),
                ('review-due', {}, {'due': '2030-01-01'}),
                ('priority4', {}, {'priority': 4}),
                ('failed', {}, {'status': 'error'}),
                ('approved', {}, {'status': 'approved'}),
                ('sent', {}, {'status': 'sent'}),
                ('ignored', {}, {'status': 'ignored'})):
            ident = self.add(key, review_digest='learned', **record)
            self.update(ident, created=(self.now - timedelta(days=5)).isoformat(), **fields)
            before = self.row(ident)
            self.queue.decide(ident, 'restore', {})
            self.assertEqual(self.row(ident), before)
            self.assertIsNone(next(row for row in self.queue.items() if row['id'] == ident)['digest_reason'])
        self.approve(direct)
        self.assertEqual(self.row(direct)['status'], 'approved')
        self.assertEqual(self.row(direct)['decision'], 'approve')
        self.assertIsNone(self.row(direct)['promoted_at'])
        self.assertEqual(len(self.queue.items()), 9)

    def test_metrics_bucket_sources_reasons_and_exact_retained_failure_events(self):
        accepted = self.add('accepted', chat='source-a')
        self.approve(accepted)
        ignored = []
        for reason in IGNORE_REASONS:
            ident = self.add('ignore-' + reason, chat='source-a' if reason == 'not_mine' else 'source-b')
            self.queue.decide(ident, 'ignore', {'ignore_reason': reason})
            ignored.append(ident)
        legacy = self.add('legacy-current', chat='legacy-only')
        self.update(legacy, status='ignored')
        model_only = self.add('model-only', chat='model-only', decision='approve', ai_approved=True)
        self.update(model_only, status='sent')
        old = self.add('old-feedback')
        self.approve(old)
        self.update(old, decided_at=(self.now - timedelta(days=8)).isoformat())
        failure = self.now.strftime('%Y-%m-%d %H:%M:%S')
        old_failure = (self.now - timedelta(days=8)).strftime('%Y-%m-%d %H:%M:%S')
        (self.base / 'error.log').write_text(
            failure + ' AI 分析失败 TimeoutError()\n' +
            failure + ' AI 已连续失败 600 秒，改用关键词规则\n' +
            failure + ' something AI 分析失败\n' +
            failure + ' AI 分析失败汇总 10 次\n' +
            old_failure + ' AI 分析失败 old\n' +
            'not-timestamped AI 分析失败\n', encoding='utf-8')
        (self.base / 'error.log.1').write_text(failure + ' AI 分析失败 ValueError()\n', encoding='utf-8')
        metrics = self.queue.metrics()
        self.assertEqual(metrics['accepted'], 1)
        self.assertEqual(metrics['ignored'], 5)
        self.assertEqual(metrics['noise_ignored'], 2)
        self.assertEqual(metrics['legacy_ignored'], 1)
        self.assertAlmostEqual(metrics['adoption_rate'], 1 / 6)
        self.assertEqual(metrics['ai_failure_events'], 2)
        self.assertEqual(metrics['ignore_reasons'], {reason: 1 for reason in IGNORE_REASONS})
        self.assertEqual(len(metrics['daily']), 7)
        self.assertEqual(sum(day['accepted'] for day in metrics['daily']), 1)
        self.assertEqual(sum(day['ignored'] for day in metrics['daily']), 5)
        sources = {source['chat']: source for source in metrics['sources']}
        self.assertEqual(set(sources), {'source-a', 'source-b'})
        self.assertEqual(sources['source-a']['decisions'], 2)
        self.assertEqual(sources['source-a']['noise_ignored'], 1)
        self.assertEqual(sources['source-b']['decisions'], 4)
        encoded = json.dumps(metrics)
        self.assertNotIn('private-fixture-body', encoded)
        self.assertNotIn('人工确认事项', encoded)
        self.assertNotIn('人工测试事项', encoded)
        self.queue.decide(ignored[0], 'unignore', {})
        self.assertEqual(self.queue.metrics()['ignored'], 4)
        self.assertEqual(self.queue.metrics()['noise_ignored'], 1)

    def test_feedback_profiles_exclude_legacy_model_tags_and_non_noise_reasons(self):
        for index in range(22):
            legacy = self.add('legacy-' + str(index))
            self.update(legacy, status='ignored')
            model = self.add('model-' + str(index), decision='ignore', ignore_reason='not_mine')
            self.update(model, status='ignored')
            other = self.add('done-' + str(index))
            self.queue.decide(other, 'ignore', {'ignore_reason': 'done'})
        self.assertIsNone(demotion_reason({'chat': 'fixture-chat'}, preference_profiles(self.queue.items())))
        for index in range(20):
            noise = self.add('noise-' + str(index), chat='explicit-noise')
            self.queue.decide(noise, 'ignore', {'ignore_reason': 'not_mine'})
        self.assertIsNotNone(demotion_reason({'chat': 'explicit-noise'}, preference_profiles(self.queue.items())))
        metrics = self.queue.metrics()
        self.assertEqual(metrics['noise_ignored'], 20)
        self.assertEqual(metrics['ignored'], 42)
        self.assertEqual(metrics['legacy_ignored'], 44)

    def test_metrics_endpoint_is_read_only_and_preserves_host_and_csrf_guards(self):
        ident = self.add('endpoint')
        self.queue.decide(ident, 'ignore', {'ignore_reason': 'unclear'})
        before = (self.base / 'review.sqlite3').read_bytes()
        with mock.patch.object(review, 'PORT', 0), mock.patch.object(review, 'URL', ''), \
                mock.patch.object(review.secrets, 'token_urlsafe', return_value='fixture-csrf'):
            server = self.queue.start(str(self.base / 'history.html'))
            try:
                review.PORT = server.server_address[1]
                review.URL = 'http://127.0.0.1:%d/' % review.PORT
                def request(method, path, headers=None, data=None):
                    with closing(http.client.HTTPConnection('127.0.0.1', review.PORT, timeout=3)) as client:
                        client.request(method, path, body=data, headers=headers or {})
                        response = client.getresponse()
                        try:
                            payload = json.loads(response.read())
                        except ConnectionResetError:
                            payload = {}
                        return response.status, payload
                for _ in range(2):
                    status, metrics = request('GET', '/api/metrics')
                    self.assertEqual(status, 200)
                    self.assertEqual(metrics['ignored'], 1)
                status, tasks = request('GET', '/api/tasks')
                self.assertEqual(status, 200)
                self.assertEqual(len(tasks), 1)
                self.assertIn('digest_reason', tasks[0])
                self.assertEqual(request('GET', '/api/metrics', {'Host': 'attacker.invalid'})[0], 403)
                body = json.dumps({'id': ident, 'action': 'unignore'})
                self.assertEqual(request('POST', '/api/decide', {'Content-Type': 'application/json'}, body)[0], 403)
                self.assertEqual((self.base / 'review.sqlite3').read_bytes(), before)
                headers = {'Content-Type': 'application/json', 'Origin': review.URL.rstrip('/'),
                           'X-Review-Token': 'fixture-csrf'}
                self.assertEqual(request('POST', '/api/decide', headers, body)[0], 200)
                self.assertEqual(self.row(ident)['status'], 'pending')
                self.assertIsNone(self.row(ident)['decision'])
                status, health = request('GET', '/api/health')
                self.assertEqual(status, 200)
                self.assertIn('collector', health)
                self.assertEqual(request('GET', '/api/health', {'Host': 'attacker.invalid'})[0], 403)
                batch_body = json.dumps({'ids': [ident], 'ignore_reason': 'done'})
                self.assertEqual(request('POST', '/api/batch_ignore', {'Content-Type': 'application/json'}, batch_body)[0], 403)
                status, batch_res = request('POST', '/api/batch_ignore', headers, batch_body)
                self.assertEqual(status, 200)
                self.assertEqual(batch_res['changed'], 1)
                self.assertEqual(self.row(ident)['status'], 'ignored')
                status, cfg = request('GET', '/api/settings')
                self.assertEqual(status, 200)
                self.assertTrue(cfg['auto_ignore_duplicates'])
                self.assertFalse(cfg['auto_approve_high_confidence'])
                cfg_body = json.dumps({'auto_approve_high_confidence': True, 'auto_ignore_expired_days': 2})
                self.assertEqual(request('POST', '/api/settings', {'Content-Type': 'application/json'}, cfg_body)[0], 403)
                status, cfg_res = request('POST', '/api/settings', headers, cfg_body)
                self.assertEqual(status, 200)
                self.assertTrue(cfg_res['settings']['auto_approve_high_confidence'])
                self.assertEqual(cfg_res['settings']['auto_ignore_expired_days'], 2)
                self.assertEqual(request('POST', '/api/ai_audit', {'Content-Type': 'application/json'}, '{}')[0], 403)
            finally:
                server.shutdown()
                server.server_close()

    def test_add_ignored_and_auto_cleanup_expired(self):
        rec = {'chat': 'c1', 'title': 'Chat', 'body': 'dup', 'time': self.now.isoformat(timespec='seconds')}
        self.assertTrue(self.queue.add_ignored(rec, 'dup-key', '重复事项', 'duplicate', hint='自动去重'))
        self.assertEqual(self.row(hashlib.sha256(b'dup-key').hexdigest())['status'], 'ignored')
        expired = self.add('expired-item', due=(self.now - timedelta(days=3)).strftime('%Y-%m-%d'))
        future = self.add('future-item', due=(self.now + timedelta(days=3)).strftime('%Y-%m-%d'))
        cleaned = self.queue.auto_cleanup_expired(expired_days=1, now=self.now)
        self.assertEqual(cleaned, 1)
        self.assertEqual(self.row(expired)['status'], 'ignored')
        self.assertEqual(self.row(expired)['ignore_reason'], 'done')
        self.assertEqual(self.row(future)['status'], 'pending')
        settled = self.add('settled-item')
        self.queue.set_hint('settled-item', '对方的最新回复看起来事情已了结，可以考虑忽略')
        self.update(settled, created=(self.now - timedelta(days=2)).isoformat())
        self.assertEqual(self.queue.auto_cleanup_expired(expired_days=1, now=self.now), 1)
        self.assertEqual(self.row(settled)['status'], 'ignored')

    def test_settled_hint_folds_after_two_days_and_restores_cleanly(self):
        ident = self.add('settled-protected', urgent=True, due='2030-01-01')
        self.queue.set_hint('settled-protected', '对方的最新回复看起来事情已了结，可以考虑忽略')
        self.update(ident, created=(self.now - timedelta(days=3)).isoformat(), priority=4)
        item = next(row for row in self.queue.items() if row['id'] == ident)
        self.assertIsNotNone(item['digest_reason'])
        self.queue.decide(ident, 'restore', {})
        restored = next(row for row in self.queue.items() if row['id'] == ident)
        self.assertIsNone(restored['digest_reason'])

    def test_auto_reviewed_decisions_excluded_from_manual_metrics_and_profiles(self):
        manual = self.add('manual-accept', chat='c-auto')
        self.approve(manual)
        auto_ok = self.add('auto-accept', chat='c-auto', auto_reviewed=True)
        self.approve(auto_ok)
        for i in range(12):
            auto_ign = self.add(f'auto-ign-{i}', chat='c-auto', auto_reviewed=True)
            self.queue.decide(auto_ign, 'ignore', {'ignore_reason': 'not_mine'})
        metrics = self.queue.metrics(now=self.now)
        self.assertEqual(metrics['accepted'], 1)
        self.assertEqual(metrics['ignored'], 0)
        self.assertEqual(metrics['auto_accepted'], 1)
        self.assertEqual(metrics['auto_ignored'], 12)
        self.assertAlmostEqual(metrics['adoption_rate'], 1.0)
        self.assertIsNone(demotion_reason({'chat': 'c-auto'}, preference_profiles(self.queue.items(), now=self.now)))


if __name__ == '__main__':
    unittest.main()
