"""Version-bound acceptance plus current daily quality, shared across models."""

import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from . import score_distribution, score_meaning_v4, score_meaning_v5, score_meaning_v6, score_meaning_v7
from .fixed_score_meaning import audit as legacy_audit
from .runtime_evidence import in_project


@lru_cache(maxsize=8)
def _verified(path, asset, definition, fingerprint, runtime, standard="score-meaning-v4"):
    if runtime is None:
        module = {m.STANDARD: m for m in (score_meaning_v4, score_meaning_v5, score_meaning_v6, score_meaning_v7)}[standard]
        return module.verify_artifact(path, asset, definition)
    # Existing live evidence keeps its original acceptance revision. New-release
    # preflight still calls the active verifier and cannot use this recovery path.
    script = """import json,sys
sys.path.insert(0,sys.argv[1])
from importlib import import_module
verify_artifact=import_module("investment_assistant."+sys.argv[5].replace("-","_")).verify_artifact
print(json.dumps(verify_artifact(sys.argv[2],sys.argv[3],sys.argv[4]),allow_nan=False))
"""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    call = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(Path(runtime)/"src"), path, asset, definition, standard],
                          capture_output=True, text=True, check=True, timeout=60, env=env)
    return json.loads(call.stdout)


def verified_review(reference, asset, definition):
    path = Path(reference['path']).resolve(strict=True)
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != reference['sha256']:
        raise ValueError('unified meaning review fingerprint changed')
    plan_path = path.parent/'plan.json'
    plan_bytes = plan_path.read_bytes()
    plan = json.loads(plan_bytes)
    inputs = {}
    for key, item in plan['inputs'].items():
        actual = hashlib.sha256((plan_path.parent/item['path']).read_bytes()).hexdigest()
        if actual != item['sha256']:
            raise ValueError('unified meaning input fingerprint changed')
        inputs[key] = actual
    saved = json.loads(content)
    module = {m.STANDARD: m for m in (score_meaning_v4, score_meaning_v5, score_meaning_v6, score_meaning_v7)}[saved["standard_id"]]
    current = module.implementation_bindings()
    runtime = None
    if saved['implementation'] != current:
        manifest = json.loads((path.parent/'runtime.json').read_text())
        runtime = Path(manifest['path']).resolve(strict=True)
        root = Path(__file__).resolve().parents[2]
        if not in_project(runtime, root) or manifest['implementation'] != saved['implementation']:
            raise ValueError('historical acceptance runtime identity differs')
        for name, expected in saved['implementation'].items():
            item = (runtime/name).resolve(strict=True)
            if not item.is_relative_to(runtime) or hashlib.sha256(item.read_bytes()).hexdigest() != expected:
                raise ValueError('historical acceptance runtime fingerprint changed')
    fingerprint = json.dumps(dict(report=reference['sha256'], plan=hashlib.sha256(plan_bytes).hexdigest(),
        inputs=inputs, implementation=current, verified_runtime=str(runtime) if runtime else None), sort_keys=True)
    from . import artifact_read_cache as cache
    identity = cache.key('verified-historical-review', (str(path), asset, definition, fingerprint),
                         ('unified_score_quality.py',))
    cached = cache.read(identity)
    # The original report, plan, every input and verifier implementation have
    # just been hashed above. The persisted receipt can only reuse that exact
    # already-recomputed artifact; formal preflight remains uncached.
    if cached is not None and cached == saved:
        return cached
    result = deepcopy(_verified(str(path), asset, definition, fingerprint, str(runtime) if runtime else None, saved["standard_id"]))
    cache.record(identity, result)
    return result


def audit(daily, market, continuous, meaning, checked):
    import pandas as pd
    daily = daily.copy()
    daily.index = pd.DatetimeIndex(daily.index).strftime("%Y-%m-%d")
    old = legacy_audit(daily, market, continuous, meaning)
    frame = daily.rename('score').rename_axis('date').reset_index()
    frame['date'] = pd.to_datetime(frame.date).dt.strftime('%Y-%m-%d')
    modern = checked["standard_id"] in {score_meaning_v5.STANDARD, score_meaning_v6.STANDARD, score_meaning_v7.STANDARD}
    from .market_clock import sessions
    grid = daily.reindex(sessions(frame.date.min(), frame.date.max(), market))
    missing = grid[grid.isna()].index.tolist()
    if missing:
        # A missing live observation is not a failed frozen acceptance artifact.
        # Do not compress the history or invent observations to calculate shape.
        distribution = dict(status='unverified', full_period=None, missing_dates=missing,
            reason='缺少 ' + '、'.join(missing[:3]) + (' 等' if len(missing) > 3 else '') +
                   ' 的原始评分，无法检查包含这些日期的完整评分分布。')
    else:
        distribution = score_distribution.review(frame, market=market, start=frame.date.min(), end=frame.date.max(),
            rules=score_distribution.active_policy() if modern else None)
    checks = dict(old['checks'], frozen_unified_acceptance=checked['objective_status'] == 'passed',
        primary_evidence=checked['definition']['sampling_role'] == 'primary',
        current_distribution=distribution['status'] == 'passed')
    return dict(standard_id=checked["quality_standard"], status=('unverified' if missing and all(v for k, v in checks.items()
            if k not in {'complete_native_sessions', 'current_distribution'}) else 'passed' if all(checks.values()) else 'failed'),
        original_acceptance_status=checked['objective_status'],
        checks=checks, meaning=meaning, shape_diagnostics=old['shape_diagnostics'],
        current_distribution=distribution, acceptance_revision=checked['acceptance_revision'],
        historical_G=checked['order_review']['G'], year_sensitivity=checked['diagnostics']['neutral_year_sensitivity'],
        **({'usage_scope': checked['usage_scope']} if modern else {}),
        **({'four_checks': checked['four_checks']} if 'four_checks' in checked else {}),
        **({'quality_checks': checked['quality_checks']} if 'quality_checks' in checked else {}),
        interpretation='Fixed causal mapping and historical primary acceptance; year sensitivity disclosed; no independent forward certification')
