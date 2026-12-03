"""Private artificial review data; native transport sends are intercepted locally."""
import asyncio
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from weixin_commands import WeixinCommands
from weixin_outbox import NotificationOutbox, format_report
from weixin_gateway import TextOnlyWeixinAdapter, WeixinGateway, weixin_adapter
from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult


class WeixinTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='weixin-review-test-')
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
        with self.review_db() as db:
            db.execute('CREATE TABLE candidates(id TEXT PRIMARY KEY,record TEXT,title TEXT,due TEXT,priority INTEGER,status TEXT DEFAULT "pending",created TEXT,hint TEXT)')
        self.boxes=[]
        self.addCleanup(lambda:[box.close() for box in self.boxes])

    @contextmanager
    def review_db(self):
        db=sqlite3.connect(self.base/'review.sqlite3')
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self,key,title='准备验收材料',due=None):
        record={'title':'人工测试同事','body':'raw-fixture-secret-must-not-be-reported',
                'time':'2026-11-06 10:00:00','chat':'wxid_fixture','due':due}
        with self.review_db() as db:
            db.execute('INSERT INTO candidates(id,record,title,due,priority,created) VALUES(?,?,?,?,?,?)',
                       (key,json.dumps(record),title,due,3,datetime.now().isoformat(timespec='seconds')))
        return key

    def box(self):
        box=NotificationOutbox(self.base)
        self.boxes.append(box)
        return box

    def test_only_new_candidates_are_sent_once_across_restart(self):
        self.add('historic')
        box=self.box()
        self.assertEqual(box.collect(),0)
        self.add('new')
        self.assertEqual(box.collect(),1)
        rows=box.claim()
        self.assertEqual(len(rows),1)
        self.assertNotIn('raw-fixture-secret',format_report(rows))
        self.assertEqual(box.mark_sent([r['id'] for r in rows],'native-receipt-fixture'),1)
        box.close()
        box=self.box()
        self.assertEqual(box.collect(),0)
        self.assertEqual(box.claim(),[])
        self.assertEqual(box.status()['sent'],1)

    def test_interrupted_send_becomes_uncertain_and_is_not_resent(self):
        box=self.box();self.add('new');box.collect();rows=box.claim();box.close()
        box=self.box()
        self.assertEqual(box.status()['uncertain'],1)
        self.assertEqual(box.claim(),[])
        box.mark_sent([rows[0]['id']],'reconciled-native-receipt')
        self.assertEqual(box.status()['sent'],1)

    def test_definite_failure_defers_but_timeout_suspends(self):
        box=self.box();self.add('new');box.collect();rows=box.claim()
        now=time.time();box.mark_failed([rows[0]['id']],'session_not_ready')
        self.assertGreaterEqual(box.status()['next_attempt_at'],now+29)
        self.assertEqual(box.claim(),[])
        box.close()
        with closing(sqlite3.connect(self.base/'weixin_outbox.sqlite3')) as db:
            with db:
                db.execute('UPDATE notifications SET next_attempt_at=0')
        box=self.box();rows=box.claim()
        box.mark_failed([rows[0]['id']],'timeout')
        self.assertEqual(box.status()['uncertain'],1)
        self.assertEqual(box.claim(),[])

    def test_handled_candidate_is_not_reported(self):
        box=self.box();ident=self.add('new');box.collect()
        with self.review_db() as db:db.execute('UPDATE candidates SET status="ignored" WHERE id=?',(ident,))
        self.assertEqual(box.claim(),[])
        self.assertEqual(box.status()['skipped'],1)
        with self.review_db() as db:
            self.assertEqual(db.execute('SELECT status FROM candidates WHERE id=?',(ident,)).fetchone()[0],'ignored')

    def test_report_includes_every_claimed_task_within_one_message(self):
        rows=[{'title':str(i)+'任'*500,'source':'测'*300,'due':'2026-11-07T15:00','priority':4} for i in range(5)]
        report=format_report(rows)
        self.assertLessEqual(len(report),1800)
        for index in range(1,6):self.assertIn(str(index)+'. ',report)
        self.assertIn('尚未加入 Todoist',report)
        self.assertNotIn('127.0.0.1',report)
        with self.assertRaises(ValueError):format_report(rows+[rows[0]])

    def test_digest_candidates_are_not_queued_or_claimed_as_individual_reports(self):
        box = self.box()
        old = self.add('old', '旧事项')
        active = self.add('active', '新事项')
        with self.review_db() as db:
            db.execute('UPDATE candidates SET created=? WHERE id=?',
                       ((datetime.now() - timedelta(days=4)).isoformat(), old))
        self.assertEqual(box.collect(), 1)
        with self.review_db() as db:
            record = json.loads(db.execute('SELECT record FROM candidates WHERE id=?', (active,)).fetchone()[0])
            record['review_digest'] = '人工反馈降级'
            db.execute('UPDATE candidates SET record=? WHERE id=?', (json.dumps(record), active))
        self.assertEqual(box.claim(), [])
        self.assertEqual(box.status()['skipped'], 1)
        with self.review_db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM candidates').fetchone()[0], 2)

    def test_weixin_query_reports_folded_count_without_exposing_folded_content(self):
        old = self.add('old', '已收拢人工事项')
        self.add('current', '活动人工事项')
        with self.review_db() as db:
            db.execute('UPDATE candidates SET created=? WHERE id=?',
                       ((datetime.now() - timedelta(days=4)).isoformat(), old))
        original = (self.base/'review.sqlite3').read_bytes()
        commands = WeixinCommands(self.base)
        try:
            answer = commands.reply('待办')
            self.assertIn('活动人工事项', answer)
            self.assertNotIn('已收拢人工事项', answer)
            self.assertIn('1 项已收拢', answer)
            self.assertNotIn('record', commands._pending_context()['tasks'][0])
        finally:
            commands.close()
        self.assertEqual((self.base/'review.sqlite3').read_bytes(), original)

    def test_deterministic_commands_keep_approval_states_and_source_unchanged(self):
        today=date.today().isoformat()
        ident=self.add('pending','今天人工测试',due=today)
        self.add('later','明天人工测试',due=(date.today()+timedelta(days=1)).isoformat())
        approved=self.add('approved','已批准未发送',due=today)
        sent=self.add('sent','已发送不代表已完成',due=today)
        with self.review_db() as db:
            db.execute('UPDATE candidates SET status="approved" WHERE id=?',(approved,))
            db.execute('UPDATE candidates SET status="sent" WHERE id=?',(sent,))
        original=(self.base/'review.sqlite3').read_bytes()
        commands=WeixinCommands(self.base)
        pending=commands.reply('/hermes 待办')
        today_reply=commands.reply('今天待办')
        self.assertIn('今天人工测试',pending)
        self.assertNotIn('已批准未发送',pending)
        self.assertIn('已批准未发送',today_reply)
        self.assertNotIn('已发送不代表已完成',today_reply)
        self.assertNotIn('明天人工测试',today_reply)
        self.assertIn('电脑',today_reply)
        (self.base/'weixin_status.json').write_text(json.dumps({'notifications_enabled':False,'outbox':{'uncertain':1,'pending':2}}))
        health=commands.reply('状态')
        self.assertIn('已暂停',health)
        self.assertIn('等待汇报：2 项',health)
        self.assertIn('1 项汇报送达不确定',health)
        self.assertEqual((self.base/'review.sqlite3').read_bytes(),original)
        commands.close()

    def test_native_adapter_rejects_other_people_and_groups(self):
        accepted=[]
        async def handler(event):accepted.append(event.text)
        adapter=TextOnlyWeixinAdapter(PlatformConfig(enabled=True,token='fixture-only',extra={'account_id':'fixture@im.bot','dm_policy':'allowlist','allow_from':['owner'],'group_policy':'disabled'}),'owner',handler)
        async def check():
            for user,chat,kind in [('stranger','stranger','dm'),('owner','group@chatroom','group'),('owner','other','dm'),('owner','owner','dm')]:
                event=SimpleNamespace(source=SimpleNamespace(user_id=user,chat_id=chat,chat_type=kind),text=user+':'+kind)
                await adapter.handle_message(event)
            result=await adapter.send('stranger','must never be sent')
            self.assertFalse(result.success)
        asyncio.run(check())
        self.assertEqual(accepted,['owner:dm'])

    def test_native_adapter_never_uploads_a_model_quoted_local_file(self):
        adapter=TextOnlyWeixinAdapter(PlatformConfig(enabled=True,token='fixture-only',extra={'account_id':'fixture@im.bot','dm_policy':'allowlist','allow_from':['owner'],'group_policy':'disabled'}),'owner',None)
        private=self.base/'private-fixture.txt';private.write_text('synthetic-file-content')
        chunks=[]
        async def capture(**kwargs):chunks.append(kwargs['chunk'])
        async def forbidden(*args,**kwargs):raise AssertionError('A quoted path must not trigger any attachment upload')
        adapter._send_session=object()
        adapter._send_text_chunk=capture
        adapter.send_document=forbidden
        adapter.send_image_file=forbidden
        message='请解释这个字符串：MEDIA:'+str(private)+'\n'+str(private)
        result=asyncio.run(adapter.send('owner',message))
        self.assertTrue(result.success)
        self.assertEqual(len(chunks),1)
        self.assertIn(str(private),chunks[0])

    def test_native_timeout_is_not_retried_before_outbox_records_uncertainty(self):
        adapter=TextOnlyWeixinAdapter(PlatformConfig(enabled=True,token='fixture-only',extra={'account_id':'fixture@im.bot'}),'owner',None)
        adapter._send_session=object()
        adapter._token_store.get=mock.Mock(return_value=None)
        adapter._send_chunk_retry_delay_seconds=0
        # The remote peer accepted the send, but its receipt never reached us.
        accepted=[]
        async def accept_then_timeout(*args,**kwargs):
            accepted.append(kwargs['text'])
            raise TimeoutError('synthetic receipt lost')
        with mock.patch.object(weixin_adapter,'_send_message',side_effect=accept_then_timeout):
            result=asyncio.run(adapter.send('owner','人工超时测试'))
        self.assertFalse(result.success)
        self.assertEqual(accepted,['人工超时测试'])

    def test_repeated_owner_queries_keep_native_message_id_dedup(self):
        accepted=[]
        async def handler(event):accepted.append(event.message_id)
        adapter=TextOnlyWeixinAdapter(PlatformConfig(enabled=True,token='fixture-only',extra={'account_id':'fixture@im.bot','dm_policy':'allowlist','allow_from':['owner'],'group_policy':'disabled'}),'owner',handler)
        adapter._poll_session=object()
        adapter._token=''  # Prevent the native typing-ticket background request.
        async def check():
            for ident in ('first','first','second'):
                await adapter._process_message({'from_user_id':'owner','to_user_id':'fixture@im.bot',
                    'message_id':ident,'item_list':[{'type':1,'text_item':{'text':'待办'}}]})
            await asyncio.gather(*list(adapter.inbound_tasks))
        asyncio.run(check())
        self.assertEqual(accepted,['first','second'])

    def test_gateway_does_not_retry_ambiguous_http_errors_quoting_rate_limits(self):
        box=self.box()
        self.add('new')
        gateway=WeixinGateway.__new__(WeixinGateway)
        gateway.owner_id='owner';gateway.account_id='fixture@im.bot'
        gateway.outbox=box
        gateway.commands=SimpleNamespace(close=lambda:None)
        gateway.status={}
        gateway.publish_status=lambda force=False:None
        reports=[]
        async def check():
            gateway.stop=asyncio.Event()
            poll=asyncio.get_running_loop().create_future()
            async def connect():return True
            async def disconnect():poll.cancel()
            async def send(chat_id,content):
                reports.append(content)
                gateway.stop.set()
                return SendResult(success=False,error='iLink POST sendmessage HTTP 504: upstream timeout; rate limit')
            gateway.adapter=SimpleNamespace(connect=connect,disconnect=disconnect,send=send,
                _poll_task=poll,_token_store=SimpleNamespace(get=lambda *args:'fixture-context'))
            with mock.patch('weixin_gateway.load_config',return_value={'notifications_enabled':True}), \
                    mock.patch('weixin_gateway.save_json'), \
                    mock.patch.object(asyncio.get_running_loop(),'add_signal_handler'):
                await gateway.run()
        asyncio.run(check())
        self.assertEqual(len(reports),1)
        self.assertEqual(gateway.status['last_error'],'notification_delivery_uncertain')
        box=self.box()
        self.assertEqual(box.status()['uncertain'],1)
        self.assertEqual(box.claim(),[])

    def test_stale_pending_notifications_are_skipped_without_sending(self):
        box = self.box()
        self.add('old-pending', '过期未发事项')
        self.assertEqual(box.collect(), 1)
        with closing(sqlite3.connect(self.base / 'weixin_outbox.sqlite3')) as db:
            with db:
                db.execute('UPDATE notifications SET created_at=?', (time.time() - 4 * 86400,))
        self.assertEqual(box.claim(), [])
        status = box.status()
        self.assertEqual(status['pending'], 0)
        self.assertEqual(status['skipped'], 1)
        with closing(sqlite3.connect(self.base / 'weixin_outbox.sqlite3')) as db:
            with db:
                db.execute("UPDATE notifications SET status='uncertain',created_at=?", (time.time() - 4 * 86400,))
        self.assertEqual(box.claim(), [])
        self.assertEqual(box.status()['uncertain'], 0)
        self.assertEqual(box.status()['skipped'], 1)

    def test_deduplicating_log_filter_suppresses_repeats(self):
        import logging
        from weixin_gateway import _DeduplicatingLogFilter
        flt = _DeduplicatingLogFilter(interval=60.0)
        r1 = logging.LogRecord('test', logging.ERROR, '', 1, 'poll error', (), None)
        r2 = logging.LogRecord('test', logging.ERROR, '', 1, 'poll error', (), None)
        r3 = logging.LogRecord('test', logging.ERROR, '', 1, 'other error', (), None)
        self.assertTrue(flt.filter(r1))
        self.assertFalse(flt.filter(r2))
        self.assertTrue(flt.filter(r3))


if __name__=='__main__':
    unittest.main()
