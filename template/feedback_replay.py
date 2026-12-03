"""Read-only historical routing evaluation, without model calls or live writes."""
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3

from review_policy import IGNORE_REASONS, demotion_reason, digest_reason, preference_profiles


def evaluate(items, now=None, days=7):
    """Replay source preferences using only decisions known before each candidate.

    This evaluates routing of recorded candidates, not a new model's accuracy.
    Accepted and ignored outcomes without explicit decision timestamps are unknown.
    """
    now = now or datetime.now()
    since = datetime.combine(now.date(), datetime.min.time()) - timedelta(days=days - 1)
    result = {'window_days': days, 'candidates': 0, 'would_digest': 0,
              'explicitly_reviewed': 0, 'accepted': 0, 'noise_ignored': 0,
              'accepted_would_digest': 0, 'noise_would_digest': 0,
              'unknown_outcomes': 0, 'current_backlog_digest': 0}
    for item in items:
        if digest_reason(item, now=now):
            result['current_backlog_digest'] += 1
        try:
            created = datetime.fromisoformat(item['created'])
            if created.tzinfo:
                created = created.astimezone().replace(tzinfo=None)
        except (KeyError, TypeError, ValueError):
            continue
        if not since <= created <= now:
            continue
        result['candidates'] += 1
        record = item.get('record') or {}
        try:
            record = json.loads(record) if isinstance(record, str) else dict(record)
        except (TypeError, ValueError):
            record = {}
        # Never train on this candidate's own outcome or future decisions.
        training = [old for old in items if old.get('id') != item.get('id')]
        profiles = preference_profiles(training, now=created)
        # Old payloads did not record VIP/@ protection. Abstain rather than
        # treating missing provenance as permission to suppress a real request.
        folded = bool('review_protected' in record and demotion_reason(record, profiles))
        result['would_digest'] += folded
        decision = item.get('decision')
        try:
            decided = datetime.fromisoformat(item.get('decided_at') or '')
            if decided.tzinfo:
                decided = decided.astimezone().replace(tzinfo=None)
        except (TypeError, ValueError):
            decided = None
        if (decided is not None and decided <= now and
                (decision == 'approve' or decision == 'ignore' and item.get('ignore_reason') in IGNORE_REASONS)):
            result['explicitly_reviewed'] += 1
            if decision == 'approve':
                result['accepted'] += 1
                result['accepted_would_digest'] += folded
            elif item.get('ignore_reason') in ('not_mine', 'unclear'):
                result['noise_ignored'] += 1
                result['noise_would_digest'] += folded
        else:
            result['unknown_outcomes'] += 1
    profiles = preference_profiles(items, now=now)
    result.update(learned_chats=len(profiles['chats']), learned_senders=len(profiles['senders']),
                  note='仅回放已记录候选的本地路由；不重新调用模型，不代表准确率或漏报率。历史无原因的忽略不训练，缺少保护标记的旧候选不模拟降级。')
    return result


def report(base, now=None):
    path = Path(base) / 'review.sqlite3'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        items = [dict(row) for row in db.execute('SELECT * FROM candidates')]
    return evaluate(items, now=now)
