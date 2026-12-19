"""Read-only evidence monitoring; return performance never automatically changes a model."""
from datetime import datetime

from .market_clock import calendar, sessions, timing
from .score_effects import read_effects

VERSION = 'score-effect-monitor-v3'


def inspect(conn, tracking, records, now, *, projection=None):
    value = read_effects(conn, tracking, records, now) if projection is None else projection
    if value['status'] == 'not_available':
        return dict(version=VERSION, status='not_configured', checks=[],
                    reason='旧版未安装效果档案；新发布必须显式配置，不自动重评旧版')
    identity = {k: tracking.get(k) for k in ('symbol', 'model_version', 'model_definition_id', 'tracking_id')}
    checks = []

    def add(field, status, actual, expected):
        checks.append(dict(field=field, status=status, actual=dict(**identity, **actual), expected=expected))

    add('archive', 'pass' if value['status'] == 'available' else 'action',
        dict(archive_id=value.get('archive_id'), reason=value.get('reason')), '同版本、定义和跟踪边界的冻结档案')
    if value['status'] != 'available':
        return dict(version=VERSION, status='action', checks=checks)
    cal = calendar(tracking.get('market', 'US'))
    closed = timing(now, tracking.get('market', 'US'))['closed_session']
    forward = value['forward']
    initialized = datetime.fromisoformat(forward['observation_start'])
    days = sessions(tracking['boundary'], closed, tracking.get('market', 'US')) if closed >= tracking['boundary'] else []
    last_session = cal.last_session.date().isoformat()
    expected = [d for d in days if d != last_session and cal.session_close(d).to_pydatetime() >= initialized
                and cal.session_open(cal.next_session(d)).to_pydatetime() <= now]
    valid_days = set(forward['daily_dates']) - set(forward['invalid_daily_dates'])
    missing = sorted(set(expected)-valid_days)
    add('daily_originals', 'action' if missing else 'pass', dict(missing_dates=missing, expected_n=len(expected)),
        '启用后到下一开盘已到期的交易日留有本版本有效原始评分；不补造旧分数')
    expected_months = [d for d in expected if cal.next_session(d).month != cal.date_to_session(d).month]
    excluded = forward['excluded']
    selected = set(forward.get('signal_dates', []))
    missing_months = set(expected_months)-selected
    if tracking.get('history_source') != 'tiingo':
        missing_months.update(set(expected_months) & {item['signal_date'] for item in excluded})
    monthly = dict(missing_dates=sorted(missing_months), excluded=excluded, monthly_cases=forward['monthly_cases'])
    month_status = 'pass'
    if days and days[-1] == last_session:
        monthly['awaiting_next_session_after'] = last_session
        month_status = 'limit'
    add('month_end_signals', 'action' if missing_months else month_status, monthly,
        '月末原始评分准时且准入合格；迟到跳过，缺口保留')
    add('mature_outcomes', 'action' if forward['missing_n'] else 'pass',
        dict(missing_dates=forward['missing_dates'], pending_n=forward['pending_n'], mature_n=forward['n']),
        '到期持有结果完整，未到期不混入正式结果')
    sufficient = forward.get('sufficient', False)
    review = sufficient and (forward['status'] != 'passed' or forward['robustness_status'] != 'stable')
    add('forward_performance', 'limit' if not sufficient or review else 'pass',
        dict(G=forward.get('G'), n=forward['n'], sufficient=sufficient, review_required=bool(review),
             order=forward.get('order_status'), risk=forward.get('risk_status'), robustness=forward.get('robustness_status')),
        '成熟支持充分才复核效果；不足继续积累，效果变差另议，不自动重训／晋升')
    return dict(version=VERSION, status='action' if any(c['status']=='action' for c in checks) else 'complete',
                checks=checks, review_required=bool(review), archive_id=value['archive_id'])


def add_to_audit(audit, asset, records, now, conn):
    """Shared quality report integration, with effect issues scoped to evidence tracking."""
    tracking = asset.get('tracking', {})
    if tracking.get('status') != 'active':
        return
    try:
        result = inspect(conn, tracking, records, now, projection=asset.get('score_effects'))
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        result = dict(checks=[dict(field='projection', status='unknown', actual=dict(reason=str(exc)),
                                  expected='效果证据可完整读取')])
    for check in result['checks']:
        audit.add('score-effect:' + asset['symbol'], check['field'], 'effect_evidence', check['status'],
                  check['actual'], check['expected'], assets=[asset['symbol']],
                  impact='评分效果跟踪；不自动改变模型或账户', period=tracking.get('tracking_id'))
