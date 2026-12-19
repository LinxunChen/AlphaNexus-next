"""Resolve both live services before importing any production inspection code."""
import hashlib
import json
import os
import plistlib
import pwd
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RELEASES = Path.home() / 'Library/Application Support/AlphaNexus-next/runtime/releases'
SERVICES = {'worker': 'worker', 'web': 'serve'}


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def service(role):
    label = f'com.{pwd.getpwuid(os.getuid()).pw_name}.alphanexus-next.' + role
    config = plistlib.loads((Path.home() / 'Library/LaunchAgents' / (label + '.plist')).read_bytes())
    output = subprocess.check_output(['launchctl', 'print', f'gui/{os.getuid()}/{label}'],
                                     text=True, timeout=8, stderr=subprocess.DEVNULL)
    if config['Label'] != label:
        raise ValueError('启动标签不符')
    return config, [line.strip() for line in output.splitlines()]


def binding(db):
    db = Path(db).resolve(strict=True)
    from . import personal_services
    if personal_services.installed(db):
        return personal_services.binding(db)
    roots = set()
    for role, command in SERVICES.items():
        cfg, live = service(role)
        tree = Path(cfg['WorkingDirectory']).resolve(strict=True)
        args = [str(tree / '.venv/bin/python'), str(tree / 'scripts/run_qqqm.py'), command, '--db', str(db)]
        pos = live.index('arguments = {') + 1
        if (tree.parent != RELEASES or cfg['ProgramArguments'] != args or live[pos:pos+len(args)+1] != args + ['}']
                or 'state = running' not in live or 'program = ' + args[0] not in live
                or 'working directory = ' + str(tree) not in live
                or cfg['EnvironmentVariables'].get('PYTHONPATH') != str(tree / 'src')
                or (tree / 'data/runtime.sqlite').resolve(strict=True) != db):
            raise ValueError(f'{role} 进程与发布配置不一致')
        roots.add(tree)
    if len(roots) != 1:
        raise ValueError('正式后台与网页版本不同')
    tree = roots.pop()
    ident = json.loads((tree / 'release-id.json').read_bytes())['id']
    files = tree / 'release-files.json'
    manifest = json.loads(files.read_bytes())
    if (len(ident) != 64 or ident[:16] != tree.name or not (tree / '.venv/bin/python').is_file()
            or not {'scripts/run_qqqm.py', 'scripts/weekly_data_review.py',
                    'src/investment_assistant/weekly_review.py'} <= manifest.keys()):
        raise ValueError('发布身份不完整')
    for name, expected in manifest.items():
        if not name.startswith(('src/', 'config/', 'scripts/')):
            continue
        path = (tree / name).resolve(strict=True)
        if not path.is_relative_to(tree) or sha(path) != expected:
            raise ValueError('发布清单与正式文件不一致')
    for path in (tree / 'src').rglob('*.py'):
        if str(path.relative_to(tree)) not in manifest:
            raise ValueError('存在未登记正式代码')
    return dict(root=str(tree), database=str(db), release=ident, manifest=sha(files),
                interpreter=str(tree / '.venv/bin/python'))


def managed(db):
    return (ROOT / 'release-id.json').is_file() and (ROOT / 'data/runtime.sqlite').resolve() == Path(db).resolve()


def route(entry, args):
    if '--help' in args:
        return
    primary = (ROOT / 'data/runtime.sqlite').resolve()
    db = primary
    for i, arg in enumerate(args):
        if arg == '--db' and i+1 < len(args):
            db = Path(args[i+1]).resolve()
        elif arg.startswith('--db='):
            db = Path(arg[5:]).resolve()
    if not managed(db) and (primary.parent / "personal/installed.json").is_file():
        return
    if db != primary or not primary.exists():
        return
    try:
        active = binding(db)
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        raise SystemExit(f'无法核对正式版本，巡检受阻（{type(exc).__name__}），请核查两项服务和发布清单') from None
    target = Path(active['root'])
    if target == ROOT and sys.executable == active['interpreter']:
        return
    if target == ROOT and os.getenv('ALPHANEXUS_WEEKLY_ROUTED'):
        raise SystemExit('正式解释器无法核对')
    # Avoid importing source from the caller, even if PYTHONPATH was set by a developer.
    env = dict(os.environ, PYTHONPATH=str(target / 'src'), ALPHANEXUS_WEEKLY_ROUTED='1')
    os.execve(active['interpreter'], [active['interpreter'], '-B', str(target / 'scripts' / entry), *args], env)
