"""Install a source/config manifest after verifying the reusable database checkpoint."""
import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from release_backup import ROOT, release
from investment_assistant.artifact_store import sha, write_json


def fingerprint(path):
    return sha(path) if path.is_file() else None


def replace(source, target):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        shutil.copy2(source, temp)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def install(manifest, destination, db, archive):
    data = json.loads(manifest.read_text())
    if Path(data['root']).resolve() != ROOT:
        raise ValueError('manifest is for another project')
    candidate = Path(data['candidate']).resolve(strict=True)
    paths = {}
    for entry in data['files']:
        if not entry['install']:
            continue
        p = Path(entry['path'])
        if (not p.parts or p.parts[0] not in ('src','config') or '..' in p.parts or p in paths
                or (ROOT/p).resolve() != ROOT/p or (candidate/p).resolve() != candidate/p
                or fingerprint(ROOT/p) != entry['before_sha256'] or not entry['after_sha256']
                or fingerprint(candidate/p) != entry['after_sha256']):
            raise ValueError(f'changed or unsupported release path: {p}')
        paths[p] = entry
    if not paths:
        raise ValueError('empty manifest')
    with Path(str(db.resolve(strict=True))+'.worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        destination.mkdir(parents=True, exist_ok=False)
        release(db, 'code', destination/'database-recovery.json', archive)
        for p, entry in paths.items():
            if entry['before_sha256'] is not None:
                (destination/p).parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(ROOT/p, destination/p)
                if fingerprint(destination/p) != entry['before_sha256']:
                    raise ValueError(f'source backup changed: {p}')
        write_json(destination/'manifest.json',data)
        installed = []
        try:
            for p, entry in paths.items():
                if fingerprint(ROOT/p) != entry['before_sha256'] or fingerprint(candidate/p) != entry['after_sha256']:
                    raise ValueError(f'file changed since preflight: {p}')
                replace(candidate/p, ROOT/p)
                installed.append(p)
                if fingerprint(ROOT/p) != entry['after_sha256']:
                    raise ValueError(f'install failed: {p}')
            # Import the installed implementation in a fresh interpreter before committing the receipt.
            bindings = subprocess.run([sys.executable, str(ROOT/'scripts/check_runtime_bindings.py'),
                                       '--db', str(db), '--path', *map(str, installed)],
                                      check=True, stdout=subprocess.PIPE, text=True)
            verified = subprocess.run([sys.executable, str(ROOT/'scripts/check_tracking_metrics.py'),
                                       '--db', str(db)], check=True, stdout=subprocess.PIPE, text=True)
            catalog = subprocess.run([sys.executable, str(ROOT/'scripts/check_factor_release.py'),
                                      '--db',str(db)],check=True,stdout=subprocess.PIPE,text=True)
            write_json(destination/'installed.json', {'files':[str(p) for p in installed],
                                                       'factor_catalog':json.loads(catalog.stdout), 'scoring_bindings':json.loads(bindings.stdout),
                                                       'tracking_metrics':json.loads(verified.stdout)})
        except BaseException:
            for p in reversed(installed):
                if paths[p]['before_sha256'] is None:
                    (ROOT/p).unlink()
                else:
                    replace(destination/p,ROOT/p)
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--backup-dir', type=Path, required=True)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--archive', type=Path)
    opt = parser.parse_args()
    install(opt.manifest,opt.backup_dir,opt.db,opt.archive)
