"""Persistent, local-only review queue. Approval is required before any send."""
from contextlib import closing
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from review_policy import IGNORE_REASONS, digest_reason, load_settings, save_settings

PORT = 18765
URL = 'http://127.0.0.1:%d/' % PORT


class ReviewQueue:
    def __init__(self, base):
        self.base = base
        self.path = os.path.join(base, 'review.sqlite3')
        self.send_lock = threading.Lock()
        self.wake = threading.Event()
        self.project_lock = threading.Lock()
        self.projects = []
        self.project_error = None
        self.audit_lock = threading.Lock()
        self.audit_state = {'running': False, 'last_run': None, 'last_result': None, 'last_error': None}
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS candidates (id TEXT PRIMARY KEY, task_key TEXT UNIQUE NOT NULL, record TEXT NOT NULL, title TEXT NOT NULL, due TEXT, priority INTEGER NOT NULL, status TEXT NOT NULL DEFAULT "pending", task_id TEXT, error TEXT, created TEXT NOT NULL, project_id TEXT)')
            cols = {r[1] for r in db.execute('PRAGMA table_info(candidates)')}
            if 'project_id' not in cols:
                db.execute('ALTER TABLE candidates ADD COLUMN project_id TEXT')
            for col in ('followup', 'hint', 'ignore_reason', 'decided_at', 'decision', 'promoted_at'):
                if col not in cols:
                    db.execute('ALTER TABLE candidates ADD COLUMN %s TEXT' % col)
        os.chmod(self.path, 0o600)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def add(self, record, key, title):
        ident = hashlib.sha256(key.encode()).hexdigest()
        with closing(self.connect()) as db, db:
            cur = db.execute('INSERT OR IGNORE INTO candidates (id,task_key,record,title,due,priority,created) VALUES (?,?,?,?,?,?,?)',
                             (ident, key, json.dumps(record, ensure_ascii=False), title, record.get('due'), 4 if record.get('urgent') else 3, datetime.now().isoformat(timespec='seconds')))
            return cur.rowcount == 1

    def add_ignored(self, record, key, title, reason, hint=None):
        if reason not in IGNORE_REASONS:
            raise ValueError('请选择有效的忽略原因')
        ident = hashlib.sha256(key.encode()).hexdigest()
        stamp = datetime.now().isoformat(timespec='seconds')
        with closing(self.connect()) as db, db:
            cur = db.execute(
                'INSERT OR IGNORE INTO candidates (id,task_key,record,title,due,priority,status,created,decision,decided_at,ignore_reason,hint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (ident, key, json.dumps(record, ensure_ascii=False), title, record.get('due'),
                 4 if record.get('urgent') else 3, 'ignored', stamp, 'ignore', stamp, reason, hint))
            return cur.rowcount == 1

    @staticmethod
    def _with_auto_reviewed(raw_record):
        try:
            rec = json.loads(raw_record) if raw_record else {}
        except (TypeError, ValueError):
            rec = {}
        if not isinstance(rec, dict):
            rec = {}
        rec['auto_reviewed'] = True
        return json.dumps(rec, ensure_ascii=False)

    def auto_cleanup_expired(self, expired_days=1, now=None):
        if isinstance(expired_days, bool) or not isinstance(expired_days, int) or expired_days <= 0:
            return 0
        now_dt = now or datetime.now()
        cutoff = (now_dt - timedelta(days=expired_days)).strftime('%Y-%m-%d')
        settled_cutoff = (now_dt - timedelta(days=expired_days)).isoformat(timespec='seconds')
        stamp = now_dt.isoformat(timespec='seconds')
        changed = 0
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            due_rows = db.execute(
                'SELECT id, record, hint FROM candidates '
                'WHERE status="pending" AND due IS NOT NULL AND due!="" AND substr(due,1,10)<?',
                (cutoff,)).fetchall()
            for r in due_rows:
                hint = r['hint'] or ''
                if not hint:
                    new_hint = '自动清理：截止日期已过'
                elif '自动清理：截止日期已过' in hint:
                    new_hint = hint
                else:
                    new_hint = hint + '；自动清理：截止日期已过'
                db.execute(
                    'UPDATE candidates SET status="ignored",error=NULL,decision="ignore",decided_at=?,ignore_reason="done",hint=?,record=? WHERE id=?',
                    (stamp, new_hint, self._with_auto_reviewed(r['record']), r['id']))
                changed += 1
            settled_rows = db.execute(
                'SELECT id, record, hint FROM candidates WHERE status="pending" AND hint LIKE "%已了结%" AND created<?',
                (settled_cutoff,)).fetchall()
            for r in settled_rows:
                hint = r['hint'] or ''
                new_hint = hint if '自动清理：对方回复已了结' in hint else (hint + '；自动清理：对方回复已了结')
                db.execute(
                    'UPDATE candidates SET status="ignored",error=NULL,decision="ignore",decided_at=?,ignore_reason="done",hint=?,record=? WHERE id=?',
                    (stamp, new_hint, self._with_auto_reviewed(r['record']), r['id']))
                changed += 1
        return changed

    def items(self):
        with closing(self.connect()) as db:
            rows = [dict(r) for r in db.execute('SELECT * FROM candidates ORDER BY created DESC, rowid DESC')]
        now = datetime.now()
        for row in rows:
            row['digest_reason'] = digest_reason(row, now=now)
        return rows

    # ---------- 上下文分析：按会话取回已有事项，供 AI 并入 ----------

    def open_items(self, chat, days=3, limit=8):
        """同一会话最近 days 天的事项（待审核、已发送、已忽略都给），供 AI 判断新消息是不是同一件事。"""
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec='seconds')
        out = []
        with closing(self.connect()) as db:
            rows = db.execute('SELECT id,task_key,record,title,status,created FROM candidates WHERE created>=? '
                              'ORDER BY created DESC, rowid DESC', (cutoff,)).fetchall()
        for r in rows:
            try:
                rec = json.loads(r['record'])
            except ValueError:
                continue
            if rec.get('chat') != chat:
                continue
            out.append({'task_key': r['task_key'], 'title': r['title'], 'status': r['status'],
                        'time': rec.get('time', r['created']), 'body': rec.get('body', '')})
            if len(out) >= limit:
                break
        return list(reversed(out))

    def append(self, task_key, msgs, title=None, *, protect=False):
        """把后续消息并入已有事项。待审核/发送失败：追加原话，可改标题；已发送/已忽略：只记后续消息，不改 Todoist。
        返回状态字符串，事项不存在返回 None。"""
        lines = ['  %s %s' % (m['time'][11:16], m.get('body') or '') for m in msgs]
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id,record,status,followup FROM candidates WHERE task_key=?', (task_key,)).fetchone()
            if row is None:
                return None
            if row['status'] in ('pending', 'error'):
                rec = json.loads(row['record'])
                if protect:
                    rec.pop('review_digest', None)
                    rec['review_protected'] = True
                desc = rec.get('task_desc') or ''
                if '\n后续消息：\n' in '\n' + desc:
                    # 已有「后续消息」段：插到这一段末尾（它后面可能还有「截止：」等行）
                    head, _, tail = desc.partition('后续消息：\n')
                    seg, rest = [], []
                    for l in tail.split('\n'):
                        (seg if (not rest and (l.startswith('  ') or not l.strip())) else rest).append(l)
                    desc = head + '后续消息：\n' + '\n'.join([l for l in seg if l.strip()] + lines + rest)
                else:
                    desc = desc + ('\n' if desc else '') + '后续消息：\n' + '\n'.join(lines)
                rec['task_desc'] = desc.rstrip('\n')
                if title:
                    rec['task_content'] = title
                    db.execute('UPDATE candidates SET record=?,title=?,hint=CASE WHEN hint LIKE "指代不明%" THEN NULL ELSE hint END WHERE id=?',
                               (json.dumps(rec, ensure_ascii=False), title, row['id']))
                else:
                    db.execute('UPDATE candidates SET record=? WHERE id=?', (json.dumps(rec, ensure_ascii=False), row['id']))
            else:
                fu = (row['followup'] or '') + ('\n' if row['followup'] else '') + '\n'.join(lines)
                db.execute('UPDATE candidates SET followup=? WHERE id=?', (fu[-4000:], row['id']))
            return row['status']

    def set_hint(self, task_key, hint):
        """给事项挂一条提示（如「对方已回复好的，可能已解决」「指代不明」），只在审核页显示。"""
        with closing(self.connect()) as db, db:
            db.execute('UPDATE candidates SET hint=? WHERE task_key=?', (hint, task_key))

    @staticmethod
    def message_key(m):
        return 'weak:' + str(m['id'])

    def weak_items(self):
        """Read recent weak messages, without modifying or copying the source log."""
        logdir = os.path.join(self.base, 'logs')
        if not os.path.isdir(logdir):
            return []
        with closing(self.connect()) as db:
            existing = {r[0] for r in db.execute('SELECT task_key FROM candidates')}
        records = {}
        cutoff = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
        for fn in sorted(os.listdir(logdir)):
            if not fn.endswith('.jsonl') or fn[:10] < cutoff:
                continue
            with open(os.path.join(logdir, fn), encoding='utf-8') as f:
                for line in f:
                    try:
                        m = json.loads(line)
                        key = self.message_key(m)
                        if m.get('level') == 'weak' and key not in existing:
                            records[key] = dict(m, key=key)
                    except (ValueError, KeyError, TypeError):
                        continue
        return sorted(records.values(), key=lambda m: m['time'], reverse=True)

    def promote(self, key):
        if not isinstance(key, str):
            raise ValueError('消息标识无效')
        with closing(self.connect()) as db:
            row = db.execute('SELECT id FROM candidates WHERE task_key=?', (key,)).fetchone()
        if row:
            return row['id']
        m = next((r for r in self.weak_items() if r['key'] == key), None)
        if m is None:
            with closing(self.connect()) as db:
                row = db.execute('SELECT id FROM candidates WHERE task_key=?', (key,)).fetchone()
            if row:
                return row['id']
            raise ValueError('消息已过期，请刷新清单')
        m['task_desc'] = '通知内容：\n' + (m.get('body') or '（无正文）') + '\n\n判断依据：' + (m.get('hit') or 'AI 判断为可能相关')
        ident = hashlib.sha256(key.encode()).hexdigest()
        now = datetime.now().isoformat(timespec='seconds')
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO candidates (id,task_key,record,title,due,priority,created,promoted_at) VALUES (?,?,?,?,?,?,?,?)',
                       (ident, key, json.dumps(m, ensure_ascii=False), m.get('body') or '请核实微信事项',
                        m.get('due'), 4 if m.get('urgent') else 3, now, now))
        return ident

    def load_projects(self, token):
        import urllib.request
        with self.project_lock:
            if self.projects:
                return self.projects
            if not token:
                self.project_error = '未配置 Todoist 凭据'
                return []
            try:
                rows, cursor = [], None
                while True:
                    import urllib.parse
                    url = 'https://api.todoist.com/api/v1/projects?limit=200'
                    if cursor:
                        url += '&cursor=' + urllib.parse.quote(cursor)
                    req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token})
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as response:
                        data = json.load(response)
                    rows.extend(data.get('results', []))
                    cursor = data.get('next_cursor')
                    if not cursor:
                        break
                self.projects = [{'id': str(p['id']), 'name': p['name'], 'inbox': bool(p.get('is_inbox_project'))} for p in rows if not p.get('is_archived') and not p.get('is_deleted')]
                self.project_error = None
            except Exception:
                self.project_error = '项目列表暂不可用，可以保留原有归类规则，或稍后重试'
            return self.projects

    def decide(self, ident, action, data):
        if action not in ('approve', 'ignore', 'unignore', 'restore'):
            raise ValueError('未知操作')
        reason = data.get('ignore_reason')
        if action == 'ignore' and (not isinstance(reason, str) or reason not in IGNORE_REASONS):
            raise ValueError('请选择有效的忽略原因')
        now = datetime.now()
        stamp = now.isoformat(timespec='seconds')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM candidates WHERE id=?', (ident,)).fetchone()
            if row is None:
                raise ValueError('事项不存在')
            if action == 'unignore':
                if row['status'] == 'ignored':
                    db.execute('UPDATE candidates SET status="pending",error=NULL,decision=NULL,decided_at=NULL,ignore_reason=NULL WHERE id=?', (ident,))
                return
            if action == 'restore':
                if row['status'] == 'pending' and digest_reason(dict(row), now=now):
                    record = json.loads(row['record'])
                    learned = bool(record.pop('review_digest', None))
                    record['review_restored_at'] = stamp
                    db.execute('UPDATE candidates SET record=?,promoted_at=CASE WHEN ? THEN COALESCE(promoted_at,?) ELSE promoted_at END WHERE id=?',
                               (json.dumps(record, ensure_ascii=False), learned, stamp, ident))
                return
            if row['status'] not in ('pending', 'error'):
                return
            if action == 'ignore':
                db.execute('UPDATE candidates SET status="ignored",error=NULL,decision="ignore",decided_at=?,ignore_reason=? WHERE id=?', (stamp, reason, ident))
                return
            title = data.get('title')
            if not isinstance(title, str) or not 1 <= len(title.strip()) <= 500:
                raise ValueError('标题需为 1–500 字')
            due = data.get('due') or None
            if due:
                try:
                    fmt = '%Y-%m-%dT%H:%M' if 'T' in due else '%Y-%m-%d'
                    parsed = datetime.strptime(due, fmt)
                    if parsed.strftime(fmt) != due:
                        raise ValueError()
                except (TypeError, ValueError):
                    raise ValueError('截止日期无效')
            priority = data.get('priority')
            if type(priority) is not int or priority not in (1, 2, 3, 4):
                raise ValueError('优先级无效')
            project = data.get('project_id') or None
            if project and project not in {p['id'] for p in self.projects}:
                raise ValueError('请选择已加载的 Todoist 项目')
            db.execute('UPDATE candidates SET title=?,due=?,priority=?,project_id=?,status="approved",error=NULL,decision="approve",decided_at=?,ignore_reason=NULL WHERE id=?',
                       (title.strip(), due, priority, project, stamp, ident))
        self.wake.set()

    def batch_ignore(self, idents, reason):
        if not isinstance(reason, str) or reason not in IGNORE_REASONS:
            raise ValueError('请选择有效的忽略原因')
        if not isinstance(idents, list) or not 1 <= len(idents) <= 200 or not all(isinstance(i, str) and i for i in idents):
            raise ValueError('批量忽略的事项列表无效')
        unique = list(dict.fromkeys(idents))
        stamp = datetime.now().isoformat(timespec='seconds')
        changed = 0
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for i in range(0, len(unique), 100):
                chunk = unique[i:i + 100]
                marks = ','.join('?' for _ in chunk)
                cur = db.execute(
                    'UPDATE candidates SET status="ignored",error=NULL,decision="ignore",decided_at=?,ignore_reason=? '
                    f'WHERE id IN ({marks}) AND status IN ("pending","error")',
                    (stamp, reason, *chunk))
                changed += cur.rowcount
        return changed

    @staticmethod
    def _read_json(path):
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def health(self):
        """Return bounded operational health metadata without message bodies or secrets."""
        state = self._read_json(os.path.join(self.base, 'state.json'))
        source = state.get('source_status')
        source = source if isinstance(source, dict) else {}
        weixin = self._read_json(os.path.join(self.base, 'weixin_status.json'))
        outbox = weixin.get('outbox')
        outbox = outbox if isinstance(outbox, dict) else {}
        hermes = self._read_json(os.path.join(self.base, 'hermes-update-status.json'))
        dropped = source.get('dropped_tables')
        return {
            'collector': {
                'last_ok': state.get('last_ok'),
                'fail_since': state.get('fail_since'),
                'ai_fail_since': state.get('ai_fail_since'),
                'source_error': source.get('error'),
                'last_poll': source.get('last_poll'),
                'pending_count': len(state.get('pending', [])) if isinstance(state.get('pending'), list) else 0,
                'dropped_tables_count': len(dropped) if isinstance(dropped, list) else 0,
            },
            'weixin': {
                'present': bool(weixin),
                'connected': bool(weixin.get('connected')),
                'waiting_for_first_message': bool(weixin.get('waiting_for_first_message')),
                'notifications_enabled': weixin.get('notifications_enabled', True),
                'last_error': weixin.get('last_error'),
                'outbox_pending': outbox.get('pending', 0) if isinstance(outbox.get('pending'), int) else 0,
                'outbox_uncertain': outbox.get('uncertain', 0) if isinstance(outbox.get('uncertain'), int) else 0,
            },
            'hermes': {
                'installed': hermes.get('installed'),
                'latest': hermes.get('latest'),
                'update_available': bool(hermes.get('update_available')),
            },
            'settings': load_settings(self.base),
            'ai_audit': dict(self.audit_state),
        }

    def start_ai_audit(self):
        with self.audit_lock:
            if self.audit_state['running']:
                return False
            self.audit_state.update(running=True, last_error=None)

        def runner():
            try:
                import auto_audit
                allow_approve = bool(load_settings(self.base).get('auto_approve_high_confidence', False))
                res = auto_audit.run_triage(base=self.base, apply=True, allow_approve=allow_approve)
                with self.audit_lock:
                    self.audit_state.update(
                        running=False,
                        last_run=datetime.now().isoformat(timespec='seconds'),
                        last_result={'applied_approve': res['applied_approve'], 'applied_ignore': res['applied_ignore'],
                                     'after_active_pending': res['after_active_pending']},
                        last_error=None,
                    )
            except Exception as exc:
                with self.audit_lock:
                    self.audit_state.update(running=False, last_error=type(exc).__name__)

        threading.Thread(target=runner, daemon=True, name='review-ai-audit').start()
        return True

    @staticmethod
    def _timestamp(value):
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed

    def metrics(self, now=None):
        """Current manual feedback over seven local calendar days; never model accuracy."""
        now = now or datetime.now()
        since = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
        daily = {(since + timedelta(days=i)).date().isoformat():
                 {'date': (since + timedelta(days=i)).date().isoformat(), 'accepted': 0, 'ignored': 0, 'promoted': 0}
                 for i in range(7)}
        result = {'window_days': 7, 'since': since.isoformat(timespec='seconds'),
                  'accepted': 0, 'ignored': 0, 'auto_accepted': 0, 'auto_ignored': 0,
                  'noise_ignored': 0, 'legacy_ignored': 0,
                  'adoption_rate': None, 'promoted': 0, 'active_pending': 0, 'digest_pending': 0,
                  'ignore_reasons': {reason: 0 for reason in IGNORE_REASONS},
                  'daily': list(daily.values()), 'sources': [], 'ai_failure_events': 0}
        sources = {}
        with closing(self.connect()) as db:
            rows = [dict(row) for row in db.execute('SELECT * FROM candidates')]
        for row in rows:
            if row['status'] in ('pending', 'error'):
                result['digest_pending' if digest_reason(row, now=now) else 'active_pending'] += 1
            promoted = self._timestamp(row['promoted_at'])
            if promoted is not None and since <= promoted <= now:
                result['promoted'] += 1
                daily[promoted.date().isoformat()]['promoted'] += 1
            decided = self._timestamp(row['decided_at'])
            reason = row['ignore_reason']
            reasoned_ignore = row['decision'] == 'ignore' and reason in IGNORE_REASONS and decided is not None
            if row['status'] == 'ignored' and not reasoned_ignore:
                # These historical decisions have no reliable event time or label.
                result['legacy_ignored'] += 1
            if decided is None or not since <= decided <= now:
                continue
            if row['decision'] == 'approve':
                field = 'accepted'
            elif reasoned_ignore:
                field = 'ignored'
            else:
                continue
            try:
                record = json.loads(row['record'])
            except (TypeError, ValueError):
                record = {}
            if not isinstance(record, dict):
                record = {}
            if record.get('auto_reviewed') is True:
                result['auto_' + field] += 1
                continue
            result[field] += 1
            daily[decided.date().isoformat()][field] += 1
            chat = str(record.get('chat') or '')
            source = sources.setdefault(chat, {'chat': chat, 'title': str(record.get('title') or chat),
                                               'accepted': 0, 'ignored': 0, 'noise_ignored': 0, 'decisions': 0})
            source[field] += 1
            source['decisions'] += 1
            if field == 'ignored':
                result['ignore_reasons'][reason] += 1
                if reason in ('not_mine', 'unclear'):
                    result['noise_ignored'] += 1
                    source['noise_ignored'] += 1
        denominator = result['accepted'] + result['ignored']
        if denominator:
            result['adoption_rate'] = result['accepted'] / denominator
        result['sources'] = sorted(sources.values(), key=lambda source: (-source['decisions'], source['chat']))
        failure_line = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) AI 分析失败(?:\s|$)')
        for filename in ('error.log', 'error.log.1'):
            try:
                with open(os.path.join(self.base, filename), encoding='utf-8', errors='replace') as log:
                    for line in log:
                        match = failure_line.match(line)
                        if match:
                            timestamp = self._timestamp(match[1])
                            if timestamp is not None and since <= timestamp <= now:
                                result['ai_failure_events'] += 1
            except FileNotFoundError:
                pass
        return result

    def dispatch(self, send, sent, token):
        if not token:
            with closing(self.connect()) as db, db:
                db.execute('UPDATE candidates SET status=?,error=? WHERE status=?', ('error', '未配置 Todoist 凭据，请配置后重新确认', 'approved'))
            return
        # HTTP approval wakes the sender immediately; the review service retries with the same lock.
        with self.send_lock:
            with closing(self.connect()) as db:
                rows = [dict(r) for r in db.execute('SELECT * FROM candidates WHERE status="approved" ORDER BY created')]
            for r in rows:
                record = json.loads(r['record'])
                record.update(task_key=r['task_key'], task_content=r['title'], task_desc=record.get('task_desc') or '通知内容：' + (record.get('body') or ''), due=r['due'], reviewed_priority=r['priority'], reviewed_project_id=r['project_id'], review_approved=True)
                try:
                    ok = send(record, sent, token)
                    error = None if ok else record.get('send_error') or 'Todoist 添加失败，请检查网络后重新确认'
                except Exception:
                    ok, error = False, 'Todoist 添加失败，请检查错误日志后重新确认'
                with closing(self.connect()) as db, db:
                    db.execute('UPDATE candidates SET status=?,task_id=?,error=? WHERE id=? AND status="approved"', ('sent' if ok else 'error', sent.get(r['task_key']), error, r['id']))

    def start(self, history, sender=None, token_getter=None, projects_loader=None):
        csrf = secrets.token_urlsafe(32)
        queue = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, data, content_type='application/json; charset=utf-8'):
                body = json.dumps(data, ensure_ascii=False) if content_type.startswith('application/json') else data
                self.send_response(code)
                self.send_header('Content-Type', content_type)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'DENY')
                self.end_headers()
                try:
                    self.wfile.write(body.encode())
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def allowed(self):
                return self.headers.get('Host') == '127.0.0.1:%d' % PORT

            def do_GET(self):
                if not self.allowed():
                    return self.reply(403, {})
                if self.path == '/api/tasks':
                    return self.reply(200, queue.items())
                if self.path == '/api/metrics':
                    return self.reply(200, queue.metrics())
                if self.path == '/api/health':
                    return self.reply(200, queue.health())
                if self.path == '/api/settings':
                    return self.reply(200, load_settings(queue.base))
                if self.path == '/api/weak':
                    return self.reply(200, queue.weak_items())
                if self.path == '/api/projects':
                    projects = projects_loader() if projects_loader else queue.load_projects(token_getter() if token_getter else None)
                    return self.reply(200, {'projects': projects, 'error': queue.project_error})
                if self.path == '/history':
                    try:
                        with open(history, encoding='utf-8') as f:
                            return self.reply(200, f.read(), 'text/html; charset=utf-8')
                    except FileNotFoundError:
                        return self.reply(404, {})
                if self.path == '/':
                    with open(os.path.join(os.path.dirname(__file__), 'review.html'), encoding='utf-8') as f:
                        return self.reply(200, f.read().replace('__CSRF__', csrf), 'text/html; charset=utf-8')
                self.reply(404, {})

            def do_POST(self):
                if not self.allowed() or self.headers.get('Origin') != URL.rstrip('/') or self.headers.get('X-Review-Token') != csrf:
                    return self.reply(403, {})
                try:
                    length = int(self.headers.get('Content-Length', 0))
                    max_len = 65536 if self.path == '/api/batch_ignore' else 16384
                    if not 0 < length <= max_len:
                        raise ValueError('请求过大或为空')
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError('请求格式不正确')
                    if self.path == '/api/decide':
                        queue.decide(data.get('id'), data.get('action'), data)
                        return self.reply(200, {'ok': True})
                    if self.path == '/api/batch_ignore':
                        changed = queue.batch_ignore(data.get('ids'), data.get('ignore_reason'))
                        return self.reply(200, {'ok': True, 'changed': changed})
                    if self.path == '/api/settings':
                        return self.reply(200, {'ok': True, 'settings': save_settings(queue.base, data)})
                    if self.path == '/api/ai_audit':
                        started = queue.start_ai_audit()
                        return self.reply(202 if started else 200, {'ok': True, 'running': True, 'started': started})
                    if self.path == '/api/promote':
                        return self.reply(200, {'ok': True, 'id': queue.promote(data.get('key'))})
                    self.reply(404, {})
                except (ValueError, TypeError) as e:
                    self.reply(400, {'error': str(e)})
        server = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
        threading.Thread(target=server.serve_forever, daemon=True, name='review-http').start()
        if sender:
            def worker():
                while True:
                    queue.wake.wait()
                    queue.wake.clear()
                    sender()
            threading.Thread(target=worker, daemon=True, name='review-send').start()
        return server
