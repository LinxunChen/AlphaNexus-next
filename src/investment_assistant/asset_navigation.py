"""Read-only score summaries for navigation; full details stay on their own route."""

import sqlite3
from pathlib import Path

from .ai_observation_store import read_navigation_observations
from .asset_catalog import ASSETS
from .scoring import public_score, read_scores
from .score_usage import check_previous
from .storage import connection


def _qqqm_score(path, now, clock):
    from .qqqm_models import active_activation
    from .score_admission import score_eligible

    with connection(path, readonly=True) as conn:
        saved = read_scores(conn, include_snapshots=False)
        activation = active_activation(conn, now)
        version = activation['model_version'] if activation else None
        if version:
            saved = {
                **saved,
                'records': [r for r in saved['records'] if r['model_version'] == version],
                'attempts': [r for r in saved['attempts']
                             if r['payload'].get('model_version') == version
                             or (r['payload'].get('model_version') is None
                                 and r['attempted_at'] >= activation['activated_at'])],
            }
        score = public_score(saved, 'QQQM', clock.get('expected_session', now.date().isoformat()), now)
        if score.get('explanation') and not score_eligible(conn, score['explanation'], now=now):
            score.update(status='stale', reason=score.get('reason') or '当期暂停出分：相关输入质量尚未核验恢复；原始评分保留。')
    return score


def read_navigation_assets(path, now, selected, clocks):
    from .research_observation import enrich_asset
    from .research_score_view import apply_reference
    from .x0599_runtime import model_path, read_observation

    path = Path(path)
    from .us_dashboard import navigation_clocks
    early = navigation_clocks(path, now, clocks['US'])
    targets = {a['symbol']: early.get(a['symbol'], clocks[a['market']]).get('expected_session') for a in ASSETS}
    selected_target = (selected.get('market_timing') or {}).get('expected_session')
    if selected_target:
        targets[selected['symbol']] = selected_target
    ai_observations = read_navigation_observations(path, targets, now)
    rows = []
    for identity in ASSETS:
        clock = early.get(identity['symbol'], clocks[identity['market']])
        if identity['symbol'] == selected['symbol']:
            score = selected['score']
        else:
            try:
                if identity['symbol'] == 'QQQM':
                    score = _qqqm_score(path, now, clock)
                elif identity['symbol'] in {'563020', '518850', 'BRK-B', '159361', '159209'}:
                    kwargs = {'expected_session': targets[identity['symbol']]} if identity['symbol'] in early else {}
                    score = read_observation(path, now, include_tracking=False, symbol=identity['symbol'], **kwargs)['score']
                else:
                    score = public_score({'records': [], 'attempts': []}, identity['symbol'],
                                         clock.get('expected_session', now.date().isoformat()), now)
                asset = {**identity, 'score': score, 'tracking': {}, 'market_timing': clock}
                enrich_asset(asset)
                apply_reference(asset, path.parent / 'score-reference-views', now)
                score = asset['score']
                if (score.get("change") or {}).get("status") == "available":
                    db = path if identity["symbol"] == "QQQM" else model_path(path, identity["symbol"])
                    with connection(db, readonly=True) as conn:
                        check_previous(conn, score, now)
                if score.get('status') == 'stale' and score.get('explanation'):
                    from .score_admission import score_eligible
                    from .score_gap_evidence import pending_score_update
                    db = path if identity['symbol'] == 'QQQM' else model_path(path, identity['symbol'])
                    with connection(db, readonly=True) as conn:
                        eligible = score_eligible(conn, score['explanation'], now=now)
                        if gap := pending_score_update(path, conn, asset, now, original_eligible=eligible):
                            score = {**score, 'reviewed_gap': gap}
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                score = {'value': None, 'status': 'unavailable', 'reason': '评分摘要暂不可用'}
        if score.get('reviewed_gap'):
            score = {**score, 'reason': score['reviewed_gap']['summary']}
        rows.append({**identity, 'ai_observation': ai_observations[identity['symbol']],
                     'score': {key: score[key] for key in
                     ('value', 'date', 'status', 'model_version', 'qualification', 'change', 'reason', 'display_interpretation')
                     if key in score}})
    return rows
