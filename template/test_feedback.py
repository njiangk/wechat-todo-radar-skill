"""Artificial feedback; no network, model calls, or personal source databases."""
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from feedback_replay import evaluate
from review import ReviewQueue
from review_policy import demotion_reason, digest_reason, preference_profiles
import watcher as w


class FeedbackPolicyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 12, 12)

    def feedback(self, count=10, reason='not_mine', chat='group@chatroom', sender='peer'):
        return [{'id': str(i), 'record': {'chat': chat, 'sender_id': sender},
                 'decision': 'ignore', 'ignore_reason': reason,
                 'decided_at': (self.now - timedelta(minutes=i + 1)).isoformat()}
                for i in range(count)]

    def test_legacy_completion_duplicates_and_small_samples_do_not_suppress(self):
        for rows in (self.feedback(9), self.feedback(reason='done'),
                     self.feedback(reason='duplicate'), self.feedback(reason='other'),
                     [dict(r, decided_at=None) for r in self.feedback(50)]):
            with self.subTest(sample=rows[0]):
                self.assertIsNone(demotion_reason({'chat': 'group@chatroom'}, preference_profiles(rows, self.now)))

    def test_explicit_noise_is_scoped_and_recent_promotions_veto_it(self):
        rows = self.feedback()
        profiles = preference_profiles(rows, self.now)
        candidate = {'chat': 'group@chatroom', 'sender_id': 'peer'}
        self.assertIsNotNone(demotion_reason(candidate, profiles))
        self.assertIsNone(demotion_reason({'chat': 'other@chatroom', 'sender_id': 'peer'}, profiles))
        promoted = {'id': 'correction', 'record': candidate, 'promoted_at': self.now.isoformat()}
        self.assertIsNone(demotion_reason(candidate, preference_profiles(rows + [promoted], self.now)))

    def test_recent_acceptances_restore_normal_routing_and_future_feedback_is_ignored(self):
        rows = self.feedback()
        for i in range(2):
            rows.append({'id': 'accepted' + str(i), 'record': {'chat': 'group@chatroom'},
                         'decision': 'approve', 'decided_at': (self.now - timedelta(seconds=i)).isoformat()})
        self.assertIsNone(demotion_reason({'chat': 'group@chatroom'}, preference_profiles(rows, self.now)))
        future = [dict(r, decided_at=(self.now + timedelta(days=1)).isoformat()) for r in self.feedback()]
        self.assertFalse(preference_profiles(future, self.now)['chats'])

    def test_protected_requests_never_follow_noisy_source(self):
        profiles = preference_profiles(self.feedback(), self.now)
        for guard in ({'urgent': True}, {'due': '2026-11-13'}, {'from_self': True}, {'review_protected': True}):
            with self.subTest(guard=guard):
                self.assertIsNone(demotion_reason(dict(chat='group@chatroom', **guard), profiles))
        old = {'status': 'pending', 'created': '2026-11-01T10:00:00', 'priority': 3, 'record': {}}
        self.assertIsNotNone(digest_reason(old, self.now))
        for protection in ({'status': 'error'}, {'priority': 4}, {'due': '2026-11-01'},
                           {'record': {'review_protected': True}}, {'record': {'from_self': True}},
                           {'record': {'review_restored_at': self.now.isoformat()}}):
            self.assertIsNone(digest_reason(dict(old, **protection), self.now))

    def test_replay_does_not_learn_from_later_decisions_or_own_outcome(self):
        candidates = self.feedback()
        for row in candidates:
            row['created'] = '2026-11-11T09:00:00'
        future_decisions = [dict(r, decided_at='2026-11-12T11:00:00') for r in candidates]
        target = {'id': 'target', 'created': '2026-11-12T10:00:00', 'status': 'sent',
                  'record': {'chat': 'group@chatroom', 'review_protected': False},
                  'decision': 'approve', 'decided_at': '2026-11-12T11:30:00'}
        before = evaluate(future_decisions + [target], self.now)
        self.assertEqual(before['accepted_would_digest'], 0)
        earlier = [dict(r, decided_at='2026-11-11T10:00:00') for r in candidates]
        after = evaluate(earlier + [target], self.now)
        self.assertEqual(after['accepted_would_digest'], 1)
        legacy_target = dict(target, record={'chat': 'group@chatroom'})
        self.assertEqual(evaluate(earlier + [legacy_target], self.now)['accepted_would_digest'], 0)

    def test_settlement_preserves_learned_candidates_without_individual_notification(self):
        with tempfile.TemporaryDirectory(prefix='feedback-settlement-') as folder:
            base = Path(folder)
            (base / 'logs').mkdir()
            queue = ReviewQueue(folder)
            with closing(queue.connect()) as db, db:
                for i, row in enumerate(self.feedback()):
                    key = 'old' + str(i)
                    db.execute('INSERT INTO candidates(id,task_key,record,title,priority,status,created,decision,decided_at,ignore_reason) VALUES(?,?,?,?,?,?,?,?,?,?)',
                               (key, key, json.dumps(row['record']), '已审核人工资料', 3, 'ignored',
                                '2026-11-11T10:00:00', row['decision'], row['decided_at'], row['ignore_reason']))
            message = {'id': 'new', 'chat': 'group@chatroom', 'sender_id': 'peer',
                       'title': '人工测试群', 'subtitle': '测试发送人', 'body': '测试发送人: 请提交材料',
                       'ts': self.now.timestamp(), 'time': self.now.strftime('%Y-%m-%d %H:%M:%S'),
                       'from_self': False, 'rule_level': None, 'rule_hit': None}
            task = {'msgs': [message], 'kind': 'ai', 'title': '提交材料', 'due': None,
                    'urgent': False, 'unresolved': False, 'reason': '人工资料'}
            kw = {name: [] for name in w.SECTIONS.values()}
            state = {'pending': [message]}
            with mock.patch.multiple(w, REVIEW=queue, LOGDIR=str(base/'logs'), TODOIST_PENDING=str(base/'pending.jsonl'), NOW=lambda:self.now), \
                    mock.patch.object(w, 'notify') as notify:
                w.settle([message], state, kw, {}, ([task], set(), [], set()))
            self.assertEqual(state['pending'], [])
            new = next(item for item in queue.items() if item['task_key'] == w.key_of(message))
            self.assertEqual(new['status'], 'pending')
            self.assertIn('review_digest', json.loads(new['record']))
            notify.assert_not_called()
            self.assertIn('请提交材料', (base/'logs'/'2026-11-12.jsonl').read_text())
            queue.decide(new['id'], 'restore', {})
            self.assertIsNone(next(item for item in queue.items() if item['id'] == new['id'])['digest_reason'])


if __name__ == '__main__':
    unittest.main()
