"""Durable read-only WeChat intake. Ack only after the consumer persists its copy.

Configuration: BASE/source.json with db_root, key_file and optional bootstrap_since.
The first cutoff is persisted in ingest.sqlite3 and applies to future shards/tables.
"""
import contextlib
from compression import zstd
from datetime import datetime
import fcntl
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from dbcipher import DB, KeyManifest, database_salt
from dbsnapshot import _stamp as _file_stamp


_SHARD = re.compile(r'message_([0-9]+)\.db\Z')
_TABLE = re.compile(r'Msg_[0-9a-fA-F]{32}\Z')
_MAX_BODY = 4 * 1024 * 1024
_TYPES = {1: 'text', 3: 'image', 34: 'voice', 37: 'friend_request',
          40: 'friend_request', 42: 'contact_card', 43: 'video', 47: 'sticker',
          48: 'location', 49: 'app', 50: 'call', 51: 'status', 62: 'short_video',
          10000: 'system', 10002: 'recall'}
_LABELS = {3: '图片', 34: '语音', 37: '好友请求', 40: '好友请求', 42: '名片',
           43: '视频', 47: '表情', 48: '位置', 50: '通话', 51: '状态',
           62: '短视频', 10000: '系统消息', 10002: '撤回消息'}
_SAFE_ERRORS = {'database_replaced', 'cursor_regressed', 'message_table_missing',
                'message_database_missing', 'message_databases_missing',
                'account_identity_not_found', 'account_identity_ambiguous',
                'chat_identity_ambiguous', 'message_schema_unsupported',
                'database_key_missing_or_ambiguous', 'key_file_must_be_private',
                'key_manifest_invalid', 'sqlcipher_library_missing',
                'sqlcipher_open_failed', 'sqlcipher_key_setup_failed',
                'sqlcipher_query_failed', 'sqlcipher_result_decode_failed',
                'database_snapshot_changed', 'database_snapshot_failed',
                'database_wal_invalid', 'database_rollback_journal_present',
                'encrypted_database_header_invalid', 'inbox_capacity_too_small'}


def _literal(value):
    return "CAST(x'" + value.encode().hex() + "' AS TEXT)"


def _db_group_stamp(path):
    p = Path(path)
    return (
        _file_stamp(p),
        _file_stamp(Path(str(p) + '-wal')),
        _file_stamp(Path(str(p) + '-journal')),
    )


def _clean(value, limit=512):
    return ''.join(c for c in (value or '') if c >= ' ' or c == '\n')[:limit].strip()


def _safe_url(value):
    """Publish link destinations without query tokens, credentials or fragments."""
    try:
        parts = urlsplit(value or '')
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            return ''
        host = parts.hostname
        if ':' in host:
            host = '[' + host + ']'
        if parts.port:
            host += ':' + str(parts.port)
        return urlunsplit((parts.scheme, host, parts.path, '', ''))[:2048]
    except ValueError:
        return ''


def _decode(raw):
    if raw.startswith(b'\x28\xb5\x2f\xfd'):
        frames, size = [], 0
        while raw:
            decoder = zstd.ZstdDecompressor()
            frame = decoder.decompress(raw, max_length=_MAX_BODY - size + 1)
            size += len(frame)
            if size > _MAX_BODY or not decoder.eof:
                raise ValueError('message_content_too_large')
            frames.append(frame)
            raw = decoder.unused_data
        raw = b''.join(frames)
    if len(raw) > _MAX_BODY:
        raise ValueError('message_content_too_large')
    return raw.decode('utf-8', 'strict').rstrip('\x00')


def _body(raw, local_type, chat, sender):
    base_type = local_type & 0xffffffff
    kind = _TYPES.get(base_type, 'unknown')
    extra = {'message_type': kind, 'local_type': local_type}
    if base_type not in (1, 49):
        return '[' + _LABELS.get(base_type, '消息类型 ' + str(local_type)) + ']', extra
    try:
        text = _decode(raw)
    except (ValueError, UnicodeError, zstd.ZstdError):
        # No XML or raw compressed payload is exposed through error messages.
        extra['content_status'] = 'unreadable_or_oversized'
        return ('[文本内容无法解码]' if base_type == 1 else '[应用消息内容无法解码]'), extra
    if chat.endswith('@chatroom') and sender and text.startswith(sender + ':\n'):
        text = text[len(sender) + 2:]
    if base_type == 1:
        return text or '[空文本]', extra
    try:
        if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
            raise ValueError('xml_entities_not_allowed')
        root = ET.fromstring(text)
        app = root if root.tag == 'appmsg' else root.find('.//appmsg')
        if app is None:
            raise ValueError('appmsg_missing')
        subtype = int(app.findtext('type') or (local_type >> 32) or 0)
        title = _clean(app.findtext('title'))
        extra['app_type'] = subtype
        if subtype == 6:
            # Only a filename is exported. Attachment IDs, keys and URLs stay local.
            filename = _clean(title.replace('\\', '/').rsplit('/', 1)[-1], 512)
            extra.update(message_type='file', filename=filename)
            size = app.findtext('appattach/totallen')
            if size and size.isdigit():
                extra['file_size'] = int(size)
            return '[文件] ' + (filename or '未命名文件'), extra
        if subtype == 5:
            extra['message_type'] = 'link'
            url = _safe_url(app.findtext('url'))
            if url:
                extra['url'] = url
            return '[链接] ' + (title or '未命名链接') + (' ' + url if url else ''), extra
        labels = {1: '文字卡片', 2: '图片卡片', 3: '音乐', 4: '视频分享',
                  19: '聊天记录', 33: '小程序', 36: '小程序', 57: '引用消息',
                  63: '视频号', 2000: '转账', 2001: '红包'}
        label = labels.get(subtype, '应用消息 ' + str(subtype))
        return '[' + label + ']' + (' ' + title if title else ''), extra
    except (ET.ParseError, ValueError, TypeError):
        extra['content_status'] = 'invalid_app_metadata'
        return '[应用消息]', extra


class DatabaseSource:
    def __init__(self, base, config_path=None):
        self.base = Path(base).expanduser().resolve()
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._mutex = threading.RLock()
        self._closed = False
        self._lock_fd = None
        self._state = None
        self._error = None
        self._last_poll = None
        self._backpressure = False
        self._identities_cache = None
        self._shard_cache = {}
        self._prev_backpressure = False
        self._last_shard_count = None
        config = json.loads(Path(config_path or self.base / 'source.json').read_text())
        self.root = Path(config['db_root']).expanduser().resolve(strict=True)
        self.key_file = Path(config['key_file']).expanduser().resolve(strict=True)
        if self.root.name != 'db_storage':
            raise ValueError('db_root_must_be_account_db_storage')
        self.account = self.root.parent.name
        # WeChat appends a four-hex directory suffix to the account username.
        match = re.fullmatch(r'(.+)_([0-9a-fA-F]{4})', self.account)
        self.self_id = match.group(1) if match else self.account
        self.max_inbox = int(config.get('max_inbox', 10000))
        self.max_inbox_bytes = int(config.get('max_inbox_bytes', 64 * 1024 * 1024))
        if not 1 <= self.max_inbox <= 100000 or self.max_inbox_bytes < _MAX_BODY * 4:
            raise ValueError('invalid_inbox_capacity')
        configured_cutoff = config.get('bootstrap_since')
        if configured_cutoff is not None and (isinstance(configured_cutoff, bool) or
                not isinstance(configured_cutoff, (float, int)) or
                not math.isfinite(configured_cutoff) or configured_cutoff < 0):
            raise ValueError('invalid_bootstrap_since')
        try:
            lock_path = self.base / 'ingest.lock'
            self._lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            os.fchmod(self._lock_fd, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('database_source_already_running') from None
            state_path = self.base / 'ingest.sqlite3'
            fd = os.open(state_path, os.O_RDWR | os.O_CREAT, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
            self._state = sqlite3.connect(state_path, timeout=5, check_same_thread=False)
            self._state.row_factory = sqlite3.Row
            # DELETE journal inherits the private DB mode; no persistent plaintext WAL.
            self._state.execute('PRAGMA journal_mode=DELETE')
            self._state.execute('PRAGMA synchronous=FULL')
            with self._state:
                self._state.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                self._state.execute('CREATE TABLE IF NOT EXISTS databases (name TEXT PRIMARY KEY, salt TEXT NOT NULL)')
                self._state.execute('CREATE TABLE IF NOT EXISTS cursors (database_name TEXT NOT NULL, table_name TEXT NOT NULL, position INTEGER NOT NULL, highwater INTEGER NOT NULL, baseline INTEGER NOT NULL, PRIMARY KEY(database_name,table_name))')
                self._state.execute('CREATE TABLE IF NOT EXISTS inbox (sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, ts REAL NOT NULL, payload TEXT NOT NULL, size INTEGER NOT NULL)')
                self._state.execute('CREATE INDEX IF NOT EXISTS inbox_oldest ON inbox(ts,sequence)')
                identity = hashlib.sha256(str(self.root).encode()).hexdigest()
                saved = self._get_meta('account')
                if saved is not None and saved != identity:
                    raise RuntimeError('ingest_account_mismatch')
                self._set_meta('account', identity)
                cutoff = self._get_meta('bootstrap_since')
                if cutoff is None:
                    cutoff = float(configured_cutoff if configured_cutoff is not None else time.time())
                    self._set_meta('bootstrap_since', str(cutoff))
                elif configured_cutoff is not None and float(cutoff) != float(configured_cutoff):
                    raise RuntimeError('ingest_bootstrap_cutoff_changed')
                self.bootstrap_since = float(cutoff)
                self._error = self._get_meta('last_error') or None
        except BaseException:
            self.close()
            raise

    def _get_meta(self, key):
        row = self._state.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key, value):
        self._state.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))

    def _require_open(self):
        if self._closed:
            raise RuntimeError('database_source_closed')

    def _identities(self, manifest):
        contact_path = self.root / 'contact/contact.db'
        session_path = self.root / 'session/session.db'
        fp = (
            _db_group_stamp(contact_path),
            _db_group_stamp(session_path) if session_path.is_file() else None,
        )
        if self._identities_cache is not None and self._identities_cache[0] == fp:
            _, cached_names, cached_usernames = self._identities_cache
            return dict(cached_names), set(cached_usernames)
        names, usernames = {}, set()
        with DB(contact_path, manifest.key(contact_path)) as db:
            for row in db.query('SELECT username,nick_name,remark FROM contact'):
                username = row['username']
                if username:
                    usernames.add(username)
                    names[username] = row['remark'] or row['nick_name'] or username
        if session_path.is_file():
            with DB(session_path, manifest.key(session_path)) as db:
                tables = {r['name'] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'SessionTable' in tables:
                    usernames.update(r['username'] for r in db.query('SELECT username FROM SessionTable') if r['username'])
                if 'SessionNoContactInfoTable' in tables:
                    for row in db.query('SELECT username,session_title FROM SessionNoContactInfoTable'):
                        if row['username']:
                            usernames.add(row['username'])
                            if row['session_title']:
                                names.setdefault(row['username'], row['session_title'])
        self._identities_cache = (fp, dict(names), set(usernames))
        return names, usernames

    def _ingest(self, limit):
        manifest = KeyManifest(self.key_file)
        paths = sorted((p for p in (self.root / 'message').glob('message_*.db')
                        if _SHARD.fullmatch(p.name)), key=lambda p: int(_SHARD.fullmatch(p.name)[1]))
        if not paths:
            raise RuntimeError('message_databases_missing')
        present = {p.name for p in paths}
        for row in self._state.execute('SELECT name FROM databases'):
            if row['name'] not in present:
                raise RuntimeError('message_database_missing')
        names, usernames = self._identities(manifest)
        pending = self._state.execute('SELECT count(*),coalesce(sum(size),0) FROM inbox').fetchone()
        capacity = min(limit, max(0, self.max_inbox - pending[0]))
        byte_budget = self.max_inbox_bytes - pending[1]
        self._backpressure = capacity == 0 or byte_budget <= 0
        contexts, heap, shards = [], [], []
        opened_shards = {}
        with contextlib.ExitStack() as stack:
            # Discover identities across every shard before resolving any chat table.
            for path in paths:
                salt = database_salt(path)
                saved = self._state.execute('SELECT salt FROM databases WHERE name=?', (path.name,)).fetchone()
                if saved and saved['salt'] != salt:
                    raise RuntimeError('database_replaced')
                saved_cursors = {r['table_name']: r for r in self._state.execute(
                    'SELECT table_name,position,highwater,baseline FROM cursors WHERE database_name=?', (path.name,))}
                cursors_sig = tuple(sorted((r['table_name'], r['position'], r['highwater'], r['baseline'])
                                           for r in saved_cursors.values()))
                shard_fp = _db_group_stamp(path)
                cached = self._shard_cache.get(path.name)
                if (not self._prev_backpressure and self._error is None and saved is not None
                        and cached and cached['fp'] == shard_fp and cached['salt'] == salt
                        and cached['cursors_sig'] == cursors_sig
                        and len(paths) == self._last_shard_count):
                    usernames.update(cached['shard_users'])
                    continue
                db = stack.enter_context(DB(path, manifest.key(path, salt)))
                db.query('BEGIN')
                name_rows = db.query('SELECT rowid,user_name FROM Name2Id')
                sender_names = {int(r['rowid']): r['user_name'] for r in name_rows}
                shard_users = {r['user_name'] for r in name_rows if r['user_name']}
                usernames.update(shard_users)
                shards.append((path, salt, db, sender_names, saved_cursors))
                opened_shards[path.name] = {'fp': shard_fp, 'salt': salt, 'shard_users': frozenset(shard_users)}
            known_self = self.self_id in usernames
            chat_map = {}
            control_tables = set()
            for username in usernames:
                table = 'Msg_' + hashlib.md5(username.encode()).hexdigest()
                if table in chat_map and chat_map[table] != username:
                    raise RuntimeError('chat_identity_ambiguous')
                chat_map[table] = username
                if username.endswith('@weclaw'):
                    control_tables.add(table)
            for path, salt, db, sender_names, saved_cursors in shards:
                tables = {r['name'] for r in db.query("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'Msg_*'") if _TABLE.fullmatch(r['name'])} - control_tables
                saved_tables = set(saved_cursors)
                # Bot control mirrors can be rebuilt; they are not ordinary chat history.
                for table in saved_tables & control_tables:
                    self._state.execute('DELETE FROM cursors WHERE database_name=? AND table_name=?', (path.name, table))
                saved_tables.difference_update(control_tables)
                missing = sorted(saved_tables - tables)
                if missing:
                    if (len(missing) > 5
                            or (len(saved_tables) >= 2 and len(missing) == len(saved_tables))
                            or (len(saved_tables) >= 5 and len(missing) * 5 > len(saved_tables))):
                        raise RuntimeError('message_table_missing')
                    raw_dropped = self._get_meta('dropped_tables')
                    try:
                        dropped = json.loads(raw_dropped) if raw_dropped else []
                        if not isinstance(dropped, list):
                            dropped = []
                    except ValueError:
                        dropped = []
                    now_ts = time.time()
                    for table in missing:
                        self._state.execute('DELETE FROM cursors WHERE database_name=? AND table_name=?', (path.name, table))
                        dropped.append({'database': path.name, 'table': table, 'chat': chat_map.get(table), 'ts': now_ts})
                    self._set_meta('dropped_tables', json.dumps(dropped[-20:], ensure_ascii=False))
                self._state.execute('INSERT OR IGNORE INTO databases(name,salt) VALUES(?,?)', (path.name, salt))
                for table in sorted(tables):
                    previous = saved_cursors.get(table)
                    highwater = int(db.query(f'SELECT coalesce(max(local_id),0) AS n FROM "{table}"')[0]['n'])
                    position = previous['position'] if previous else 0
                    if previous and highwater < max(position, previous['highwater']):
                        raise RuntimeError('cursor_regressed')
                    baseline = previous['baseline'] if previous else highwater
                    if previous is None:
                        self._state.execute('INSERT INTO cursors VALUES(?,?,?,?,?)', (path.name, table, position, highwater, baseline))
                    elif highwater != previous['highwater']:
                        self._state.execute('UPDATE cursors SET highwater=? WHERE database_name=? AND table_name=?', (highwater, path.name, table))
                    context = {'db': db, 'path': path, 'salt': salt, 'table': table,
                               'position': position, 'initial_position': position,
                               'highwater': highwater,
                               'baseline': baseline, 'chat': chat_map.get(table), 'senders': sender_names}
                    index = len(contexts)
                    contexts.append(context)
                    if capacity:
                        self._next(context, index, heap)
            if not known_self:
                raise RuntimeError('account_identity_not_found')
            # Reject a matching account-directory prefix that maps to another known user.
            if self.account != self.self_id and self.account in usernames:
                raise RuntimeError('account_identity_ambiguous')
            inserted = 0
            while heap and inserted < capacity:
                ts, _, _, local_id, index = heapq.heappop(heap)
                context = contexts[index]
                row = context['db'].query('SELECT local_id,local_type,create_time,real_sender_id,'
                    f'length(message_content) AS content_size,CASE WHEN length(message_content)<={_MAX_BODY} '
                    f'THEN hex(message_content) ELSE NULL END AS content FROM "{context["table"]}" WHERE local_id={local_id}')
                if len(row) != 1:
                    raise RuntimeError('message_schema_unsupported')
                message = self._normalize(context, row[0], names)
                payload = json.dumps(message, ensure_ascii=False, separators=(',', ':'))
                size = len(payload.encode())
                if size > self.max_inbox_bytes:
                    raise RuntimeError('inbox_capacity_too_small')
                if size > byte_budget:
                    self._backpressure = True
                    break
                self._state.execute('INSERT OR IGNORE INTO inbox(id,ts,payload,size) VALUES(?,?,?,?)', (message['id'], ts, payload, size))
                byte_budget -= size
                inserted += 1
                context['position'] = local_id
                self._next(context, index, heap)
            for context in contexts:
                if context['position'] != context['initial_position']:
                    self._state.execute('UPDATE cursors SET position=? WHERE database_name=? AND table_name=?', (context['position'], context['path'].name, context['table']))
            for path in paths:
                if database_salt(path) != self._state.execute('SELECT salt FROM databases WHERE name=?', (path.name,)).fetchone()[0]:
                    raise RuntimeError('database_replaced')
            if heap and (inserted == capacity or byte_budget <= 0):
                self._backpressure = True
            for shard_name, meta in opened_shards.items():
                cur_rows = self._state.execute(
                    'SELECT table_name,position,highwater,baseline FROM cursors WHERE database_name=?', (shard_name,))
                meta['cursors_sig'] = tuple(sorted((r['table_name'], r['position'], r['highwater'], r['baseline'])
                                                   for r in cur_rows))
                self._shard_cache[shard_name] = meta
            self._prev_backpressure = self._backpressure
            self._last_shard_count = len(paths)

    def _next(self, context, index, heap):
        if context['position'] >= context['highwater']:
            return
        rows = context['db'].query(f'SELECT local_id,create_time FROM "{context["table"]}" '
            f'WHERE local_id>{context["position"]} AND (local_id>{context["baseline"]} OR create_time>={self.bootstrap_since!r}) '
            'ORDER BY local_id LIMIT 1')
        if rows:
            row = rows[0]
            heapq.heappush(heap, (float(row['create_time']), context['path'].name,
                                context['table'], int(row['local_id']), index))
        else:
            # All remaining rows precede the cutoff. Future inserts still have larger IDs.
            context['position'] = context['highwater']

    def _normalize(self, context, row, names):
        local_id, local_type = int(row['local_id']), int(row['local_type'])
        ts = float(row['create_time'])
        sender = context['senders'].get(int(row['real_sender_id'] or 0)) or None
        chat = context['chat'] or 'unknown:' + context['table'][4:]
        display = names.get(sender, sender) or '未知发送人'
        raw = bytes.fromhex(row['content'] or '')
        if row['content'] is None and int(row['content_size'] or 0) > _MAX_BODY:
            body = '[消息内容过大]'
            extra = {'message_type': _TYPES.get(local_type & 0xffffffff, 'unknown'),
                     'local_type': local_type, 'content_status': 'oversized'}
        else:
            body, extra = _body(raw, local_type, chat, sender)
        group = chat.endswith('@chatroom')
        if group:
            body = display + ': ' + body
        identity = '\x00'.join((self.account, context['path'].name, context['salt'], context['table'], str(local_id)))
        result = {'id': 'wechat-db:' + hashlib.sha256(identity.encode()).hexdigest(),
                  'ts': ts, 'time': datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S'),
                  'chat': chat, 'title': names.get(chat, chat),
                  'subtitle': display if group else '', 'body': body,
                  'source': 'wechat_database', 'from_self': sender == self.self_id if sender else None,
                  'sender_id': sender, 'sender_name': display, 'is_group': group,
                  'database': context['path'].name, 'local_id': local_id, **extra}
        if context['chat'] is None:
            result['identity_status'] = 'unresolved_chat'
        if sender is None:
            result['sender_status'] = 'unresolved_sender'
        return result

    def poll(self, limit=200):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
            raise ValueError('poll_limit_must_be_1_to_10000')
        with self._mutex:
            self._require_open()
            try:
                with self._state:
                    self._ingest(limit)
                    self._set_meta('last_error', '')
                    self._set_meta('last_poll', str(time.time()))
                self._error = None
                self._last_poll = time.time()
            except Exception as error:
                self._identities_cache = None
                self._shard_cache.clear()
                self._prev_backpressure = True
                code = str(error) if str(error) in _SAFE_ERRORS else 'database_intake_failed'
                self._error = code
                with self._state:
                    self._set_meta('last_error', code)
                raise RuntimeError(code) from None
            return [json.loads(r['payload']) for r in self._state.execute(
                'SELECT payload FROM inbox ORDER BY ts,sequence LIMIT ?', (limit,))]

    def ack(self, ids):
        if isinstance(ids, (str, bytes)):
            raise ValueError('ack_expects_message_ids')
        with self._mutex:
            self._require_open()
            with self._state:
                for message_id in ids:
                    if not isinstance(message_id, str):
                        raise ValueError('ack_expects_message_ids')
                    self._state.execute('DELETE FROM inbox WHERE id=?', (message_id,))

    def status(self):
        with self._mutex:
            self._require_open()
            pending = self._state.execute('SELECT count(*),coalesce(sum(size),0),min(ts) FROM inbox').fetchone()
            raw_dropped = self._get_meta('dropped_tables')
            try:
                dropped_tables = json.loads(raw_dropped) if raw_dropped else []
                if not isinstance(dropped_tables, list):
                    dropped_tables = []
            except ValueError:
                dropped_tables = []
            return {'source': 'wechat_database', 'configured': True, 'read_only': True,
                    'bootstrap_since': self.bootstrap_since, 'pending': pending[0],
                    'pending_bytes': pending[1], 'oldest_pending_ts': pending[2],
                    'max_inbox': self.max_inbox, 'max_inbox_bytes': self.max_inbox_bytes,
                    'databases': self._state.execute('SELECT count(*) FROM databases').fetchone()[0],
                    'tables': self._state.execute('SELECT count(*) FROM cursors').fetchone()[0],
                    'backpressure': self._backpressure, 'error': self._error,
                    'dropped_tables': dropped_tables,
                    'last_poll': self._last_poll or self._get_meta('last_poll')}

    def close(self):
        with self._mutex:
            if self._state is not None:
                self._state.close()
                self._state = None
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
