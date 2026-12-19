"""Capability broker: the model requests tools; only this host executes them."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .notification_evidence import clean
from .pipeline import digest

READ_ROOTS = {'src', 'tests', 'docs', 'config'}
WRITABLE = {'src', 'tests'}
DOC_HOSTS = {'fred.stlouisfed.org', 'api.stlouisfed.org', 'www.stlouisfed.org',
             'www.federalreserve.gov', 'www.bls.gov', 'www.bea.gov', 'finance.yahoo.com',
             'www.lixinger.com', 'www.sse.com.cn', 'www.szse.cn'}
MAX_TEXT = 12000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('redirect requires a separately validated request')


class AgentTools:
    def __init__(self, root, primary, evidence, run_dir, *, cancel=None, remaining=lambda: 60):
        self.root, self.primary = Path(root).resolve(), Path(primary).resolve()
        self.evidence, self.run_dir, self.cancel, self.remaining = evidence, Path(run_dir).resolve(), cancel, remaining
        self.work = self.run_dir / 'workspace'
        from .quality_agent_release import sha
        self.baseline = {str(p.relative_to(self.root)): sha(p) for folder in ('src', 'tests')
                         for p in (self.root/folder).rglob('*') if p.is_file() and '__pycache__' not in p.parts}
        self.history = []
        self.test_receipts = []
        self.repair_callback = None
        self.refresh = None
        self.recovery_ids = set()
        self.run_dir.mkdir(parents=True, exist_ok=True)

    def path(self, name, *, workspace=False):
        name = str(name)
        rel = Path(name)
        allowed = WRITABLE if workspace else READ_ROOTS
        if rel.is_absolute() or '..' in rel.parts or not rel.parts or rel.parts[0] not in allowed:
            raise ValueError('path outside permitted project roots')
        if any(p.startswith('.') or any(k in p.lower() for k in ('secret', 'credential', 'token', '.env')) for p in rel.parts):
            raise ValueError('sensitive path refused')
        base = self.work if workspace else self.root
        path = (base / rel).resolve()
        if (not path.is_relative_to(base) or (base/rel).is_symlink()
                or any(p.is_symlink() for p in (base/rel).parents if p != base.parent)):
            raise ValueError('symlink escape refused')
        return path

    def workspace(self):
        if self.work.exists():
            return self.work
        self.work.mkdir()
        for folder in ('src', 'tests'):
            shutil.copytree(self.root/folder, self.work/folder,
                ignore=shutil.ignore_patterns('__pycache__', '*.pyc'), symlinks=True)
        for name in ('pyproject.toml',):
            shutil.copy2(self.root/name, self.work/name)
        for folder in ('config', 'docs'):
            shutil.copytree(self.root/folder, self.work/folder, symlinks=True,
                            ignore=shutil.ignore_patterns('*.env*', '*secret*', '*credential*', '*token*', '__pycache__'))
        contracts = self.root/'research/contracts'
        if contracts.exists():
            shutil.copytree(contracts, self.work/'research/contracts')
        common = self.root/'research/score-framework/common'
        if common.exists():
            shutil.copytree(common, self.work/'research/score-framework/common', ignore=shutil.ignore_patterns('__pycache__'))
        # No runtime databases, credentials, service scripts or notification state.
        return self.work

    def invoke(self, request):
        if self.remaining() <= 0 or self.cancel and self.cancel.is_set():
            raise TimeoutError('investigation budget ended')
        name, args = request.get('tool'), request.get('args', {})
        if not isinstance(args, dict):
            raise ValueError('tool arguments must be an object')
        if name == 'read_file':
            if type(args.get('workspace', False)) is not bool:
                raise ValueError('workspace must be true or false')
            path = self.path(args['path'], workspace=args.get('workspace', False))
            if path.stat().st_size > 1024*1024:
                raise ValueError('file exceeds inspection limit')
            lines = path.read_text().splitlines()
            start = max(1, int(args.get('start', 1)))
            result: str | dict | list = '\n'.join(f'{i+1}: {v}' for i, v in enumerate(lines) if start-1 <= i < start+149)
        elif name == 'search':
            pattern = str(args['text'])[:200]
            result = []
            for folder in sorted(READ_ROOTS):
                for path in sorted((self.root/folder).rglob('*')):
                    if len(result) >= 40:
                        break
                    if not path.is_file() or path.is_symlink() or path.stat().st_size > 262144:
                        continue
                    try:
                        allowed = self.path(str(path.relative_to(self.root)))
                        for i, line in enumerate(allowed.read_text().splitlines()):
                            if pattern in line:
                                result.append(f'{path.relative_to(self.root)}:{i+1}: {line[:300]}')
                                if len(result) >= 40:
                                    break
                    except (ValueError, UnicodeError, OSError):
                        continue
        elif name == 'evidence':
            if self.refresh:
                self.evidence = self.refresh()
            # The exact report/score/feature packet is queryable without exposing arbitrary SQL.
            field = args.get('field', 'incidents')
            if field not in {'incidents', 'scores', 'details', 'issue_groups', 'attempts', 'models', 'episode_history'}:
                raise ValueError('unknown evidence projection')
            result = self.evidence.get(field, [])
            if args.get('dataset') and isinstance(result, list):
                keys = {c.get('key') for i in self.evidence.get('incidents', []) for c in i.get('checks', []) if c.get('dataset') == args['dataset']}
                result = [v for v in result if v.get('dataset') == args['dataset'] or args['dataset'] in v.get('datasets', []) or v.get('key') in keys]
        elif name == 'source_capture':
            from .quality_source_evidence import source_capture
            result = source_capture(self.primary, self.evidence, args)
        elif name == 'source_document':
            url = str(args['url'])
            parsed = urlparse(url)
            if (parsed.scheme != 'https' or parsed.hostname not in DOC_HOSTS or parsed.username or
                    parsed.password or parsed.query or parsed.port not in (None, 443)):
                raise ValueError('only credential-free official document URLs are permitted')
            opener = build_opener(ProxyHandler({}), NoRedirect())
            with opener.open(Request(url, headers={'User-Agent': 'AlphaNexus-quality-review'}), timeout=min(15, self.remaining())) as response:
                raw = response.read(65537)
                if len(raw) > 65536:
                    raise ValueError('document exceeds byte budget')
                result = re.sub('<[^>]+>', ' ', raw.decode('utf-8', errors='replace'))
        elif name == 'write_file':
            self.workspace()
            path = self.path(args['path'], workspace=True)
            content = str(args['content'])
            if len(content.encode()) > 262144:
                raise ValueError('patch exceeds limit')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            result = {'written': args['path'], 'sha256': digest(content)}
        elif name == 'test':
            paths = args.get('paths', [])
            if not isinstance(paths, list) or not paths or len(paths) > 12:
                raise ValueError('explicit test paths required')
            self.workspace()
            for item in paths:
                path = self.path(item.split('::')[0], workspace=True)
                if not str(item).startswith('tests/') or not path.is_file():
                    raise ValueError('only workspace pytest files are executable')
            result = self.run_tests(paths)
            from .quality_agent_release import sha
            if not isinstance(result, dict):
                raise ValueError('测试回执缺失')
            result['tests_hash'] = {p: sha(self.work/p.split('::')[0]) for p in paths}
            result['original_code'] = all(sha(self.work/p) == h for p, h in self.baseline.items() if p.startswith('src/'))
            self.test_receipts.append(result)
        elif name == 'recovery_status':
            identity = args['id']
            if identity not in self.recovery_ids:
                raise ValueError('recovery receipt is outside this investigation')
            from .notification_repair import repair_receipt
            result = repair_receipt(self.primary, identity)
        elif name == 'recover':
            if self.repair_callback is None:
                raise ValueError('recovery is unavailable in this context')
            result = self.repair_callback({**args, 'fingerprint': self.evidence['fingerprint']})
            if not isinstance(result, dict):
                raise ValueError('恢复回执缺失')
            if result.get('id'):
                self.recovery_ids.add(result['id'])
        else:
            raise ValueError('unknown capability')
        def redact(value):
            if isinstance(value, dict):
                return {k: '[已隐藏凭据]' if re.search(r'(?i)token|api[_-]?key|authorization|password|secret|cookie', str(k))
                        else redact(v) for k, v in value.items()}
            if isinstance(value, list):
                return [redact(v) for v in value]
            return clean(value, limit=MAX_TEXT) if isinstance(value, str) else value
        # Redact values before serialization; regex over JSON can eat quotes
        # and silently destroy evidence after a URL or a credential field.
        result = redact(result)
        raw = json.dumps(result, ensure_ascii=False) if not isinstance(result, str) else result
        result = raw[:MAX_TEXT]
        # clean() has a deliberately small notification bound; tools need useful, still redacted code excerpts.
        self.history.append({'tool': name, 'arguments': redact({k: v for k, v in args.items() if k != 'content'}),
                             'request_id': request.get('id'), 'result': result, 'truncated': len(raw) > MAX_TEXT})
        return self.history[-1]

    def run_tests(self, paths, *, trusted=False):
        self.workspace()
        if sys.platform != 'darwin' or not Path('/usr/bin/sandbox-exec').exists():
            raise RuntimeError('process isolation unavailable; execution refused')
        # Candidate code can read only its workspace, Python runtime and system libraries.
        python = Path(sys.executable).resolve()
        runtime = python.parents[1]
        env_root = Path(sys.prefix).resolve()
        paths_read = {str(self.work), str(runtime), str(env_root), '/System', '/usr/lib', '/usr/share', '/dev', '/private/var/db', '/Library/Apple'}
        if trusted:
            paths_read.add(str(self.run_dir/'verification'))
        allow_read = ' '.join('(subpath '+json.dumps(p)+')' for p in paths_read)
        profile = '(version 1)(deny default)(allow process*)(allow sysctl-read)(allow file-read-metadata)(allow file-read* (literal "/") '+allow_read+')' + \
                  '(allow file-write* (subpath '+json.dumps(str(self.work))+'))(allow file-write* (literal "/dev/null"))'
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(self.work), 'TMPDIR': str(self.work),
               'PYTHONPATH': str(self.work/'src')+':'+str(self.run_dir/'verification/tests' if trusted else self.work/'tests'), 'PYTHONDONTWRITEBYTECODE': '1'}
        timeout = min(120, max(1, int(self.remaining())))
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(['/usr/bin/sandbox-exec', '-p', profile, str(env_root/'bin/python'), '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *paths],
                cwd=self.work, env=env, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            import signal
            import time
            end = time.monotonic() + timeout
            while process.poll() is None:
                if time.monotonic() >= end or self.cancel and self.cancel.is_set() or output.tell() > 262144:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    raise TimeoutError('isolated test time/output budget exceeded')
                time.sleep(.1)
            output.seek(0)
            log = output.read(12000).decode(errors='replace')
        return {'exit_code': process.returncode, 'paths': paths, 'output': clean(log), 'trusted': trusted,
                'assertion_failure': 'FAILED ' in log and 'ERROR collecting' not in log and 'AssertionError' in log}
