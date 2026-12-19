"""Daily independent dashboard judgments from the visible market session."""

import json
import logging
import math
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import ai_evidence, brk_ai_inputs, gold_ai_dollar
from . import ai_observation_store as store
from .ai_observation_model import NDX_VALUATIONS, DashboardAIObservation, build_snapshot
from .asset_catalog import ASSETS
from .gold_model import VERSION as GOLD_RISK_VERSION
from .market_clock import timing
from .notification_store import model_routes
from .product import read_blind_dashboard_asset
from .qqqm_models import active_activation
from .score_admission import score_eligible
from .storage import connection

log = logging.getLogger(__name__)
DATA_ERRORS = (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RuntimeError)


def _source_attempt_finished(run, key, target, now):
    if (not run or run.get('key') != key or run.get('target') != target
            or run.get('status') not in {'complete', 'failed'}):
        return False
    try:
        finished = datetime.fromisoformat(run['finished_at'])
        return finished.tzinfo is not None and finished <= now
    except (KeyError, TypeError, ValueError):
        return False


def _qqqm_valuation_ready(snapshot, panel, now):
    from .market_notifications import score_deadline
    target = snapshot['session']
    if now >= score_deadline('US', target):
        return True
    today = {m['key'] for m in snapshot['metrics']
             if m['status'] == 'current' and m['date'] == target and m['value'] is not None}
    runs = {m['key']: m.get('collection_status') for m in panel['dashboard']}
    return all(key in today or _source_attempt_finished(runs.get(key), key, target, now)
               for key in NDX_VALUATIONS)


def _macro_ready(snapshot, panel, now):
    from .market_notifications import score_deadline
    if now >= score_deadline(snapshot['market'], snapshot['session']):
        return True
    runs = {m['key']: m.get('collection_status') for m in panel['dashboard']}
    for metric in snapshot['metrics']:
        # Tiingo can revise the daily reference later. Freeze the visible version now.
        if metric['key'] == 'TIINGO_USDCNY_DAILY':
            continue
        target = metric.get('expected_quote_date')
        if not target or (metric['date'] == target and metric['value'] is not None):
            continue
        if not _source_attempt_finished(runs.get(metric['key']), metric['key'], target, now):
            return False
    return True


def capture_sessions(primary, now, *, reader=read_blind_dashboard_asset, model_factory=DashboardAIObservation,
                     only_symbol=None, close_gold_wait=False):
    """Freeze each new input while it is today's published dashboard in its local exchange."""
    clocks = {market: timing(now, market) for market in {a['market'] for a in ASSETS}}
    judge = None
    for asset in ASSETS:
        symbol = asset['symbol']
        if only_symbol and only_symbol != symbol:
            continue
        if close_gold_wait and symbol != '518850':
            continue
        clock = clocks[asset['market']]
        target = clock['expected_session']
        early = asset['market'] == 'US' and not clock['eligible']
        if early:
            from .us_core_schedule import core_target
            target = core_target(now)
        if (not clock['eligible'] and not early) or target != now.astimezone(ZoneInfo(clock['timezone'])).date().isoformat():
            continue
        try:
            if store.has_session(primary, symbol, target):
                continue
            from .market_notifications import score_deadline

            deadline = score_deadline(asset['market'], target)
            panel = reader(primary, min(now, deadline), symbol)
            if early and panel.get('market_timing', {}).get('expected_session') != target:
                continue
            if panel['data_status'] != 'current' or (panel.get('quote') or {}).get('date') != target:
                continue
            dollar = None
            if gold_ai_dollar.active(symbol, now):
                dollar = gold_ai_dollar.load_decision(primary, target, now)
            factor_inputs = {}
            blocked_reason = None
            if brk_ai_inputs.active(symbol, target):
                factor_inputs = brk_ai_inputs.resolve(primary, target, now)
                pb = factor_inputs[brk_ai_inputs.PB]
                if pb['outcome'] == 'blocked':
                    if now < datetime.fromisoformat(pb['cutoff']):
                        continue
                    blocked_reason = pb['reason']
            snapshot = build_snapshot(panel, target, now, dollar_decision=dollar, brk_decisions=factor_inputs)
            from .scoring_input_guard import active as input_guard_active
            if not input_guard_active(now) and symbol == 'QQQM' and not _qqqm_valuation_ready(snapshot, panel, now):
                continue
            if not input_guard_active(now) and not _macro_ready(snapshot, panel, now):
                continue
            if symbol == 'BRK-B' and not factor_inputs:
                from .brk_ai_ten_year import apply_decision, validate_snapshot_field
                ten_year = validate_snapshot_field(primary, snapshot, now)
                if ten_year is not None:
                    if ten_year.get('awaiting_observation') and now < datetime.fromisoformat(ten_year['cutoff']):
                        source: dict = next((m for m in panel['dashboard'] if m['key'] == 'brkb_pb'), {})
                        if not _source_attempt_finished(source.get('collection_status'), 'brkb_pb', target, now):
                            continue
                    apply_decision(snapshot, ten_year)
                    factor_inputs[ten_year['field']] = ten_year
            from . import scoring_input_guard
            input_qualification = None
            if scoring_input_guard.active(now):
                try:
                    snapshot, input_qualification = scoring_input_guard.qualify_ai(primary, snapshot)
                    if input_qualification['status'] != 'passed':
                        blocked_reason = '评分输入用途资格未通过：' + '、'.join(input_qualification['missing_required'])
                except DATA_ERRORS as exc:
                    blocked_reason = '评分输入资格证据不可读：' + type(exc).__name__
                    input_qualification = dict(version=scoring_input_guard.VERSION, status='blocked',
                                               unverified=[blocked_reason])
            from .gold_ai_treasury import is_rate_only_wait
            if close_gold_wait and (not blocked_reason or not input_qualification
                    or input_qualification.get('status') != 'blocked'
                    or not is_rate_only_wait(input_qualification)):
                continue
            if input_qualification is not None:
                if ai_evidence.wait_for_primary(input_qualification, asset['market'], target, now):
                    input_qualification['status'] = 'waiting'
                    input_qualification['wait_until'] = ai_evidence.preparation_time(asset['market'], target).isoformat()
                if blocked_reason and now < deadline:
                    if close_gold_wait:
                        continue
                    input_qualification['status'] = 'waiting'
                store.record_input_qualification(primary, symbol, target, input_qualification, now)
                if input_qualification['status'] == 'waiting':
                    continue
            if judge is None:
                judge = model_factory()
            metadata = {key: getattr(judge, key) for key in ('model', 'effort', 'skill_version', 'skill_text')}
            if input_qualification is not None:
                from .ai_model_packet import VERSION as packet_version
                metadata['input_qualification'] = input_qualification
                metadata['model_input_version'] = packet_version
            if factor_inputs:
                metadata['factor_inputs'] = factor_inputs
            if dollar is not None:
                from .gold_dollar_market import read_market
                metadata['factor_inputs'] = {gold_ai_dollar.FIELD: dollar}
                metadata['gold_dollar_market'] = read_market(primary, target, now)
            store.enqueue(primary, symbol, target, snapshot, metadata, now, blocked_reason=blocked_reason)
        except DATA_ERRORS as exc:
            log.warning('AI dashboard capture %s %s: %s', symbol, target, type(exc).__name__)


def run_next(primary, cancel, *, model_factory=DashboardAIObservation, clock=lambda: datetime.now(UTC)):
    """Model work has no online-score reader. Finish and commit before any comparison."""
    job = store.claim_next(primary, clock())
    if job is None:
        return False
    judge = None
    try:
        frozen = job['metadata']
        from . import scoring_input_guard
        packet = job['snapshot']
        guarded = scoring_input_guard.active(clock())
        if guarded:
            from .ai_model_packet import build
            proof = scoring_input_guard.require_ai(primary, job['snapshot'], frozen)
            packet = build(job['snapshot'], proof)
        if brk_ai_inputs.active(job['symbol'], job['session']):
            from .brk_pb_input_monitor import inspect_judgment

            checked = inspect_judgment(primary, job['symbol'], job['session'], job['snapshot'], frozen, job['enqueued_at'])
            if not checked or checked['status'] not in ('used', 'omitted'):
                reason = checked['reason'] if checked else '缺少当时的市净率输入核验记录'
                store.fail(primary, job, '调用模型前的市净率核验未通过，' + reason, clock())
                return True
        judge = model_factory(skill_text=frozen['skill_text'])
        if any(getattr(judge, key) != frozen[key] for key in ('model', 'effort', 'skill_version')):
            raise ValueError('Frozen AI judgment version unavailable')
        if guarded and not store.bind_model_input(primary, job, packet, clock()):
            return True
        judgment = judge(packet, cancel)
        store.finish(primary, job, judgment, clock())
    except Exception as exc:
        # Model diagnostics can contain provider text. Keep only a bounded local status.
        from .scoring_input_guard import InputQualificationError
        invalid_input = isinstance(exc, InputQualificationError)
        code = getattr(judge, 'last_status', {}).get('stage', '')
        reason = str(exc) if invalid_input else f'{type(exc).__name__} {code}'.strip()
        store.fail(primary, job, reason, clock(), terminal=invalid_input)
    return True


def online_route(primary, symbol, as_of):
    """Resolve the registered model at the judgment cutoff without opening any score records."""
    path = model_routes(primary).get(symbol)
    if path is None:
        return None
    if symbol != 'QQQM':
        # A companion release changes the registered file; recover the prior
        # registration if we first compare after a release. Never guess paths.
        with connection(primary, readonly=True) as registry:
            if registry.execute("SELECT 1 FROM sqlite_master WHERE name='observation_model_history'").fetchone():
                selected = registry.execute(
                    """SELECT path FROM observation_model_history WHERE symbol=? AND registered_at<=?
                       ORDER BY registered_at DESC,rowid DESC LIMIT 1""", (symbol, as_of.isoformat())).fetchone()
                if selected:
                    path = Path(selected['path'])
    if not path.is_file():
        return None
    with connection(path, readonly=True) as conn:
        if symbol == 'QQQM':
            active = active_activation(conn, as_of)
        else:
            row = conn.execute('SELECT payload FROM model_activation WHERE activated_at<=? ORDER BY rowid DESC LIMIT 1',
                               (as_of.isoformat(),)).fetchone()
            active = json.loads(row[0]) if row else None
        if not active or active.get('symbol', symbol) != symbol:
            return None
        return {'path': str(path.resolve()), 'model_version': active['model_version'],
                'model_definition_id': active.get('model_definition_id')}


def read_online_original(primary, symbol, session, now, *, route=None):
    """Read only the original on the archived route, including a late same-session admission."""
    route = route or online_route(primary, symbol, now)
    if not route:
        return None
    path = Path(route['path'])
    version = route['model_version']
    with connection(path, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_records'").fetchone():
            return None
        rows = conn.execute(
            """SELECT id,snapshot_id,observed_at,payload FROM score_records
               WHERE symbol=? AND date=? AND model_version=? AND record_kind='original'
               AND observed_at<=? ORDER BY rowid DESC""", (symbol, session, version, now.isoformat())).fetchall()
        if rows and symbol != 'QQQM':
            from .x0599_runtime import activation_valid
            active = activation_valid(conn)
            if (active['model_version'], active['model_definition_id']) != (version, route['model_definition_id']):
                return None
        for row in rows:
            record = json.loads(row['payload'])
            if (record.get('record_id') != row['id'] or record.get('input_snapshot_id') != row['snapshot_id']
                    or record.get('symbol') != symbol or record.get('date') != session
                    or record.get('model_version') != version or record.get('record_kind') != 'original'
                    or route.get('model_definition_id') and route['model_definition_id'] != record.get('model_definition_id')):
                continue
            if score_eligible(conn, record, now=now):
                return {**record, 'observed_at': row['observed_at']}
    return None


def _band(value):
    return '低' if value < 4 else '中' if value <= 6 else '高'


def comparison_for(judgment, online):
    ai = judgment['result']['score']
    score = online['score']
    if not isinstance(score, (float, int)) or isinstance(score, bool) or not math.isfinite(score) or not 0 <= score <= 10:
        raise ValueError('Unusable online score')
    band = _band(score)
    factors = [{'id': f.get('id'), 'label': f['label'], 'contribution': f['contribution']}
               for f in online.get('factors', []) if f.get('label')
               and f.get('id') not in {'initial_reference_difference', 'common_display_mapping'}
               and isinstance(f.get('contribution'), (int, float)) and math.isfinite(f['contribution'])]
    ranked = sorted((f for f in factors if f['contribution']), key=lambda f: -abs(f['contribution']))
    if online['model_version'] == GOLD_RISK_VERSION:
        status = 'different_purpose'
        summary = '量化评分衡量黄金近期下行风险，AI评分评估一年期买入吸引力，两者关注的期限和目标不同。'
    else:
        same = _band(ai) == band
        status = 'same_band' if same else 'different_band'
        if ranked:
            drivers = '、'.join(f["label"] + ('加分' if f['contribution'] > 0 else '扣分') for f in ranked[:2])
            summary = ('两者同档。' if same else 'AI评分更高。' if ai > score else 'AI评分更低。') + '量化模型中，' + drivers + '。'
        else:
            summary = ('两者同档。' if same else '两者分档不同。') + '这条量化评分记录缺少可核对的因子贡献。'
    return {'symbol': judgment['symbol'], 'session': judgment['session'], 'status': status,
            'online_band': band, 'online_score': score, 'online_model': online['model_version'],
            'record_id': online['record_id'], 'input_snapshot_id': online['input_snapshot_id'],
            'observed_at': online['observed_at'], 'factors': factors, 'summary': summary}


def _past_refusal(route, symbol, session, now):
    from .score_admission import read_admission

    market = 'US' if symbol in ('QQQM', 'BRK-B') else 'CN'
    # The last expected trading session can stay unchanged all weekend.
    # Keep today's work live and park older refusals until new evidence arrives.
    zone = ZoneInfo('America/New_York' if market == 'US' else 'Asia/Shanghai')
    if session >= now.astimezone(zone).date().isoformat():
        return False
    with connection(Path(route['path']), readonly=True) as conn:
        admission = read_admission(conn, session, route['model_version'], now=now)
        return bool(admission and admission['model_version'] == route['model_version']
                    and admission['status'] == 'blocked')


def _resume_comparisons(primary, now, online_reader):
    for symbol, session, route in store.paused_routes(primary):
        try:
            with connection(Path(route['path']), readonly=True) as conn:
                changed = conn.execute('''SELECT 1 FROM score_records r JOIN score_admissions a
                    ON a.record_id=r.id AND a.snapshot_id=r.snapshot_id AND a.target=r.date
                    AND a.model_version=r.model_version WHERE r.symbol=? AND r.date=? AND r.model_version=?
                    AND r.record_kind='original' AND json_extract(a.payload,'$.status')='passed' LIMIT 1''',
                    (symbol, session, route['model_version'])).fetchone()
            if not changed:
                continue
            online = online_reader(primary, symbol, session, now, route=route)
            if online is not None:
                judgment = store.read_observation(primary, symbol, selected_date=session, as_of=now)['record']
                if judgment:
                    store.attach_comparison(primary, symbol, session, comparison_for(judgment, online), now)
        except DATA_ERRORS as exc:
            log.warning('AI archived comparison %s %s: %s', symbol, session, type(exc).__name__)


def reconcile(primary, now, *, online_reader=read_online_original, route_reader=online_route, refreshed=True):
    if refreshed:
        _resume_comparisons(primary, now, online_reader)
    for judgment in store.pending_comparisons(primary, now=now):
        symbol, session = judgment['symbol'], judgment['session']
        try:
            route = judgment.get('comparison_route')
            if not route:
                candidate = route_reader(primary, symbol, datetime.fromisoformat(judgment['snapshot']['as_of']))
                if not candidate:
                    continue
                route = store.bind_comparison_route(primary, symbol, session, candidate)
                if not route:
                    continue
            online = online_reader(primary, symbol, session, now, route=route)
            if online is not None:
                store.attach_comparison(primary, symbol, session, comparison_for(judgment, online), now)
            elif _past_refusal(route, symbol, session, now):
                store.pause_comparison(primary, symbol, session, now)
        except DATA_ERRORS as exc:
            log.warning('AI dashboard comparison %s %s: %s', symbol, session, type(exc).__name__)


class AIObservationService:
    """One coalescing background queue; the market worker never waits for inference."""

    def __init__(self, primary, *, clock=lambda: datetime.now(UTC)):
        self.primary = Path(primary)
        self.clock = clock
        self.cancel = threading.Event()
        self.wake = threading.Event()
        self.work = threading.Event()
        self.capture_thread = threading.Thread(target=self._capture_loop, name='dashboard-ai-capture', daemon=True)
        self.thread = threading.Thread(target=self._loop, name='dashboard-ai-observation', daemon=True)
        self.capture_thread.start()
        self.thread.start()

    def dashboard_refreshed(self):
        self.wake.set()

    def close(self):
        self.cancel.set()
        self.wake.set()
        self.work.set()
        self.capture_thread.join(timeout=5)
        self.thread.join(timeout=5)

    def _capture_loop(self):
        # A long model invocation must not consume the short morning capture window.
        from .factor_ai_shadow import _policy_at
        from .market_notifications import score_deadline
        from .notification_evidence import ATTEMPT_GRACE

        last_check = {}
        last_deadline = None
        last_gold_deadline = None
        while not self.cancel.is_set():
            now = self.clock()
            session = now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
            deadline = score_deadline('US', session)
            gold_session = now.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
            gold_deadline = score_deadline('CN', gold_session)
            checkpoints = []
            fallback = now >= deadline and session != last_deadline
            try:
                policy = _policy_at(now)
                if policy and policy.get('minimum_evidence'):
                    # A restart or a delayed dashboard refresh must not miss either decision point.
                    due = {}
                    for market, day, limit in [('US', session, deadline), ('CN', gold_session, gold_deadline)]:
                        prep = ai_evidence.preparation_time(market, day)
                        checkpoints.extend([prep, limit])
                        if now >= prep:
                            point = limit if now >= limit else prep
                            if point != last_check.get(market):
                                due[market] = point
                    if self.wake.is_set() or due:
                        self.wake.clear()
                        capture_sessions(self.primary, now)
                        self.work.set()
                        last_check.update(due)
                elif self.wake.is_set():
                    self.wake.clear()
                    capture_sessions(self.primary, now)
                    self.work.set()
                else:
                    if fallback:
                        for symbol in ('QQQM', 'BRK-B'):
                            capture_sessions(self.primary, now, only_symbol=symbol)
                        self.work.set()
                    if now >= gold_deadline and gold_session != last_gold_deadline:
                        if store.pending_gold_rate_check(self.primary, gold_session, gold_deadline, now):
                            capture_sessions(self.primary, now, only_symbol='518850', close_gold_wait=True)
                        if now >= gold_deadline + ATTEMPT_GRACE or store.has_session(self.primary, '518850', gold_session):
                            last_gold_deadline = gold_session
                if fallback:
                    last_deadline = session
            except Exception as exc:
                log.warning('AI dashboard capture: %s', type(exc).__name__)
            delay = min([60, *((d - self.clock()).total_seconds() for d in (deadline, gold_deadline, *checkpoints) if now < d)])
            self.wake.wait(timeout=max(0, min(60, delay)))

    def _loop(self):
        startup = True
        while not self.cancel.is_set():
            try:
                refreshed = startup or self.work.is_set()
                self.work.clear()
                reconcile(self.primary, self.clock(), refreshed=refreshed)
                startup = False
                if not self.cancel.is_set() and run_next(self.primary, self.cancel):
                    continue
            except Exception as exc:
                log.warning('AI dashboard worker: %s', type(exc).__name__)
            self.work.wait(timeout=60)
