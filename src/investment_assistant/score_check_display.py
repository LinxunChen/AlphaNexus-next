"""Read-only, version-bound three-dimension quality projection."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from .runtime_evidence import in_project

ROOT = Path(__file__).resolve().parents[2]
NAMES = ('序准', '值准', '分布')
STATES = {'通过': 'passed', '不通过': 'failed', '样本不足': 'insufficient', '待检查': 'pending'}


@lru_cache(maxsize=64)
def _case_details(path, fingerprint):
    from .score_basic_quality import pressure_evidence
    from .score_history_evidence import monthly_evidence
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != fingerprint:
        raise ValueError('quality case changed')
    case = json.loads(raw)
    stress = (case.get('source_rank_review') or {}).get('stress') or {}
    pressure = [(test['test'], note) for test in stress.get('tests', []) for note in pressure_evidence(test)]
    return pressure, monthly_evidence(case)


def _verify_evidence(saved, root):
    """A bound summary cannot hide changed calculation cases or frozen inputs."""
    seen = set()

    def check(item, parent=root):
        path = (parent / item['path']).resolve(strict=True)
        if not in_project(path, root):
            raise ValueError('quality evidence outside project')
        key = str(path), item['sha256']
        if key not in seen and hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
            raise ValueError('quality case or source evidence fingerprint changed')
        seen.add(key)
        return path

    if saved.get('check_completion') != 'complete' or not saved.get('cases'):
        raise ValueError('current quality report needs completed cases')
    distribution = check(saved['current_distribution'])
    dated = json.loads(distribution.read_bytes()).get('rolling_12_month', {})
    cutoff = max(dated, default=None)
    pressure = []
    primary = None
    if 'price_provenance' in saved:
        design = json.loads(check(saved['cohort_contract']).read_bytes())
        registered = [(c['definition']['clock'], c['definition'].get('sampling_phase', 'month_end'))
                      for c in design['cases']]
        actual = [(c['clock'], c['phase']) for c in saved['cases']]
        if (design['asset'] != saved['asset'] or design['primary_clock'] != saved['primary_clock']
                or len(set(registered)) != len(registered) or sorted(registered) != sorted(actual)):
            raise ValueError('Tiingo 质量检查未覆盖登记的时钟和采样日')
        check(saved['current_daily'])
        check(saved['current_distribution_drivers'])
    else:
        check(saved['previous_report'])
    for case in saved['cases']:
        path = check(case['report'])
        phase = {'month_end': '月末', 'day5': '第5交易日', 'day10': '第10交易日', 'day15': '第15交易日'}.get(case.get('phase'), '')
        clock = '主时钟' if case.get('clock') == saved.get('primary_clock') else '对照时钟'
        details, measures = _case_details(path, case['report']['sha256'])
        is_primary = bool(saved.get('primary_clock') and case.get('clock') == saved['primary_clock']
                          and case.get('phase') == 'month_end')
        case_inputs = {}
        for test, detail in details:
            kind, _, period = test.partition(':')
            if kind == 'holding_year':
                deletion = f'删除持有期跨 {period} 年的案例'
            elif kind == 'entry_year':
                deletion = f'删除 {period} 年买入的案例'
            elif kind == 'single':
                deletion = f'删除 {period} 的信号'
            elif kind == 'influential':
                metric = {'G': '高分收益优势', 'middle_minus_low': '中低组收益差',
                          'high_minus_middle': '高中组收益差'}.get(period, period)
                deletion = f'删除对{metric}影响最大的约5%案例'
            else:
                deletion = test
            pressure.append(f'{clock} · {phase} · {deletion}：{detail}')
        for name, value in case['source'].items():
            if isinstance(value, dict) and {'path', 'sha256'} <= set(value):
                path = check(value)
                case_inputs[name] = path
                if path.suffix == '.json':
                    raw = json.loads(path.read_text())
                    for key, item in raw.get('inputs', {}).items():
                        case_inputs[key] = check(item, parent=path.parent)
        if is_primary:
            from .score_history_evidence import first_sample, pending_months
            if primary is not None:
                raise ValueError('multiple primary monthly cases')
            primary = dict(measures)
            primary['example'] = first_sample(case_inputs.get('outcomes'), measures['first_signal'])
            if primary['n'] == 0:
                primary.update(pending_months(case_inputs.get('daily'), measures))
    pressure.sort(key=lambda item: 0 if '收益方向反例' in item else 2 if '相邻组收益' in item else 1)
    return cutoff, pressure, primary


def project(asset, *, root=ROOT):
    checks = {k: dict(status='待检查', reason='当前规范尚无同版质量检查记录；原版审核与上线验收另列。') for k in NAMES}
    history = asset.get('score_history') or {}
    meta = asset.get('tracking') or {}
    diagnostics = history.get('diagnostics', {})
    source = diagnostics.get('quality_v8', {}).get('quality_checks') or diagnostics.get('quality_v7', {}).get('four_checks')
    check_source = 'quality_v8' if diagnostics.get('quality_v8') else 'quality_v7' if source else 'unreviewed'
    standard_id = None
    scope = '当前模型已保存的研究检查；通过不等于独立前瞻认证'
    if source:
        checks = {k: dict(status=source[k]['status'], reason=source[k]['reason']) for k in NAMES}
    else:
        # A known original economic counterexample is enough to reject ranking.
        # A positive historical main case alone cannot certify all current phases.
        historical = (asset.get('score_effects') or {}).get('historical', {})
        if historical.get('status') == 'not_passed' or historical.get('robustness_status') == 'dependent':
            checks['序准'] = dict(status='不通过', reason='原评分效果记录存在收益顺序或删年检查失败；先检查并优化评分算法。')
            check_source = 'historical_effects'
        elif historical.get('status') == 'insufficient':
            checks['序准'] = dict(status='样本不足', reason='原评分效果记录样本不足，不能由保序或分布推断通过。')
            check_source = 'historical_effects'
    directory = 'QQQ' if asset['symbol'] == 'QQQM' else asset['symbol']
    path = root / 'research/assets' / directory / 'score-check-display.json'
    cutoff, pressure, subject = None, [], None
    monthly, scope_note = None, None
    error = None
    report_receipt = None
    if meta.get("history_source") == "tiingo":
        # The active replay has fresh daily points and return labels. The old
        # research report cannot qualify a different native price history.
        path = path.with_name("score-check-display-tiingo.json")
        scope = "Tiingo 原生历史复算；完整多时点评级须有对应行情的报告"
        checks = {k: dict(status='待检查', reason='当前 Tiingo 行情尚无已核对的同版质量报告。') for k in NAMES}
        check_source = 'unreviewed'
    definition = meta.get('model_definition_id') or ''
    if (len(definition) == 64 and all(c in '0123456789abcdef' for c in definition)
            and (asset.get('score') or {}).get('qualification') != 'research_reference'):
        version_path = root / 'config/score-evidence-views' / (definition + '.json')
        if version_path.is_file():
            path = version_path
    if path.exists():
        try:
            score = asset.get('score') or {}
            identity = meta
            if score.get('qualification') == 'research_reference':
                explanation = score.get('explanation') or {}
                if (explanation.get('symbol') != asset['symbol']
                        or explanation.get('model_version') != score.get('model_version')):
                    raise ValueError('研究参考的评分与拆解版本不符')
                identity = dict(model_version=score.get('model_version'),
                                model_definition_id=explanation.get('model_definition_id'))
            binding = json.loads(path.read_text())
            for key, expected in [('asset', asset['symbol']), ('model_version', identity.get('model_version')),
                                  ('model_definition_id', identity.get('model_definition_id'))]:
                if binding[key] != expected:
                    raise ValueError('质量检查与当前模型版本不符')
            report_path = (root / binding['report']['path']).resolve(strict=True)
            if not in_project(report_path, root):
                raise ValueError('质量检查资料超出项目目录')
            raw = report_path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != binding['report']['sha256']:
                raise ValueError('质量检查资料指纹变化')
            saved = json.loads(raw)
            if saved['asset'] != binding['asset'] or saved['model_definition_id'] != binding['model_definition_id']:
                raise ValueError('质量检查资料主体不符')
            if meta.get('history_source') == 'tiingo':
                active = (asset.get('score_effects') or {}).get('source') or {}
                provenance = saved.get('price_provenance') or {}
                if (saved.get('standard_id') != 'asset-score-quality-v8'
                        or active.get('price_source') != 'tiingo'
                        or any(not active.get(k) or provenance.get(k) != active[k]
                               for k in ('price_source', 'prices_sha256', 'market_input_id', 'nonprice_input_id'))):
                    raise ValueError('质量报告未绑定当前 Tiingo 行情与模型输入')
            if saved.get('standard_id') == 'asset-score-quality-v8':
                cutoff, pressure, monthly = _verify_evidence(saved, root)
            stored = saved.get('quality_checks') or saved['four_checks']
            checks = {k: stored[k] for k in NAMES}
            standard_id = saved.get('standard_id')
            scope = saved.get('scope') or scope
            subject = binding.get('quality_subject_label')
            check_source = 'report'
            report_receipt = {'sha256': binding['report']['sha256'], 'model_definition_id': binding['model_definition_id'],
                              'model_version': binding['model_version'], 'asset': binding['asset']}
            scope_note = binding.get('score_interpretation')
            reference = binding.get('research_reference')
            if reference:
                try:
                    ref_path = (root / reference['path']).resolve(strict=True)
                    if not in_project(ref_path, root):
                        raise ValueError('reference outside project')
                    ref_raw = ref_path.read_bytes()
                    if hashlib.sha256(ref_raw).hexdigest() != reference['sha256']:
                        raise ValueError('reference changed')
                    ref = json.loads(ref_raw)
                    from .score_history_evidence import comparison
                    scope_note = (f'{reference["subject_label"]}另有 {ref["mature_n"]} 个满一年的月末样本，'
                                  f'4–6 分档平均超现金收益{comparison(ref["middle_difference"])}。')
                except (ValueError, OSError, TypeError, KeyError):
                    scope_note = '补充研究资料未通过核对。'
            if subject:
                effects = asset.get('score_effects') or {}
                native_n = (effects.get('source') or {}).get('native_mature_n')
                if (effects.get('model_version') == binding['model_version']
                        and (effects.get('context') or {}).get('symbol') == binding['asset']
                        and isinstance(native_n, int)):
                    scope_note = f'本标的自身已满一年的月末样本数为 {native_n}。'

        except (ValueError, OSError, KeyError, TypeError):
            error = '质量检查资料未通过版本或证据核对，保留原始评分与旧审核。'
            checks = {k: dict(status='待检查', reason=error) for k in NAMES}
            check_source = 'error'
            monthly, cutoff, pressure, scope_note, subject = None, None, [], None, None
    if any(v.get('status') not in STATES or not v.get('reason') for v in checks.values()):
        raise ValueError('three explicit supported check states required')
    from .score_release_status import read_acceptance

    quality: dict = next((diagnostics[k] for k in ('quality_v8', 'quality_v7', 'quality_v6', 'quality_v5', 'quality_v3', 'quality_v2')
                    if diagnostics.get(k)), {})
    original_review = None
    if history.get('display_review_id') and not history.get('display_review_error'):
        original_review = dict(status=quality.get('original_acceptance_status', quality.get('status')), standard=quality.get('standard_id'))
    from .score_history_evidence import daily_distribution, short_notes
    from .score_history_standard import economic_ratings

    points = history.get('points') or []
    missing = [p['date'] for p in points if isinstance(p, dict) and p.get('date') and p.get('score') is None]
    distribution = daily_distribution(points)
    if subject:
        distribution['subject_label'] = 'ETF 自身' if 'ETF' in (asset.get('name') or '').upper() else '标的自身'
    ratings = economic_ratings(checks)
    notes = short_notes(ratings, monthly, scope_note=scope_note)
    if monthly and monthly.get('scored_month_ends'):
        notes['序准'] = f'冻结回测有 {monthly["scored_month_ends"]} 个月末评分，已满一年的月末样本数为 {monthly["n"]}。'
        if monthly.get('first_maturity'):
            notes['值准'] += f'首个月末信号对应的一年到期日为 {monthly["first_maturity"]}。'
    monitor = (asset.get('score_effect_monitor') or {}).get('checks', [])
    original_gaps = next((item['actual']['missing_dates'] for item in monitor
                          if item.get('field') == 'daily_originals'
                          and isinstance((item.get('actual') or {}).get('missing_dates'), list)), None)
    recent = []
    if distribution['end']:
        from datetime import date

        from dateutil.relativedelta import relativedelta
        start = (date.fromisoformat(distribution['end']) - relativedelta(years=1)).isoformat()
        recent = [p for p in points if isinstance(p, dict) and isinstance(p.get('date'), str)
                  and start < p['date'] <= distribution['end']]
    return dict(checks=checks, ratings=ratings, daily_distribution=distribution,
                recent_daily_distribution=daily_distribution(recent), summary_notes=notes,
                report_receipt=report_receipt if check_source == 'report' else None,
                evidence_period_end=monthly.get('cutoff') if monthly else None,
                sample_example=monthly.get('example') if monthly else None, monthly_evidence=monthly,
                original_missing_dates=original_gaps or [], original_coverage_known=original_gaps is not None, scope=scope, error=error, distribution_through=cutoff,
                missing_score_dates=missing, pressure_evidence=pressure, quality_subject_label=subject,
                source=check_source, release_acceptance=read_acceptance(asset, root=root),
                original_review=original_review, current_quality_status=quality.get('status'),
                review_error=history.get('display_review_error'), current_quality_reason=history.get('reason'), standard_id=standard_id)


def render(value):
    from html import escape

    ratings = value.get('ratings') or value['checks']
    badges = []
    for name in ('序准', '值准'):
        check = ratings[name]
        status = check['status']
        hint = check['reason']
        if check.get('warnings'):
            hint += '。展开“样本口径与研究限制”可查看压力诊断提示。'
        badges.append(
            f'<span class="history-check {STATES[status]}" aria-label="{name}：{status}" '
            f'title="{escape(hint, quote=True)}"><span>{name}</span><b>{status}</b></span>')
    subject = value.get('quality_subject_label')
    source = (f'<span class="history-rating-source" title="序准、值准的评级样本">'
              f'<span>评级样本 </span>{escape(subject)}</span>') if subject else ''
    distribution = value.get('daily_distribution') or {}
    total = distribution.get('n', 0)
    fact = '暂无有效评分'
    if total:
        bands = [('low', '低于4分'), ('mid', '在4–6分'), ('high', '高于6分')]
        key, label = max(bands, key=lambda band: distribution[band[0]])
        fact = f'{distribution[key] * 100 / total:.0f}% {label}'
    return (f'<span class="history-checks"><span class="history-rating-pair">{source}{"".join(badges)}</span>'
            f'<span class="history-distribution-summary"><span>分布</span><b>{fact}</b></span></span>')


def render_acceptance(value, badges, *, historical=False):
    """Keep saved acceptance visible when the badge area shows later checks."""
    from html import escape

    release = value.get('release_acceptance') or {}
    original = value.get('original_review') or {}
    label = (release['label'] if release.get('status') == 'passed' else
             '原版审核通过' if original.get('status') == 'passed' else None)
    if not label or label in badges:
        return ''
    if historical and not label.startswith('原'):
        label = '原' + label
    return (f' <span class="history-acceptance" aria-label="{escape(label, quote=True)}" '
            f'title="原标准验收结果；当前研究检查另列">{escape(label)}</span>')


def validate_acceptance_visibility(history, html):
    """A collapsed history must retain acceptance beside later research states."""
    value = history.get('four_check_display') or {}
    release = value.get('release_acceptance') or {}
    original = value.get('original_review') or {}
    label = (release['label'] if release.get('status') == 'passed' else
             '原版审核通过' if original.get('status') == 'passed' else None)
    if label and label not in html.partition('</summary>')[0]:
        raise ValueError('saved acceptance is hidden in the collapsed score history')


def validate_saved_review_display(history):
    """Publication must exercise the same projection that supplies the badges."""
    from .score_history_evidence import daily_distribution
    from .score_history_standard import economic_ratings

    value = history.get('four_check_display')
    if not value or value.get('error') or value.get('review_error'):
        raise ValueError('score review display missing or unverifiable')
    require_completed_checks(value['checks'])
    ratings = value.get('ratings') or {}
    frozen = economic_ratings(value['checks'])
    if ratings != frozen:
        raise ValueError('displayed economic ratings differ from saved review')
    if value['checks']['分布']['status'] != '通过':
        raise ValueError('distribution integrity and investigation must be complete before release')
    daily = value.get('daily_distribution') or {}
    points = history.get('points') or []
    actual = daily_distribution(points)
    if not actual['n'] or actual['invalid_n'] or any(daily.get(k) != v for k, v in actual.items()):
        raise ValueError('daily score distribution invalid or unavailable')
    if len(points) != actual['n'] + actual['missing_n']:
        raise ValueError('duplicate daily score dates before release')
    current = history['diagnostics'].get('quality_v8', {}).get('quality_checks')
    if not current and value.get('standard_id') != 'asset-score-quality-v8':
        current = history['diagnostics'].get('quality_v7', {}).get('four_checks')
    if current:
        if any(value['checks'][name].get(k) != current[name].get(k) for name in NAMES for k in ('status', 'reason')):
            raise ValueError('displayed quality checks differ from saved review')
    elif any(history['diagnostics'].get(k, {}).get('status') == 'passed'
             for k in ('quality_v6', 'quality_v5', 'quality_v3', 'quality_v2')):
        if (value.get('original_review') or {}).get('status') != 'passed':
            raise ValueError('saved original acceptance missing from score display')


def require_completed_checks(checks):
    """Checked failures and insufficient support are complete; pending is not."""
    if set(checks) != set(NAMES) or any(
            checks[k].get('status') not in {'通过', '不通过', '样本不足'} or not checks[k].get('reason') for k in NAMES):
        raise ValueError('all three score quality checks must be completed before release; pending checks are not allowed')
