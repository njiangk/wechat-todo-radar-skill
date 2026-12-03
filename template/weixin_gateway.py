"""Owner-only Weixin endpoint using Hermes's native adapter and analysis runtime."""
import asyncio
import fcntl
import importlib
import json
import logging
import logging.handlers
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

BASE=Path.home()/'.wechat-notify-radar'
RUNTIME_ROOT=Path(os.environ.get('WECHAT_HERMES_RUNTIME',str(Path.home()/'.local/share/wechat-hermes'))).expanduser().resolve()
RUNTIME=RUNTIME_ROOT/'hermes-agent'
CONFIG=BASE/'weixin.json'

def load_config():
    config=json.loads(CONFIG.read_text())
    if not config.get('enabled') or not config.get('account_id') or not config.get('owner_id'):
        raise RuntimeError('weixin_not_paired')
    expected=RUNTIME_ROOT/'weixin-home'
    if Path(config.get('hermes_home','')).resolve()!=expected.resolve():
        raise RuntimeError('unexpected_weixin_profile')
    return config

def save_json(path,value):
    temporary=path.with_suffix('.new')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
    temporary.chmod(0o600)
    temporary.replace(path)

# Establish the dedicated profile before importing any Hermes module.
os.umask(0o077)
os.environ['HERMES_HOME']=str(RUNTIME_ROOT/'weixin-home')
os.environ['HERMES_SAFE_MODE']='1'
sys.path.insert(0,str(RUNTIME))
sys.path.insert(0,str(BASE))
from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.helpers import MessageDeduplicator
from weixin_commands import WeixinCommands
from weixin_outbox import NotificationOutbox, format_report


def load_weixin_adapter(hermes_home):
    try:
        return importlib.import_module('plugins.platforms.weixin.adapter')
    except ModuleNotFoundError:
        plugins_dir = Path(hermes_home) / 'plugins'
        if not (plugins_dir / 'weixin' / 'adapter.py').is_file():
            raise
        if str(plugins_dir) not in sys.path:
            sys.path.insert(0, str(plugins_dir))
        mod = importlib.import_module('weixin.adapter')
        if hasattr(mod, 'platform_kwargs'):
            import inspect
            from gateway.platform_registry import PlatformEntry, platform_registry
            kwargs = mod.platform_kwargs()
            if not platform_registry.is_registered(kwargs.get('name', 'weixin')):
                accepted = set(inspect.signature(PlatformEntry).parameters)
                platform_registry.register(PlatformEntry(**{k: v for k, v in kwargs.items() if k in accepted}))
        return mod


weixin_adapter = load_weixin_adapter(RUNTIME_ROOT / 'weixin-home')
WeixinAdapter = weixin_adapter.WeixinAdapter
load_weixin_account = weixin_adapter.load_weixin_account

class _MessageIdDeduplicator(MessageDeduplicator):
    def is_duplicate(self,message_id):
        # Identical commands with distinct native IDs are separate user queries.
        if message_id.startswith('content:'):
            return False
        return super().is_duplicate(message_id)

class TextOnlyWeixinAdapter(WeixinAdapter):
    """Never interpret analysis text or a quoted path as an attachment request."""
    def __init__(self,config,owner_id,handler):
        self.owner_id=owner_id
        self.owner_handler=handler
        self.inbound_tasks=set()
        super().__init__(config)
        self._dedup=_MessageIdDeduplicator()
        # The durable outbox owns retries. A timeout may already have delivered;
        # the native adapter otherwise retries it four times before returning.
        self._send_chunk_retries=0

    def extract_media(self,content):
        return [],content

    def extract_images(self,content):
        return [],content

    def extract_local_files(self,content):
        return [],content

    def _split_text(self,content):
        return [content] if len(content)<=1800 else super()._split_text(content)

    async def send(self,chat_id,content,reply_to=None,metadata=None):
        if chat_id!=self.owner_id:
            return SendResult(success=False,error='recipient_not_allowed')
        return await super().send(chat_id,content,reply_to,metadata)

    def _enqueue_text_event(self,event):
        task=asyncio.create_task(self.handle_message(event))
        self.inbound_tasks.add(task)
        task.add_done_callback(self.inbound_tasks.discard)

    async def handle_message(self,event):
        if event.source.chat_type!='dm' or event.source.user_id!=self.owner_id or event.source.chat_id!=self.owner_id:
            return
        await self.owner_handler(event)

    async def disconnect(self):
        for task in list(self.inbound_tasks):
            task.cancel()
        if self.inbound_tasks:
            await asyncio.gather(*list(self.inbound_tasks),return_exceptions=True)
        await super().disconnect()

class _DeduplicatingLogFilter(logging.Filter):
    def __init__(self, interval=60.0):
        super().__init__()
        self.interval = interval
        self._last_key = None
        self._last_ts = 0.0
        self._suppressed = 0

    def filter(self, record):
        msg = record.getMessage()
        key = (record.name, record.levelno, msg)
        now = time.monotonic()
        if key == self._last_key and now - self._last_ts < self.interval:
            self._suppressed += 1
            return False
        if self._suppressed and key == self._last_key:
            record.msg = f'{msg} (suppressed {self._suppressed} identical messages)'
            record.args = ()
        elif self._suppressed and key != self._last_key:
            # Reset counter when a new error message appears.
            pass
        self._last_key = key
        self._last_ts = now
        self._suppressed = 0
        return True


def _desktop_notify(title, text):
    script = 'on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"\nend run'
    try:
        subprocess.run(['osascript', '-e', script, title[:80], text[:200]], capture_output=True, timeout=5)
    except Exception:
        pass


class WeixinGateway:
    def __init__(self):
        config=load_config()
        self.owner_id=config['owner_id']
        self.account_id=config['account_id']
        credentials=load_weixin_account(config['hermes_home'],self.account_id)
        if not credentials or not credentials.get('token') or credentials.get('user_id')!=self.owner_id:
            raise RuntimeError('weixin_credential_owner_mismatch')
        platform=PlatformConfig(enabled=True,token=credentials['token'],gateway_restart_notification=False,
            extra={'account_id':self.account_id,'base_url':credentials['base_url'],'dm_policy':'allowlist',
                   'allow_from':[self.owner_id],'group_policy':'disabled','group_allow_from':[],
                   'split_multiline_messages':False})
        self.adapter=TextOnlyWeixinAdapter(platform,self.owner_id,self.handle)
        self.commands=WeixinCommands(BASE)
        self.outbox=NotificationOutbox(BASE)
        self.command_lock=asyncio.Lock()
        self.stop=asyncio.Event()
        self.status={'native_weixin_plugin':True,'owner_bound':True,'connected':False,
                     'started_at':time.time(),'last_inbound_at':None,'last_send_at':None,'last_error':None}
        self.last_status_write=0.0
        self.last_session_alert_at=0.0

    def publish_status(self,force=False):
        if not force and time.monotonic()-self.last_status_write<10:
            return
        config=load_config()
        self.status.update(connected=self.adapter.is_connected,
            notifications_enabled=bool(config.get('notifications_enabled',True)),
            waiting_for_first_message=not bool(self.adapter._token_store.get(self.account_id,self.owner_id)),
            outbox=self.outbox.status(),updated_at=time.time())
        save_json(BASE/'weixin_status.json',self.status)
        self.last_status_write=time.monotonic()

    async def handle(self,event):
        async with self.command_lock:
            self.status['last_inbound_at']=time.time()
            text=(event.text or '').strip()
            control=re.sub(r'^/hermes(?:\s+|$)','',text,flags=re.IGNORECASE).strip()
            try:
                if control in ('暂停汇报','/pause'):
                    config=load_config();config['notifications_enabled']=False;save_json(CONFIG,config)
                    reply='已暂停新待办微信汇报。数据库采集与待办审核继续运行；发送“恢复汇报”可继续接收。'
                elif control in ('恢复汇报','/resume'):
                    config=load_config();config['notifications_enabled']=True;save_json(CONFIG,config)
                    reply='已恢复新待办微信汇报。仍需在电脑审核页确认后才会加入 Todoist。'
                elif control in ('你好','连接测试','/start'):
                    reply='Hermes 微信已连接，仅你本人可使用。\n可发送：待办、今天待办、状态、帮助，或直接提问。\n新待办会在这里汇报；加入 Todoist 仍需在电脑审核页确认。'
                elif not text:
                    reply='当前入口支持文字指令。请发送“帮助”查看用法；附件不会被当作命令执行。'
                else:
                    reply=await asyncio.to_thread(self.commands.reply,text)
                result=await self.adapter.send(self.owner_id,reply,reply_to=event.message_id)
                if result.success:
                    self.status.update(last_send_at=time.time(),last_error=None)
                    print(json.dumps({'event':'owner_reply_sent','kind':'command','success':True}),flush=True)
                else:
                    self.status['last_error']='reply_delivery_failed'
            except asyncio.CancelledError:
                raise
            except Exception:
                self.status['last_error']='command_processing_failed'
                logging.error('Weixin owner command processing failed; details suppressed')
            self.publish_status(force=True)

    async def run(self):
        loop=asyncio.get_running_loop()
        for sig in (signal.SIGTERM,signal.SIGINT):
            loop.add_signal_handler(sig,self.stop.set)
        if not await self.adapter.connect():
            raise RuntimeError('native_weixin_connect_failed')
        self.publish_status(force=True)
        print(json.dumps({'gateway_ready':True,'owner_only':True,'native_plugin':True}),flush=True)
        try:
            while not self.stop.is_set():
                if self.adapter._poll_task is None or self.adapter._poll_task.done():
                    raise RuntimeError('native_weixin_poller_stopped')
                self.outbox.collect()
                config=load_config()
                context_ready=bool(self.adapter._token_store.get(self.account_id,self.owner_id))
                if config.get('notifications_enabled',True) and not context_ready:
                    outbox_status=self.outbox.status()
                    pending_count=outbox_status.get('pending',0)
                    now_mono=time.monotonic()
                    last_alert=getattr(self,'last_session_alert_at',0.0)
                    if pending_count>0 and now_mono-last_alert>=6*3600:
                        self.last_session_alert_at=now_mono
                        _desktop_notify('微信待办雷达机器人待激活',f'有 {pending_count} 条新待办待汇报，请在微信给机器人发送「你好」恢复推送。')
                if config.get('notifications_enabled',True) and context_ready:
                    rows=self.outbox.claim(limit=5)
                    if rows:
                        ids=[r['id'] for r in rows]
                        try:
                            result=await self.adapter.send(self.owner_id,format_report(rows))
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            self.outbox.mark_failed(ids,'send_outcome_unknown',uncertain=True)
                            self.status['last_error']='notification_delivery_uncertain'
                        else:
                            if result.success:
                                self.outbox.mark_sent(ids,receipt_id=result.message_id)
                                self.last_session_alert_at=0.0
                                self.status.update(last_send_at=time.time(),last_error=None)
                                print(json.dumps({'event':'todo_report_sent','candidates':len(rows),'success':True}),flush=True)
                            else:
                                reason=(result.error or '').strip().lower()
                                # Only native preflight/server rejections prove non-delivery.
                                # HTTP/transport errors may merely quote rate-limit text.
                                definite=reason in ('not connected','recipient_not_allowed') or reason.startswith(
                                    ('ilink sendmessage session not ready:', 'ilink sendmessage rate limited'))
                                self.outbox.mark_failed(ids,'session_not_ready' if definite else 'send_outcome_unknown',uncertain=not definite)
                                self.status['last_error']='notification_waiting_for_session' if definite else 'notification_delivery_uncertain'
                self.publish_status()
                try:
                    await asyncio.wait_for(self.stop.wait(),timeout=2)
                except TimeoutError:
                    pass
        finally:
            await self.adapter.disconnect()
            close=getattr(self.commands,'close',None)
            if close:close()
            self.outbox.close()
            self.status.update(connected=False,stopped_at=time.time(),updated_at=time.time())
            save_json(BASE/'weixin_status.json',self.status)


def _configure_logging():
    handler=logging.handlers.RotatingFileHandler(BASE/'weixin-error.log',maxBytes=1<<20,backupCount=1,encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    handler.addFilter(_DeduplicatingLogFilter(60.0))
    root=logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.ERROR)


def main():
    _configure_logging()
    with (BASE/'weixin-gateway.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('weixin_gateway_already_running')
        asyncio.run(WeixinGateway().run())

if __name__=='__main__':
    try:
        main()
    except Exception:
        print(json.dumps({'gateway_failed':True,'error':'weixin_gateway_start_or_runtime_failed'}),flush=True)
        raise SystemExit(1)
