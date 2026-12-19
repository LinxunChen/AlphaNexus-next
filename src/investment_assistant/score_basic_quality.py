"""Basic-use qualification and separately retained regime/phase diagnostics."""

from copy import deepcopy

from .score_check_labels import item


def status(values):
    values = list(values)
    return ('not_passed' if 'not_passed' in values else 'pending' if 'pending' in values
            else 'insufficient' if 'insufficient' in values else 'passed')


def pressure_evidence(test):
    """Supported changes to return direction and risk, on the original groups."""
    if not test['supported']:
        return []
    snap = test['candidate']
    risks = snap.get('risk', {})
    notes = []
    direction = [('G', snap.get('G')), ('高分组超现金收益', snap.get('group_means', {}).get('high')),
                 ('高低组收益差', snap.get('delta'))]
    failed = [f'{name} {value*100:+.2f} 个百分点' for name, value in direction
              if value is not None and value <= 0]
    if failed:
        notes.append('收益方向反例，' + '，'.join(failed))
    gaps = snap.get('adjacent_gaps', {})
    for key, name in [('middle_minus_low', '中分比低分'), ('high_minus_middle', '高分比中分')]:
        gap = gaps.get(key)
        if gap is not None and gap <= 0:
            notes.append(f'相邻组收益未递增，{name} {gap*100:+.2f} 个百分点')
    labels = dict(principal_loss_frequency='亏本金比例', mean_principal_shortfall='平均亏损负担',
                  mean_holding_drawdown='平均持有最大回撤')
    for key in risks.get('failures', []):
        if key in labels:
            notes.append(f'高分组{labels[key]}比全部案例高 {risks["differences"][key]*100:.2f} 个百分点')
    return notes


def rank_result(original):
    """Consume complete shared arithmetic; change only explicitly approved gates."""
    result = deepcopy(original)
    full, stress = result.get('full'), result.get('stress')
    if full is None:
        return dict(result, status='insufficient', core_stress_status='insufficient', warnings=[],
                    next_action='主评价成熟案例不足；已完成支持量检查。')
    # Unsupported estimates cannot establish a supported failure.
    full_state = full['status'] if full['sufficient'] else 'insufficient'
    tests = (stress or {}).get('tests', [])
    core = []
    warnings = []
    for test in tests:
        snap = test['candidate']
        supported = test['supported']
        values = [snap.get('G'), snap.get('group_means', {}).get('high'), snap.get('delta')]
        state = ('insufficient' if not supported or any(v is None for v in values)
                 else 'not_passed' if any(v <= 0 for v in values) else 'passed')
        required = test['test'].startswith(('single:', 'influential:'))
        test['basic_core_required'] = required
        test['basic_direction_status'] = state
        if required:
            core.append(state)
        pressure = pressure_evidence(test)
        if pressure:
            warnings.append(dict(test=test['test'], kind='pressure_details', qualification_gate=False,
                                 reason=test['test'] + ' · ' + '，'.join(pressure)))
        if state != 'passed' or test['status'] != 'stable':
            kind, name = test['test'].split(':', 1)
            label = {'single': '删除单个案例', 'influential': '删除影响最大的约5%案例',
                     'entry_year': '删除买入年', 'holding_year': '删除持有年份涉及案例'}[kind]
            counts = '/'.join(str(snap['group_counts'][g]) for g in ('low', 'middle', 'high'))
            detail = ('剩余支持不足，不能判断稳健性。' if state == 'insufficient'
                      else '高分核心收益优势出现反例。' if state == 'not_passed'
                      else '核心收益优势保留，局部相邻组顺序倒挂。')
            warnings.append(dict(test=test['test'], kind='insufficient' if state == 'insufficient'
                                 else 'return_direction' if state == 'not_passed' else 'adjacent_order',
                                 reason=f'{label} {name}：低/中/高剩余{counts}例；{detail}',
                                 qualification_gate=required and state != 'passed'))
    # Empty/truncated deletion evidence never certifies a model.
    n = full['n']
    singles = [t for t in tests if t['test'].startswith('single:')]
    influential = {t['test'] for t in tests if t['test'].startswith('influential:')}
    complete = (len(singles) == n and len({t['test'] for t in singles}) == n
                and influential == {'influential:G', 'influential:middle_minus_low', 'influential:high_minus_middle'})
    core_state = status(core) if complete else 'pending'
    diagnostics_complete = (len(tests) == original.get('stress_comparisons')
                            and len({t['test'] for t in tests}) == len(tests)
                            and any(t['test'].startswith('entry_year:') for t in tests)
                            and any(t['test'].startswith('holding_year:') for t in tests))
    basic = status([full_state, core_state, 'passed' if diagnostics_complete else 'pending'])
    action = {'passed': '主评价完整样本及少数案例核心优势通过；行情及辅助压力结果另列。',
              'not_passed': '主评价存在有支持的核心收益、顺序或风险失败；先排除检查错误。',
              'insufficient': '主评价必要支持量不足，不能授予基本质量通过。',
              'pending': '必要单例或5%案例删除检查未完成。'}
    return dict(result, status=basic, core_stress_status=core_state, warnings=warnings,
                diagnostics_completed=diagnostics_complete,
                next_action=action[basic], scope='基本用途；整年删除及压力相邻顺序单列诊断')


def quality_checks(rank, value, distribution, *, value_warnings=(), value_reason=None):
    return {
        '序准': dict(item('rank', rank['status'], rank['next_action']),
                   warnings=rank.get('warnings', [])),
        '值准': dict(item('value', value, value_reason or '主评价三档支持、普通机会含义、收益顺序及风险；删年刻度另列提示。'),
                   warnings=list(value_warnings)),
        '分布': dict(item('distribution', distribution, '完整性及集中、贴边、跳变、漂移调查；合理形态不否决。'), warnings=[]),
    }


def aggregate(cases, *, primary_clock):
    """Exactly one frozen primary decides basic quality; every case stays visible."""
    primary = [c for c in cases if c['clock'] == primary_clock and c['phase'] == 'month_end']
    if len(primary) != 1:
        raise ValueError('exactly one predeclared primary clock/month_end required')
    main = primary[0]
    checks = deepcopy(main['quality_checks'])
    if set(checks) != {'序准', '值准', '分布'}:
        raise ValueError('three basic quality dimensions required')
    for name, check in checks.items():
        check.setdefault('warnings', [])
        for case in cases:
            if case is main:
                continue
            aux = case['quality_checks'][name]
            if aux['status'] != '通过' or aux.get('warnings'):
                phase = {'month_end': '月末', 'day5': '第5交易日', 'day10': '第10交易日', 'day15': '第15交易日'}[case['phase']]
                clock = '同输入时钟' if case['clock'] == primary_clock else '对照时钟'
                details = aux.get('warnings', [])
                explanation = '；'.join(x.get('reason') or x.get('test') or x['kind'] for x in details[:2]) if details else aux['reason']
                check['warnings'].append(dict(kind='auxiliary', clock=case['clock'], phase=case['phase'],
                    status=aux['status'], reason=f'辅助{phase}（{clock}）：{aux["status"]}；{explanation}',
                    details=deepcopy(details)))
    return checks
