"""Maintain the radar's isolated Hermes stable runtime and its launchd services."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import urllib.request

BASE = Path(__file__).resolve().parent
RUNTIME = Path.home() / '.local/share/wechat-hermes'
SOURCE = RUNTIME / 'hermes-agent'
HERMES = RUNTIME / 'venv/bin/hermes'
LAUNCHD_PREFIX = os.environ.get('RADAR_LAUNCHD_PREFIX', 'com.example')
SERVICES = (f'{LAUNCHD_PREFIX}.wechat-notify-radar', f'{LAUNCHD_PREFIX}.wechat-hermes-gateway')
STATUS = BASE / 'hermes-update-status.json'
SMOKE = (
    "import json,hermes_backend; "
    "value=json.loads(hermes_backend.chat('只读升级检查，仅返回JSON，不调用工具。',"
    "'返回 {\"ok\":true}。',True,timeout=45)); "
    "assert value.get('ok') is True; print('Hermes real-model smoke passed')"
)


def _proxy_env(base_env=None):
    env = dict(os.environ if base_env is None else base_env)
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for prefix in (str(Path.home() / ".local/bin"), "/opt/homebrew/bin"):
        if prefix not in path_parts:
            path_parts.insert(0, prefix)
    env["PATH"] = os.pathsep.join(path_parts)
    if not any(env.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")):
        for scheme, value in urllib.request.getproxies().items():
            if scheme in ("http", "https", "all", "no") and value:
                env[scheme.upper() + "_PROXY"] = value
    no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [p.strip() for p in no_proxy.split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in parts:
            parts.append(host)
    env["NO_PROXY"] = ",".join(parts)
    env["no_proxy"] = env["NO_PROXY"]
    return env


def run(args, **kwargs):
    return subprocess.run([str(arg) for arg in args], check=True, **kwargs)


def version(source=SOURCE):
    return subprocess.check_output(
        ['git', 'describe', '--tags', '--exact-match'], cwd=source, text=True).strip()


def latest_release():
    # Reuse gh's existing authentication instead of an anonymous shared-IP quota.
    last_error = None
    for attempt in range(3):
        try:
            release = json.loads(subprocess.check_output(
                ['gh', 'api', 'repos/NousResearch/hermes-agent/releases/latest'],
                text=True, timeout=30, env=_proxy_env()))
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2)
    else:
        raise last_error
    tag = release.get('tag_name', '')
    if release.get('draft') or release.get('prerelease') or not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
        raise RuntimeError('GitHub did not return a stable release')
    return tag, release['html_url']


def save_status(data):
    temporary = STATUS.with_suffix('.new')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    temporary.chmod(0o600)
    temporary.replace(STATUS)


def check(notify=False):
    installed = version()
    latest, url = latest_release()
    older = tuple(map(int, installed.lstrip('v').split('.'))) < tuple(map(int, latest[1:].split('.')))
    previous = json.loads(STATUS.read_text()) if STATUS.exists() else {}
    data = {'checked_at': datetime.now().isoformat(timespec='seconds'),
            'installed': installed, 'latest': latest, 'update_available': older,
            'release_url': url, 'notified_release': previous.get('notified_release')}
    if notify and older and data['notified_release'] != latest:
        message = f'Hermes {latest} 已发布。运行 hermes_maintenance.py --upgrade 验证并升级。'
        run(['osascript', '-e', 'on run argv\ndisplay notification (item 1 of argv) with title "Hermes 稳定版更新"\nend run', message])
        data['notified_release'] = latest
    save_status(data)
    print(json.dumps(data, ensure_ascii=False), flush=True)
    return latest


def sync_dependencies(root):
    env = _proxy_env()
    env['UV_PROJECT_ENVIRONMENT'] = str(root / 'venv')
    run(['uv', 'sync', '--frozen', '--no-dev', '--extra', 'messaging',
         '--project', root / 'hermes-agent'], env=env)


def ensure_weixin_plugin(root):
    """Install/update the external official weixin plugin when core no longer bundles it."""
    if (root / 'hermes-agent' / 'plugins' / 'platforms' / 'weixin' / 'adapter.py').is_file():
        return
    if not (root / 'hermes-agent' / 'plugin-catalog' / 'weixin.yaml').is_file():
        return
    weixin_home = root / 'weixin-home'
    weixin_home.mkdir(mode=0o700, exist_ok=True)
    env = _proxy_env()
    env['HERMES_HOME'] = str(weixin_home)
    env['HERMES_SAFE_MODE'] = '1'
    env.pop('WECHAT_HERMES_RUNTIME', None)
    cmd = [root / 'venv/bin/hermes', 'plugins', 'install', 'weixin', '--yes-deps', '--enable']
    if (weixin_home / 'plugins' / 'weixin').exists():
        cmd.append('--force')
    run(cmd, cwd=root / 'hermes-agent', env=env, stdin=subprocess.DEVNULL)
    if not (weixin_home / 'plugins' / 'weixin' / 'adapter.py').is_file():
        raise RuntimeError('weixin_plugin_install_failed')


def verify(root):
    env = os.environ.copy()
    env['WECHAT_HERMES_RUNTIME'] = str(root)
    python = root / 'venv/bin/python'
    run([python, '-m', 'unittest', '-v', 'test_dbsnapshot', 'test_dbsource', 'test_watcher', 'test_review', 'test_feedback', 'test_weixin', 'test_hermes_maintenance', 'test_hermes_worker'], cwd=BASE, env=env)
    run([python, '-c', SMOKE], cwd=BASE, env=env, timeout=60)


def prepare(tag):
    root = RUNTIME / 'staging' / tag
    source = root / 'hermes-agent'
    if not source.exists():
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        run(['git', 'clone', '--quiet', '--depth', '1', '--branch', tag,
             'https://github.com/NousResearch/hermes-agent.git', source], env=_proxy_env())
    if version(source) != tag:
        raise RuntimeError('Staging checkout does not match the selected release')
    if subprocess.check_output(['git', 'status', '--porcelain'], cwd=source, text=True).strip():
        raise RuntimeError('Staging checkout has local changes; preserve and inspect them first')
    home = root / 'home'
    home.mkdir(mode=0o700, exist_ok=True)
    shutil.copy2(RUNTIME / 'home/config.yaml', home / 'config.yaml')
    (home / 'config.yaml').chmod(0o600)
    (root / 'weixin-home').mkdir(mode=0o700, exist_ok=True)
    sync_dependencies(root)
    ensure_weixin_plugin(root)
    verify(root)
    return root


def loaded(label):
    return subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/{label}'],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def resume(labels):
    errors = []
    for label in labels:
        result = subprocess.run(['launchctl', 'bootstrap', f'gui/{os.getuid()}',
                                 str(Path.home() / 'Library/LaunchAgents' / (label + '.plist'))])
        if result.returncode:
            errors.append(label)
    if errors:
        raise RuntimeError('Services need recovery: ' + ', '.join(errors))


@contextmanager
def paused_services():
    stopped = []
    resume_state = {'safe': True}
    try:
        for label in SERVICES:
            if loaded(label):
                run(['launchctl', 'bootout', f'gui/{os.getuid()}/{label}'])
                stopped.append(label)
        yield resume_state
    finally:
        if resume_state['safe']:
            resume(stopped)


def backup():
    destination = RUNTIME / 'upgrade-backups' / datetime.now().strftime('%Y%m%d-%H%M%S')
    destination.mkdir(parents=True, mode=0o700)
    for name in ('hermes-agent', 'venv', 'home', 'weixin-home'):
        shutil.copytree(RUNTIME / name, destination / name, symlinks=True,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', 'cache', '*.sock'))
    print(f'Upgrade backup: {destination}', flush=True)
    return destination


def prune_old_artifacts(keep_backups=1):
    """Keep only the newest upgrade backups and remove finished staging checkouts."""
    backups_dir = RUNTIME / 'upgrade-backups'
    if backups_dir.is_dir():
        dirs = sorted((p for p in backups_dir.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
        for old in dirs[max(0, int(keep_backups)):]:
            shutil.rmtree(old, ignore_errors=True)
    staging_dir = RUNTIME / 'staging'
    if staging_dir.is_dir():
        for old in list(staging_dir.iterdir()):
            if old.is_dir():
                shutil.rmtree(old, ignore_errors=True)


def restore(saved):
    # Only used before the services resume: no new inbound messages are rewound.
    failed = saved / 'failed-attempt'
    failed.mkdir(mode=0o700)
    for name in ('hermes-agent', 'venv', 'home', 'weixin-home'):
        current = RUNTIME / name
        if current.exists() or current.is_symlink():
            current.rename(failed / name)
        shutil.copytree(saved / name, current, symlinks=True)
    print(f'Restored the pre-upgrade runtime from {saved}', flush=True)


def upgrade():
    tag = check()
    if version() == tag:
        print(f'Already on the latest stable release: {tag}', flush=True)
        return
    if subprocess.check_output(['git', 'status', '--porcelain'], cwd=SOURCE, text=True).strip():
        raise RuntimeError('Live Hermes checkout has local changes; preserve them before updating')
    staged = prepare(tag)
    if latest_release()[0] != tag:
        raise RuntimeError('A newer release appeared during validation; rerun to validate it first')
    env = _proxy_env()
    env['HERMES_HOME'] = str(RUNTIME / 'home')
    env.pop('WECHAT_HERMES_RUNTIME', None)
    with paused_services() as resume_state:
        saved = backup()
        resume_state['safe'] = False
        try:
            run([HERMES, 'update', '--backup', '--yes', '--no-gateway-restart'], cwd=SOURCE, env=env)
            if version() != tag:
                raise RuntimeError('Official updater selected an unvalidated release')
            # The embedded SDK uses this venv directly; match it to the release lock as well.
            sync_dependencies(RUNTIME)
            ensure_weixin_plugin(RUNTIME)
            verify(RUNTIME)
            resume_state['safe'] = True
        except BaseException:
            restore(saved)
            resume_state['safe'] = True
            raise
    if loaded(f'{LAUNCHD_PREFIX}.wechat-review'):
        run(['launchctl', 'kickstart', '-k', f'gui/{os.getuid()}/{LAUNCHD_PREFIX}.wechat-review'])
    prune_old_artifacts(keep_backups=1)
    check()
    print(f'Upgraded to {tag}; the previously loaded radar and gateway services were resumed.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Check the latest stable release (default)')
    mode.add_argument('--upgrade', action='store_true', help='Stage, test, back up and apply the stable update')
    parser.add_argument('--notify', action='store_true', help='Show one desktop notice per newer stable release')
    args = parser.parse_args()
    os.umask(0o077)
    with (BASE / 'hermes-update.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.upgrade:
                raise SystemExit('Hermes maintenance is already running')
            print('Hermes maintenance is running; this scheduled check was skipped.', flush=True)
            return
        if args.upgrade:
            upgrade()
        else:
            check(args.notify)


if __name__ == '__main__':
    main()
