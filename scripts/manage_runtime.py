"""Prepare and apply an explicit macOS LaunchAgent plan for the isolated runtime.

`prepare` only writes inside data/. `install` changes user configuration and
must be separately authorized after reviewing the generated plan.
"""

import argparse
import ctypes
import errno
import hashlib
import json
import os
import plistlib
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCH_PREFIX = f"com.{pwd.getpwuid(os.getuid()).pw_name}.alphanexus-next"
LABELS = {'worker': f'{LAUNCH_PREFIX}.worker', 'serve': f'{LAUNCH_PREFIX}.web'}


def copy_release_file(source, target):
    """Use private inodes even for identical dependencies. Never edit the source release."""
    if os.path.lexists(target) or source.is_symlink() or not source.is_file():
        raise ValueError("expected a regular source and a new release file")
    if sys.platform == "darwin":
        clone = ctypes.CDLL(None, use_errno=True).clonefile
        if not clone(os.fsencode(source), os.fsencode(target), 0):
            return "clone"
        error = ctypes.get_errno()
        if error not in (errno.ENOTSUP, errno.EXDEV, errno.ENOSYS, errno.EINVAL):
            raise OSError(error, os.strerror(error))
    with source.open("rb") as reader, target.open("xb") as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)
    shutil.copystat(source, target)
    return "copy"


def build_release(installer, stage, previous, folder, files, overlay, final):
    """Build a new staging tree using the existing installer's proof and environment rules."""
    ops = installer.ops
    stage.mkdir(parents=True, exist_ok=False)
    methods = {"clone": 0, "copy": 0, "link": 0}
    expected = files | overlay
    for name, digest in expected.items():
        rel = Path(name)
        if not rel.parts or rel.is_absolute() or ".." in rel.parts:
            raise ValueError("invalid release path")
        base = folder if name in overlay else previous
        source, dest = base / rel, stage / rel
        if source.parent.resolve() != source.parent or dest.parent.resolve() != dest.parent:
            raise ValueError("linked release directory")
        dest.parent.mkdir(exist_ok=True, parents=True)
        if source.is_symlink():
            link = os.readlink(source)
            if (rel.parts[0] != ".venv" or os.path.isabs(link)
                    or not source.resolve(strict=True).is_relative_to(base / ".venv")
                    or not (dest.parent / link).resolve().is_relative_to(stage / ".venv")):
                raise ValueError("release link escapes environment")
            dest.symlink_to(link)
            methods["link"] += 1
        else:
            methods[copy_release_file(source, dest)] += 1
        if ops.stamp(dest) != digest or not source.is_symlink() and dest.samefile(source):
            raise ValueError(f"invalid independent copy: {name}")
    ops.python_environment(stage, final)
    proofs = installer.layout(stage)
    ops.save(stage / "release-files.json", {name: ops.stamp(stage / name) for name in expected})
    ops.save(stage / "retained-source-proofs.json", proofs)
    return methods


def service_python(venv):
    """Check both the executable and the standard-library base used by launchd."""
    executable = (venv / 'bin/python').resolve(strict=True)
    settings = dict(line.split(' = ', 1) for line in (venv / 'pyvenv.cfg').read_text().splitlines() if ' = ' in line)
    base_bin = Path(settings['home']).resolve(strict=True)
    if any('codex-runtimes' in path.parts for path in (executable, base_bin)):
        raise SystemExit('后台服务仍依赖 Codex 更新缓存。请先将项目虚拟环境指向独立 Python，再安装服务。')
    return executable


def selected_release(path, label, entry, args):
    """Recognize only managed releases which bind to this project's canonical data."""
    if not path.is_file():
        return None
    item = plistlib.loads(path.read_bytes())
    root = Path(item['WorkingDirectory']).resolve()
    parent = Path.home() / 'Library/Application Support/AlphaNexus-next/runtime/releases'
    if root.parent != parent:
        return None
    marker = json.loads((root / 'release-id.json').read_bytes())
    if (root.name != marker['id'][:16] or item['Label'] != label
            or item['ProgramArguments'] != [str(root / '.venv/bin/python'), str(root / entry), *args]
            or (root / 'data/runtime.sqlite').resolve(strict=True) != (ROOT / 'data/runtime.sqlite').resolve(strict=True)):
        raise SystemExit('已安装的隔离发布版本或正式数据库不符')
    service_python(root / '.venv')
    return item


def prepare():
    service_python(ROOT / '.venv')
    destination = ROOT / 'data/service-plan'
    destination.mkdir(parents=True, exist_ok=True)
    logs = ROOT / 'data/service-logs'
    logs.mkdir(exist_ok=True)
    items = []
    for command, label in LABELS.items():
        payload = {'Label': label, 'ProgramArguments': [str(ROOT / '.venv/bin/python'), str(ROOT / 'scripts/run_qqqm.py'), command],
                   'WorkingDirectory': str(ROOT), 'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 30,
                   'ProcessType': 'Interactive' if command == 'serve' else 'Background',
                   'EnvironmentVariables': {'PYTHONUNBUFFERED': '1'},
                   'StandardOutPath': str(logs / (command + '.log')), 'StandardErrorPath': str(logs / (command + '.error.log'))}
        path = destination / (label + '.plist')
        existing = Path.home() / 'Library/LaunchAgents' / path.name
        selected = selected_release(existing, label, 'scripts/run_qqqm.py',
                                    [command, '--db', str((ROOT/'data/runtime.sqlite').resolve())])
        if selected is not None:
            payload = selected
        path.write_bytes(plistlib.dumps(payload))
        items.append({'label': label, 'source': str(path), 'destination': str(Path.home() / 'Library/LaunchAgents' / path.name),
                      'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    plan = {'root': str(ROOT), 'uid': os.getuid(), 'items': items, 'port': 8767,
            'database': str(ROOT / 'data/runtime.sqlite'), 'requires_approval': True,
            'behavior': '登录后常驻；退出30秒后重启；睡眠不执行，唤醒后补查；关机期间不运行，不自动唤醒。',
            'production_isolation': '仅新标签、新运行库和8767；不修改旧LaunchAgent、旧库或旧端口。'}
    (destination / 'plan.json').write_text(json.dumps(plan, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(plan, ensure_ascii=False, indent=2))


def install(pids):
    service_python(ROOT / '.venv')
    plan_path = ROOT / 'data/service-plan/plan.json'
    plan = json.loads(plan_path.read_text())
    if plan['root'] != str(ROOT) or plan['uid'] != os.getuid():
        raise SystemExit('service plan does not match this workspace/user')
    # Verify the entire plan before stopping any approved development process.
    for item in plan['items']:
        source, target = Path(item['source']), Path(item['destination'])
        if hashlib.sha256(source.read_bytes()).hexdigest() != item['sha256']:
            raise SystemExit('prepared service plan changed')
        if target.exists() and target.read_bytes() != source.read_bytes():
            raise SystemExit('existing LaunchAgent differs; review before replacing')
    for pid in pids:
        command = subprocess.check_output(['ps', '-p', str(pid), '-o', 'command='], text=True).strip()
        cwd = subprocess.check_output(['/usr/sbin/lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn'], text=True)
        if 'scripts/run_qqqm.py' not in command or ('n' + str(ROOT) + '\n') not in cwd:
            raise SystemExit('refusing to stop a process outside the approved isolated workspace')
    for pid in pids:
        os.kill(pid, 15)
    for item in plan['items']:
        target = Path(item['destination'])
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/' + item['label']],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            continue
        shutil.copyfile(item['source'], target)
        subprocess.run(['launchctl', 'bootstrap', f'gui/{os.getuid()}', str(target)], check=True)
    print('LaunchAgents installed; verify HTTP, current process paths and persisted ticks separately.')


def status():
    for label in LABELS.values():
        subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/{label}'], check=False)


def prepare_web_update():
    """Prepare only the installed Web's resource-policy change for approval."""
    target = Path.home() / 'Library/LaunchAgents' / (LABELS['serve'] + '.plist')
    original = target.read_bytes()
    payload = plistlib.loads(original)
    selected = selected_release(target, LABELS['serve'], 'scripts/run_qqqm.py',
                                ['serve', '--db', str((ROOT/'data/runtime.sqlite').resolve())])
    if selected is None and (payload['Label'] != LABELS['serve'] or payload['WorkingDirectory'] != str(ROOT)):
        raise SystemExit('installed Web does not match this workspace')
    if selected is None and payload['ProgramArguments'] != [str(ROOT / '.venv/bin/python'), str(ROOT / 'scripts/run_qqqm.py'), 'serve']:
        raise SystemExit('installed Web command differs; review before updating')
    previous = payload.get('ProcessType')
    payload['ProcessType'] = 'Interactive'
    folder = ROOT / 'data/service-plan/web-update'
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / target.name
    source.write_bytes(plistlib.dumps(payload))
    plan = {'root': str(ROOT), 'uid': os.getuid(), 'source': str(source), 'target': str(target),
            'before_sha256': hashlib.sha256(original).hexdigest(),
            'after_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'change': {'ProcessType': [previous, 'Interactive']}, 'requires_approval': True,
            'scope': 'Only new Web resource policy and restart; no worker, timer, wake, credentials or business data change.'}
    (folder / 'plan.json').write_text(json.dumps(plan, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(plan, ensure_ascii=False, indent=2))


def apply_web_update():
    """Apply the reviewed plan only after explicit configuration authorization."""
    folder = ROOT / 'data/service-plan/web-update'
    plan = json.loads((folder / 'plan.json').read_text())
    target = Path.home() / 'Library/LaunchAgents' / (LABELS['serve'] + '.plist')
    source = folder / target.name
    if plan['root'] != str(ROOT) or plan['uid'] != os.getuid() or plan['target'] != str(target) or plan['source'] != str(source):
        raise SystemExit('Web plan does not match this workspace/user')
    original, proposed = target.read_bytes(), source.read_bytes()
    if hashlib.sha256(proposed).hexdigest() != plan['after_sha256']:
        raise SystemExit('prepared Web source changed')
    if hashlib.sha256(original).hexdigest() != plan['before_sha256']:
        raise SystemExit('installed Web changed; prepare and review again')
    expected = plistlib.loads(original)
    expected['ProcessType'] = 'Interactive'
    if plistlib.loads(proposed) != expected:
        raise SystemExit('Web plan changes more than ProcessType')
    backup = folder / ('before-' + plan['before_sha256'] + '.plist')
    backup.write_bytes(original)
    domain = f'gui/{os.getuid()}'
    subprocess.run(['launchctl', 'bootout', domain, str(target)], check=True)
    try:
        target.write_bytes(proposed)
        subprocess.run(['launchctl', 'bootstrap', domain, str(target)], check=True)
    except Exception:
        target.write_bytes(original)
        subprocess.run(['launchctl', 'bootstrap', domain, str(target)], check=False)
        raise
    print('Web policy updated. Verify fresh-process HTTP and actual browser reads; worker unchanged.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['prepare', 'install', 'status', 'prepare-web-update', 'apply-web-update', 'check-python'])
    parser.add_argument('--replace-development-pids', nargs='*', type=int, default=[])
    args = parser.parse_args()
    if args.command == 'prepare':
        prepare()
    elif args.command == 'install':
        install(args.replace_development_pids)
    elif args.command == 'check-python':
        print(service_python(ROOT / '.venv'))
    elif args.command == 'prepare-web-update':
        prepare_web_update()
    elif args.command == 'apply-web-update':
        apply_web_update()
    else:
        status()
