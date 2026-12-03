"""Local, reversible review routing from explicit human feedback only."""
from collections import defaultdict
from datetime import datetime, timedelta
import json
import os

IGNORE_REASONS = {
    'not_mine': '不是我的事',
    'done': '已经处理',
    'duplicate': '重复事项',
    'unclear': '信息不清楚',
    'other': '其他',
}
DEFAULT_SETTINGS = {
    'auto_ignore_duplicates': True,
    'auto_ignore_expired_days': 1,
    'auto_approve_high_confidence': False,
}
NOISE_REASONS = frozenset(('not_mine', 'unclear'))
FEEDBACK_DAYS = 30
MIN_DECISIONS = 10
MIN_NOISE = 9
BACKLOG_DAYS = 3
SETTLED_DAYS = 2


def _record(item):
    value = item.get('record', {})
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        return None


def digest_reason(item, now=None):
    """Derive a view, never a deletion or an approval. Errors remain actionable."""
    if item.get('status') != 'pending':
        return None
    record = _record(item)
    restored = _time(record.get('review_restored_at'))
    now_dt = now or datetime.now()
    hint = item.get('hint') or ''
    created_raw = _time(item.get('created'))
    if ('已了结' in hint and restored is None
            and created_raw and created_raw < now_dt - timedelta(days=SETTLED_DAYS)):
        return '对方回复看起来已了结且超过两天未处理，已收拢；原事项完整保留'
    if (record.get('urgent') or record.get('review_protected') or record.get('from_self') is True
            or item.get('priority') == 4 or item.get('due') or record.get('due')):
        return None
    if record.get('review_digest') and restored is None:
        return str(record['review_digest'])
    created = restored or created_raw
    if created and created < now_dt - timedelta(days=BACKLOG_DAYS):
        return '超过三天未处理，已收拢；原事项完整保留'
    return None


def preference_profiles(items, now=None):
    """Last 10 qualifying decisions within 30 days; >=9 must be explicit noise.

    Old unreasoned ignores, completion and duplicates do not train this policy.
    A recent manual promotion vetoes demotion for its chat and sender. Sender
    preferences are scoped to the conversation, never inferred from display names.
    """
    now = now or datetime.now()
    cutoff = now - timedelta(days=FEEDBACK_DAYS)
    samples = {'chats': defaultdict(list), 'senders': defaultdict(list)}
    veto = {'chats': set(), 'senders': set()}
    for item in items:
        record = _record(item)
        chat, sender = record.get('chat'), record.get('sender_id')
        if not isinstance(chat, str) or not chat or chat.startswith('unknown:'):
            continue
        keys = [('chats', chat)]
        if isinstance(sender, str) and sender:
            keys.append(('senders', chat + '\x00' + sender))
        promoted = _time(item.get('promoted_at'))
        if promoted and cutoff <= promoted <= now:
            for kind, key in keys:
                veto[kind].add(key)
        if record.get('auto_reviewed') is True:
            continue
        decided = _time(item.get('decided_at'))
        if not decided or not cutoff <= decided <= now:
            continue
        decision = item.get('decision')
        if decision != 'approve' and not (decision == 'ignore' and item.get('ignore_reason') in NOISE_REASONS):
            continue
        for kind, key in keys:
            samples[kind][key].append((decided, decision))
    profiles = {'chats': {}, 'senders': {}}
    for kind, sources in samples.items():
        for key, history in sources.items():
            recent = sorted(history, reverse=True)[:MIN_DECISIONS]
            noise = sum(decision == 'ignore' for _, decision in recent)
            if len(recent) >= MIN_DECISIONS and noise >= MIN_NOISE and key not in veto[kind]:
                profiles[kind][key] = {'decisions': len(recent), 'noise': noise,
                                       'accepted': len(recent) - noise}
    return profiles


def demotion_reason(record, profiles):
    """Protect explicit requests and commitments even from a learned noisy source."""
    if (record.get('review_protected') or record.get('urgent') or record.get('due')
            or record.get('from_self') is True):
        return None
    chat, sender = record.get('chat'), record.get('sender_id')
    if not isinstance(chat, str) or not chat or chat.startswith('unknown:'):
        return None
    if isinstance(sender, str) and sender and chat + '\x00' + sender in profiles['senders']:
        return '该发送人在此会话的近期明确反馈以无关或不清楚为主，先收拢到摘要'
    if chat in profiles['chats']:
        return '该会话的近期明确反馈以无关或不清楚为主，先收拢到摘要'
    return None


def _clean_settings(raw, base_settings=None):
    merged = dict(DEFAULT_SETTINGS if base_settings is None else base_settings)
    if not isinstance(raw, dict):
        return merged
    for key in ('auto_ignore_duplicates', 'auto_approve_high_confidence'):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f'{key} 必须为布尔值')
            merged[key] = raw[key]
    if 'auto_ignore_expired_days' in raw:
        val = raw['auto_ignore_expired_days']
        if isinstance(val, bool) or not isinstance(val, int) or not 0 <= val <= 30:
            raise ValueError('auto_ignore_expired_days 必须为 0–30 的整数')
        merged['auto_ignore_expired_days'] = val
    return merged


def load_settings(base):
    path = os.path.join(str(base), 'review_settings.json')
    try:
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
        return _clean_settings(raw)
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)


def save_settings(base, updates):
    if not isinstance(updates, dict):
        raise ValueError('设置格式无效')
    current = load_settings(base)
    cleaned = _clean_settings(updates, current)
    path = os.path.join(str(base), 'review_settings.json')
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cleaned, f, ensure_ascii=False, indent=2)
        f.write('\n')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return cleaned
