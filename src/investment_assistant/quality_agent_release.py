"""Independent publisher. Candidate code cannot edit this policy or its verifier."""
import ast
import fcntl
import hashlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

from .notification_store import model_routes
from .storage import connection

# Pure presentation changes can be proven outside scoring/source/permission code.
# Other fixes remain fully investigated and tested, but require human publication.
AUTO_FILES = {'src/investment_assistant/issue_group_presentation.py',
              'src/investment_assistant/collection_presentation.py',
              'src/investment_assistant/refresh_presentation.py',
              'src/investment_assistant/time_presentation.py',
              'src/investment_assistant/asset_labels.py'}
TRUSTED_TESTS = ['tests/test_quality_alert_regressions.py', 'tests/test_generic_issue_grouping.py',
                 'tests/test_market_notifications.py', 'tests/test_issue_explanations.py',
                 'tests/test_quality_commands.py', 'tests/test_notification_presentation.py']
FORBIDDEN = {'open', 'exec', 'eval', 'compile', '__import__', 'getattr', 'setattr', 'globals', 'locals',
             'write_text', 'write_bytes', 'unlink', 'system', 'popen', 'connect', 'send', 'sendall',
             'read_text', 'read_bytes', 'environ', 'exit', 'kill', '__builtins__',
             'sys', 'os', 'modules', 'builtins', 'remove', 'rmdir', 'rename', 'write', 'truncate'}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def changed_files(root, work):
    result = []
    for folder in ('src', 'tests'):
        names = {str(p.relative_to(work)) for p in (work/folder).rglob('*') if p.is_file() and '__pycache__' not in p.parts}
        names |= {str(p.relative_to(root)) for p in (root/folder).rglob('*') if p.is_file() and '__pycache__' not in p.parts}
        for name in sorted(names):
            a, b = root/name, work/name
            if a.is_symlink() or b.is_symlink():
                raise ValueError('candidate symlink refused')
            if not b.exists() or not a.exists() or sha(a) != sha(b):
                result.append(name)
    return result


def eligible(root, work, changes):
    if not changes or any(name not in AUTO_FILES and not name.startswith('tests/test_') for name in changes):
        return False
    for name in changes:
        path = work/name
        if not path.is_file() or name.startswith('tests/'):
            continue
        original, candidate = ast.parse((root/name).read_text()), ast.parse(path.read_text())
        def imports(tree):
            return [ast.dump(n) for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
        if imports(original) != imports(candidate):
            return False
        def outer(tree):
            return [ast.dump(n) for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        if outer(original) != outer(candidate):
            return False
        functions = {n.name: n for n in original.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for function in (n for n in candidate.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            old = functions.get(function.name)
            if old and (ast.dump(old.args) != ast.dump(function.args) or [ast.dump(d) for d in old.decorator_list] != [ast.dump(d) for d in function.decorator_list]):
                return False
            if not old and (function.decorator_list or function.args.defaults or function.args.kw_defaults):
                return False
        for node in ast.walk(candidate):
            if isinstance(node, (ast.Global, ast.Nonlocal, ast.Delete)):
                return False
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, (ast.Subscript, ast.Attribute)) for t in targets):
                    return False
            if isinstance(node, ast.Name) and (node.id in FORBIDDEN or node.id.startswith('__')):
                return False
            if isinstance(node, ast.Attribute) and (node.attr in FORBIDDEN or node.attr.startswith('_')):
                return False
    return True


def request_publication(tools, run_id):
    from .pipeline import digest
    if not tools.work.exists():
        return {'status': 'needs_user', 'reason': '没有候选修改，不能认定代码已修复。'}
    changes = changed_files(tools.root, tools.work)
    if not eligible(tools.root, tools.work, changes):
        return {'status': 'needs_user', 'reason': '候选修改超出可证明低风险的自动发布范围，修复与测试已保留。', 'files': changes}
    if not any(g['exit_code'] == 0 and any(r['exit_code'] != 0 and r.get('original_code') and r.get('assertion_failure') and
               r.get('tests_hash') == g.get('tests_hash') and r['paths'] == g['paths'] for r in tools.test_receipts)
               for g in tools.test_receipts):
        return {'status': 'needs_user', 'reason': '缺少原代码失败、相同复现修复后通过的完整证据。'}
    if tools.remaining() < 120:
        return {'status': 'needs_user', 'reason': '剩余时间不足以安全发布及回滚。'}
    baseline = tools.baseline
    if any((sha(tools.root/name) if (tools.root/name).is_file() else None) != old for name, old in baseline.items()):
        return {'status': 'needs_user', 'reason': '正式代码在调查期间发生变化，未覆盖已有修改。'}
    manifest = {'run_id': run_id, 'root': str(tools.root), 'primary': str(tools.primary),
        'work': str(tools.work), 'files': changes, 'baseline': baseline,
        'candidate': {n: sha(tools.work/n) for n in changes}, 'created_at': datetime.now(UTC).isoformat(), 'deadline': (datetime.now(UTC)+timedelta(seconds=tools.remaining())).isoformat()}
    path = tools.run_dir/'release.json'
    if path.exists():
        return {'status': 'needs_user', 'reason': '该故障已经提交过一次自动发布。'}
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    log = (tools.run_dir/'release.log').open('ab')
    try:
        process = subprocess.Popen([sys.executable, '-m', 'investment_assistant.quality_agent_release', str(path)],
            cwd=tools.root, env={'PATH': '/usr/bin:/bin', 'PYTHONPATH': str(tools.root/'src')},
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        log.close()
    return {'status': 'queued', 'pid': process.pid, 'identity': digest(manifest), 'files': changes}


def ledger(primary):
    from .pipeline import digest
    from .quality import protection
    result = {}
    for path in set(model_routes(primary).values()):
        with connection(path, readonly=True) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            value = protection(conn)
            for table in ('model_activation', 'model_implementation_reviews', 'observation_models'):
                if table in tables:
                    value[table] = {str(r[0]): digest(tuple(r)[1:]) for r in conn.execute('SELECT rowid,* FROM '+table)}
            result[str(path)] = value
    return result


def retained(before, after):
    return all(after.get(path, {}).get(table, {}).get(key) == value
               for path, tables in before.items() for table, rows in tables.items() for key, value in rows.items())


def reload_services():
    for label in ('worker', 'web'):
        subprocess.run(['launchctl', 'kickstart', '-k', f'gui/{os.getuid()}/com.{pwd.getpwuid(os.getuid()).pw_name}.alphanexus-next.{label}'],
                       check=True, capture_output=True, timeout=15)


def healthy(max_seconds=40):
    """Bound the complete probe, including response reads, with rollback time separate."""
    deadline = time.monotonic() + max(0, max_seconds)
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='quality-release-readback')
    def probe(route, timeout):
        with urlopen('http://127.0.0.1:8767'+route, timeout=timeout) as response:
            return response.status == 200 and isinstance(json.load(response), dict)
    try:
        for attempt in range(3):
            try:
                for route in ('/api/health', '/api/data?view=summary', '/api/product'):
                    allowance = min(10, deadline-time.monotonic())
                    if allowance <= 0:
                        return False
                    future = pool.submit(probe, route, allowance)
                    if not future.result(timeout=allowance):
                        raise ValueError('readback unavailable')
                return time.monotonic() <= deadline
            except FutureTimeout:
                # A pending read cannot publish anything; do not pile up more probes.
                return False
            except (OSError, ValueError):
                delay = min(1, deadline-time.monotonic())
                if delay <= 0 or attempt == 2:
                    return False
                time.sleep(delay)
        return False
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def apply_release(path, *, verify=None, reload=None, check=None):
    from .quality_agent_tools import AgentTools
    path = Path(path).resolve()
    manifest = json.loads(path.read_text())
    root, work, primary = (Path(manifest[k]).resolve() for k in ('root', 'work', 'primary'))
    if not path.is_relative_to(primary.parent/'local-artifacts/quality-agent') or work != path.parent/'workspace':
        raise ValueError('release manifest outside owned artifact directory')
    receipt_path = path.with_name('release-receipt.json')
    if receipt_path.exists():
        return json.loads(receipt_path.read_text())
    root.joinpath('data').mkdir(exist_ok=True)
    with (root/'data/.quality-publication.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        changes = manifest['files']
        if (changed_files(root, work) != changes or not eligible(root, work, changes)
                or any(sha(work/n) != h for n, h in manifest['candidate'].items())
                or any((sha(root/n) if (root/n).is_file() else None) != h for n, h in manifest['baseline'].items())):
            raise ValueError('publication baseline or candidate changed')
        if verify is None:
            tools = AgentTools(root, primary, {}, path.parent, remaining=lambda: min(120, (datetime.fromisoformat(manifest['deadline'])-datetime.now(UTC)).total_seconds()))
            tools.work = work
            # Copy verification from formal code, outside the candidate's writable sandbox.
            verification = path.parent/'verification'
            shutil.copytree(root/'tests', verification/'tests')
            receipt = tools.run_tests([str(verification/t) for t in TRUSTED_TESTS], trusted=True)
            def verify():
                return receipt['exit_code'] == 0
        if not verify():
            result: dict = {'status': 'rejected', 'reason': '固定保护测试未通过'}
            receipt_path.write_text(json.dumps(result, ensure_ascii=False))
            return result
        if manifest.get('deadline') and (datetime.fromisoformat(manifest['deadline'])-datetime.now(UTC)).total_seconds() < 120:
            result = {'status': 'rejected', 'reason': '保护测试完成后剩余时间不足，未发布。'}
            receipt_path.write_text(json.dumps(result, ensure_ascii=False))
            return result
        def remaining():
            return ((datetime.fromisoformat(manifest['deadline'])-datetime.now(UTC)).total_seconds()
                    if manifest.get('deadline') else 120)
        before = ledger(primary)
        if remaining() < 110:
            result = {'status': 'rejected', 'reason': '记录核对后剩余时间不足，未发布。'}
            receipt_path.write_text(json.dumps(result, ensure_ascii=False))
            return result
        backup = path.parent/'before-publication'
        backup.mkdir()
        applied = []
        try:
            for name in changes:
                target = root/name
                if target.exists():
                    saved = backup/name
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, saved)
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_suffix('.quality-tmp')
                shutil.copy2(work/name, temporary)
                os.replace(temporary, target)
                applied.append(name)
            (reload or reload_services)()
            if remaining() <= 45:
                raise TimeoutError('reserved rollback time reached')
            passed = check() if check else healthy(max_seconds=min(40, remaining()-45))
            if not passed or not retained(before, ledger(primary)) or remaining() <= 35:
                raise RuntimeError('post-publication validation failed')
            result = {'status': 'verified', 'files': applied, 'at': datetime.now(UTC).isoformat(),
                      'qualification': '服务发布验收通过；数据恢复仍以实际核验为准。'}
        except BaseException as exc:
            for name in applied:
                target, saved = root/name, backup/name
                if saved.exists():
                    shutil.copy2(saved, target)
                else:
                    target.unlink(missing_ok=True)
            try:
                (reload or reload_services)()
            except Exception:
                pass
            result = {'status': 'rolled_back', 'error_type': type(exc).__name__, 'files': applied}
        receipt_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        return result


if __name__ == '__main__':
    try:
        apply_release(sys.argv[1])
    except Exception as exc:
        Path(sys.argv[1]).with_name('release-receipt.json').write_text(json.dumps({
            'status': 'rejected', 'error_type': type(exc).__name__}))
        raise
