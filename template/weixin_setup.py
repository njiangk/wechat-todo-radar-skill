"""Pair the radar's dedicated Weixin channel using Hermes's native QR flow."""
import asyncio
import json
import logging
import os
from pathlib import Path
import sys

BASE=Path.home()/'.wechat-notify-radar'
RUNTIME_ROOT=Path(os.environ.get('WECHAT_HERMES_RUNTIME',str(Path.home()/'.local/share/wechat-hermes'))).expanduser().resolve()
HOME=RUNTIME_ROOT/'weixin-home'
RUNTIME=RUNTIME_ROOT/'hermes-agent'

def main():
    os.umask(0o077)
    HOME.mkdir(parents=True,mode=0o700,exist_ok=True)
    HOME.chmod(0o700)
    os.environ['HERMES_HOME']=str(HOME)
    os.environ['HERMES_SAFE_MODE']='1'
    sys.path.insert(0,str(RUNTIME))
    sys.path.insert(0,str(BASE))
    from weixin_gateway import load_weixin_adapter
    adapter=load_weixin_adapter(HOME)
    import qrcode
    logging.basicConfig(level=logging.ERROR)
    def show_qr(value,url,**kwargs):
        destination=BASE/'weixin-login.png'
        temporary=BASE/'weixin-login.new.png'
        qrcode.make(url or value).save(temporary)
        temporary.chmod(0o600)
        temporary.replace(destination)
        print(json.dumps({'qr_ready':True,'image':str(destination)}),flush=True)
    adapter._print_qr=show_qr
    credentials=asyncio.run(adapter.qr_login(str(HOME),timeout_seconds=480))
    if not credentials:
        raise SystemExit('Weixin pairing did not complete; credentials were not printed')
    owner=credentials.get('user_id','').strip()
    if not owner:
        raise SystemExit('QR pairing returned no owner identity; gateway remains disabled')
    config={'enabled':True,'account_id':credentials['account_id'],'owner_id':owner,'hermes_home':str(HOME),'notifications_enabled':True}
    path=BASE/'weixin.json'
    temporary=path.with_suffix('.new')
    temporary.write_text(json.dumps(config,ensure_ascii=False,indent=2)+'\n')
    temporary.chmod(0o600)
    temporary.replace(path)
    print(json.dumps({'paired':True,'owner_bound':True,'credentials_saved_privately':True}),flush=True)

if __name__=='__main__':
    main()
