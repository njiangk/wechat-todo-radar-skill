"""Synthetic encrypted-database regressions; no personal WeChat data or network."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from compression import zstd

from dbsource import DatabaseSource

SQLCIPHER = '/opt/homebrew/bin/sqlcipher'
SELF = 'wxid_self'
PEER = 'wxid_peer'
GROUP = 'fixture@chatroom'


def table(chat):
    return 'Msg_' + hashlib.md5(chat.encode()).hexdigest()


class IntakeTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which(SQLCIPHER):
            self.skipTest('SQLCipher CLI is required')
        self.temp = tempfile.TemporaryDirectory(prefix='radar-intake-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / 'consumer'
        self.base.mkdir(mode=0o700)
        self.root = Path(self.temp.name) / 'wxid_self_abcd' / 'db_storage'
        (self.root / 'message').mkdir(parents=True)
        (self.root / 'contact').mkdir()
        self.key = os.urandom(32).hex()
        self.keys = self.base / 'keys.json'
        self.manifest = {'keys': {}}
        self.create('contact/contact.db', "CREATE TABLE contact(username TEXT,nick_name TEXT,remark TEXT); INSERT INTO contact VALUES ('wxid_self','Self',''),('wxid_peer','Peer',''),('fixture@chatroom','Group','');")
        self.shard('message_0.db', (PEER, GROUP))
        (self.base / 'source.json').write_text(json.dumps({'db_root': str(self.root), 'key_file': str(self.keys), 'bootstrap_since': 1000}))
        self.sources = []
        self.addCleanup(lambda: [s.close() for s in self.sources])

    def sql(self, path, sql):
        request = '.bail on\nPRAGMA key="x\'' + self.key + '\'";\nPRAGMA cipher_compatibility=4;\n' + sql
        result = subprocess.run([SQLCIPHER, '-batch', str(path)], input=request, text=True, capture_output=True)
        if result.returncode:
            self.fail('Synthetic SQLCipher fixture write failed')

    def create(self, relative, sql):
        path = self.root / relative
        self.sql(path, sql)
        self.manifest['keys'][relative] = {'enc_key': self.key}
        self.keys.write_text(json.dumps(self.manifest))
        self.keys.chmod(0o600)

    def shard(self, filename, chats):
        sql = "CREATE TABLE Name2Id(user_name TEXT); INSERT INTO Name2Id VALUES ('wxid_self'),('wxid_peer');"
        for chat in chats:
            sql += f'CREATE TABLE "{table(chat)}"(local_id INTEGER PRIMARY KEY,local_type INTEGER,create_time INTEGER,real_sender_id INTEGER,message_content BLOB);'
        self.create('message/' + filename, sql)

    def add(self, ident, text, *, chat=PEER, stamp=1100, sender=2, kind=1, shard='message_0.db'):
        raw = text.encode() if isinstance(text, str) else text
        self.sql(self.root / 'message' / shard, f'INSERT INTO "{table(chat)}" VALUES({ident},{kind},{stamp},{sender},x\'{raw.hex()}\');')

    def source(self):
        source = DatabaseSource(self.base)
        self.sources.append(source)
        return source

    def test_unacknowledged_replay_and_ack_survive_restart(self):
        self.add(1, 'old', stamp=900)
        self.add(2, 'first')
        self.add(3, 'second', stamp=1101)
        source = self.source()
        first = source.poll(limit=1)
        self.assertEqual([m['body'] for m in first], ['first'])
        source.close()
        source = self.source()
        replay = source.poll(limit=1)
        self.assertEqual(replay[0]['id'], first[0]['id'])
        source.ack([first[0]['id']])
        following = source.poll(limit=1)
        self.assertEqual([m['body'] for m in following], ['second'])
        source.ack([following[0]['id']])
        source.close()
        self.assertEqual(self.source().poll(), [])

    def test_offline_old_timestamp_and_new_shard_are_not_lost(self):
        self.add(1, 'history', stamp=900)
        source = self.source()
        self.assertEqual(source.poll(), [])
        source.close()
        # Arrival is new even though the sender's timestamp predates cutover.
        self.add(2, 'late delivery', stamp=800)
        self.shard('message_1.db', (GROUP,))
        self.add(1, PEER + ':\nnew shard', chat=GROUP, stamp=1200, shard='message_1.db')
        source = self.source()
        rows = source.poll()
        self.assertEqual({m['body'] for m in rows}, {'late delivery', 'Peer: new shard'})
        source.ack([m['id'] for m in rows])
        self.assertEqual(source.poll(), [])

    def test_chat_identity_known_only_to_later_shard_is_resolved(self):
        chat = 'cross-shard@chatroom'
        path = self.root / 'message/message_0.db'
        self.sql(path, f'CREATE TABLE "{table(chat)}"(local_id INTEGER PRIMARY KEY,local_type INTEGER,create_time INTEGER,real_sender_id INTEGER,message_content BLOB);')
        self.shard('message_1.db', ())
        self.sql(self.root / 'message/message_1.db',
                 f"INSERT INTO Name2Id VALUES ('{chat}');")
        self.add(1, PEER + ':\ncross-shard message', chat=chat)
        rows = self.source().poll()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['chat'], chat)
        self.assertTrue(rows[0]['is_group'])
        self.assertEqual(rows[0]['body'], 'Peer: cross-shard message')
        self.assertNotIn('identity_status', rows[0])

    def test_account_ambiguity_in_shard_identity_is_reported(self):
        self.sql(self.root / 'message/message_0.db',
                 "INSERT INTO Name2Id VALUES ('wxid_self_abcd');")
        source = self.source()
        with self.assertRaisesRegex(RuntimeError, '^account_identity_ambiguous$'):
            source.poll()
        self.assertEqual(source.status()['pending'], 0)

    def test_unknown_chat_and_sender_remain_explicit_local_records(self):
        chat = 'deleted-fixture@chatroom'
        self.sql(self.root / 'message/message_0.db',
                 f'CREATE TABLE "{table(chat)}"(local_id INTEGER PRIMARY KEY,local_type INTEGER,create_time INTEGER,real_sender_id INTEGER,message_content BLOB);')
        self.add(1, 'unresolved local record', chat=chat, sender=99)
        source = self.source()
        rows = source.poll()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['chat'], 'unknown:' + table(chat)[4:])
        self.assertEqual(rows[0]['identity_status'], 'unresolved_chat')
        self.assertEqual(rows[0]['sender_status'], 'unresolved_sender')
        self.assertIsNone(rows[0]['from_self'])
        source.ack([rows[0]['id']])
        self.assertEqual(source.poll(), [])

    def test_empty_sender_mapping_is_explicitly_unresolved(self):
        self.sql(self.root / 'message/message_0.db',
                 "UPDATE Name2Id SET user_name='' WHERE rowid=2;")
        self.add(1, 'unresolved sender record')
        rows = self.source().poll()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['chat'], PEER)
        self.assertIsNone(rows[0]['sender_id'])
        self.assertIsNone(rows[0]['from_self'])
        self.assertEqual(rows[0]['sender_status'], 'unresolved_sender')

    def test_replacement_preserves_durable_unacknowledged_message(self):
        self.add(1, 'retain me')
        source = self.source()
        first = source.poll()
        path = self.root / 'message/message_0.db'
        saved = path.read_bytes()
        replacement = path.with_name('replacement.db')
        self.sql(replacement, 'CREATE TABLE unrelated(value TEXT);')
        os.replace(replacement, path)
        with self.assertRaisesRegex(RuntimeError, '^database_replaced$'):
            source.poll()
        self.assertEqual(source.status()['pending'], 1)
        path.write_bytes(saved)
        self.assertEqual(source.poll()[0]['id'], first[0]['id'])

    def test_cursor_regression_is_reported_without_dropping_queue(self):
        self.add(1, 'not acknowledged')
        source = self.source()
        first = source.poll()
        self.sql(self.root / 'message/message_0.db', f'DELETE FROM "{table(PEER)}";')
        with self.assertRaisesRegex(RuntimeError, '^cursor_regressed$'):
            source.poll()
        self.assertEqual(source.status()['pending'], 1)
        self.add(1, 'not acknowledged')
        self.assertEqual(source.poll()[0]['id'], first[0]['id'])

    def test_control_session_rebuild_does_not_block_private_or_group_messages(self):
        self.add(1, 'already queued')
        source = self.source()
        first = source.poll()
        control = 'fixture@weclaw'
        path = self.root / 'message/message_0.db'
        self.sql(path, f'INSERT INTO Name2Id VALUES (\'{control}\'); '
                 f'CREATE TABLE "{table(control)}"(local_id INTEGER PRIMARY KEY,local_type INTEGER,create_time INTEGER,real_sender_id INTEGER,message_content BLOB);')
        self.add(1, 'rebuilt control mirror', chat=control)
        # An earlier collector persisted a cursor before this control mirror was rebuilt.
        with closing(sqlite3.connect(self.base / 'ingest.sqlite3')) as state:
            with state:
                state.execute('INSERT INTO cursors VALUES(?,?,?,?,?)',
                              ('message_0.db', table(control), 2, 2, 0))
        self.add(2, 'new private message')
        self.add(1, PEER + ':\nnew group message', chat=GROUP, stamp=1101)
        rows = source.poll()
        self.assertEqual({m['body'] for m in rows},
                         {'already queued', 'new private message', 'Peer: new group message'})
        self.assertEqual(next(m['id'] for m in rows if m['body'] == 'already queued'), first[0]['id'])
        source.ack([m['id'] for m in rows])
        source.close()
        self.sql(path, f'DROP TABLE "{table(control)}";')
        self.add(3, 'after restart')
        rows = self.source().poll()
        self.assertEqual([m['body'] for m in rows], ['after restart'])

    def test_sender_compression_and_attachment_secrets(self):
        self.add(1, zstd.compress((PEER + ':\n完整群聊文本').encode()), chat=GROUP)
        self.add(1, '我明天提交材料', sender=1, stamp=1101)
        xml = '<msg><appmsg><title>合同.pdf</title><type>6</type><appattach><aeskey>fixture-secret</aeskey><totallen>42</totallen></appattach></appmsg></msg>'
        self.add(2, xml, chat=GROUP, stamp=1102, kind=(6 << 32) | 49)
        self.add(3, b'not xml', chat=GROUP, stamp=1103, kind=49)
        rows = self.source().poll()
        self.assertEqual(rows[0]['body'], 'Peer: 完整群聊文本')
        self.assertIs(rows[0]['from_self'], False)
        self.assertEqual(rows[1]['body'], '我明天提交材料')
        self.assertIs(rows[1]['from_self'], True)
        self.assertEqual(rows[2]['body'], 'Peer: [文件] 合同.pdf')
        self.assertEqual(rows[2]['file_size'], 42)
        self.assertNotIn('fixture-secret', json.dumps(rows))
        self.assertEqual(rows[3]['content_status'], 'invalid_app_metadata')

    def test_parallel_consumers_are_rejected(self):
        self.source()
        with self.assertRaisesRegex(RuntimeError, '^database_source_already_running$'):
            DatabaseSource(self.base)

    def test_single_deleted_chat_table_is_pruned_without_blocking_other_chats(self):
        self.add(1, 'before drop', chat=PEER)
        source = self.source()
        first = source.poll()
        self.assertEqual(len(first), 1)
        source.ack([first[0]['id']])
        self.sql(self.root / 'message/message_0.db', f'DROP TABLE "{table(PEER)}";')
        self.add(1, PEER + ':\nafter drop', chat=GROUP, stamp=1105)
        rows = source.poll()
        self.assertEqual([m['body'] for m in rows], ['Peer: after drop'])
        dropped = source.status()['dropped_tables']
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]['table'], table(PEER))
        self.assertEqual(dropped[0]['chat'], PEER)

    def test_bulk_missing_tables_still_fail_closed(self):
        self.add(1, 'queued before drop', chat=PEER)
        source = self.source()
        rows = source.poll()
        self.assertEqual(len(rows), 1)
        self.sql(self.root / 'message/message_0.db',
                 f'DROP TABLE "{table(PEER)}"; DROP TABLE "{table(GROUP)}";')
        with self.assertRaisesRegex(RuntimeError, '^message_table_missing$'):
            source.poll()
        self.assertEqual(source.status()['pending'], 1)

    def test_unchanged_shard_uses_fingerprint_cache_and_detects_new_writes(self):
        from unittest import mock
        import dbsource
        self.add(1, 'initial message')
        source = self.source()
        rows = source.poll()
        self.assertEqual(len(rows), 1)
        source.ack([rows[0]['id']])
        with mock.patch.object(dbsource, 'DB', wraps=dbsource.DB) as db_spy:
            self.assertEqual(source.poll(), [])
            self.assertEqual(db_spy.call_count, 0)
            self.add(2, 'newly arrived message', stamp=1102)
            rows2 = source.poll()
            self.assertEqual([m['body'] for m in rows2], ['newly arrived message'])
            self.assertGreaterEqual(db_spy.call_count, 1)


if __name__ == '__main__':
    unittest.main()
