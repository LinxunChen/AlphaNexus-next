"""Narrow Treasury admission for a newly published, ordinary US observation before the gold cutoff."""
from datetime import date, timedelta

from .market_clock import sessions
from .treasury_real_yield import VERSION, real_yield_target

SPECIAL_SESSION = '中美休市或特殊交易日尚缺黄金 AI 用途核验'
OLD_OBSERVATION = '截止前尚未收到上一普通交易日的财政部利率'


def is_rate_only_wait(proof):
    field = 'DFII10.value'
    return (proof.get('missing_required') == [field]
            and (str(proof.get('omitted', {}).get(field,'')).startswith('截止前应收到美国财政部 ')
                 or proof.get('omitted', {}).get(field) in {
                '该用途与来源版本尚无 L2 资格', SPECIAL_SESSION, OLD_OBSERVATION}))


def verify_regular_receipt(reading, session, cutoff, calendar):
    from .factor_catalog_values import WitnessError

    # The shared publication reader has verified the bound Treasury manifest,
    # current.json, annual files, observation values, revision and receipt time.
    day = date.fromisoformat(session)
    prior = day - timedelta(days=3 if day.weekday() == 0 else 1)
    previous = prior.isoformat()
    if not (calendar['first'] <= previous < session <= calendar['last']
            and sessions(previous, session, 'CN') == [previous, session]
            and all(d not in calendar['closed'] and d not in calendar['early'] for d in (previous, session))
            and real_yield_target(cutoff) == previous):
        raise WitnessError('insufficient', 'timeliness', SPECIAL_SESSION)
    if (reading['source'], reading['source_version'], reading['unit']) != ('us-treasury', VERSION, '%'):
        raise WitnessError('failed', 'accuracy', '黄金实际利率须取美国财政部十年期百分数原值')
    evidence = reading['evidence']
    if not (evidence.get('binding') == 'dashboard/DFII10/treasury' and evidence.get('publication_proof')
            and evidence.get('source_available_at') and reading['observation_date'] == previous):
        raise WitnessError('insufficient', 'timeliness', OLD_OBSERVATION)

def verify_published_receipt(reading, session, cutoff, calendar):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from .factor_catalog_values import WitnessError

    if not (cutoff.tzinfo and cutoff.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat() == session
            and calendar['first'] <= session <= calendar['last'] and sessions(session, session, 'CN') == [session]):
        raise WitnessError('insufficient', 'timeliness', '该班次缺少已登记的交易日历')
    day = date.fromisoformat(real_yield_target(cutoff))
    while day.weekday() >= 5 or day.isoformat() in calendar['closed']:
        day -= timedelta(days=1)
    if day.isoformat() < calendar['first'] or reading['observation_date'] != day.isoformat():
        raise WitnessError('insufficient', 'timeliness', f'截止前应收到美国财政部 {day} 的十年期实际利率')
    if (reading['source'], reading['source_version'], reading['unit']) != ('us-treasury', VERSION, '%'):
        raise WitnessError('failed', 'accuracy', '黄金实际利率须取美国财政部十年期百分数原值')
    evidence = reading['evidence']
    try:
        issued, received, stored = [datetime.fromisoformat(t) for t in
            (evidence['source_available_at'], reading['collected_at'], reading['published_at'])]
        verified = (issued.astimezone(ZoneInfo('America/New_York')).date() >= day and
                    all(t.utcoffset() is not None for t in (issued, received, stored))
                    and issued <= received <= stored <= cutoff)
    except (KeyError, TypeError, ValueError):
        verified = False
    if not (verified and evidence.get('binding') == 'dashboard/DFII10/treasury' and evidence.get('publication_proof')):
        raise WitnessError('insufficient', 'timeliness', '财政部原件缺少截止前的发布或收件记录')
