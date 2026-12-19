"""Full source-rank review before mapping; frozen v6 economics are reused."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import forecast_opportunity as economics
from .score_rank_support import rules as support_rules

ROOT = Path(__file__).resolve().parents[2]


def review(outcomes, reference, *, sampling_role='primary', max_stress_comparisons=None):
    meaning = json.loads((ROOT / 'research/contracts/score-meaning-v6.json').read_text())
    standard = json.loads((ROOT / 'research/contracts/score-review-standard-v6.json').read_text())
    policy = support_rules()
    s = meaning['support']
    if sampling_role not in {'primary', 'auxiliary'}:
        raise ValueError('explicit primary or auxiliary sampling role required')
    support = dict(minimum_mature_training_origins=s['minimum_n'],
                   minimum_common_evaluation_origins=3 * s['minimum_n'],
                   minimum_origins_per_group=s['minimum_n'],
                   minimum_entry_year_coverage=s['minimum_years'],
                   minimum_remaining_support_after_each_deletion=(s['minimum_remaining_n'] if sampling_role == 'primary'
                       else meaning['auxiliary_minimum_remaining_n']))
    remaining = policy['deletion'][sampling_role + '_minimum_n_per_group']
    support['minimum_origins_per_group_after_each_deletion'] = remaining
    support['minimum_remaining_support_after_each_deletion'] = 3 * remaining
    rows, ref = pd.DataFrame(outcomes).copy(), pd.DataFrame(reference)
    if rows.empty:
        return dict(status='insufficient', full=None, stress=None,
                    next_action='补充成熟案例；不能靠映射制造证据。')
    if ref.date.duplicated().any() or rows.signal_date.duplicated().any():
        raise ValueError('unique source ranking and outcome dates required')
    rows['prediction'] = ref.set_index('date').value.reindex(rows.signal_date).to_numpy()
    if not np.isfinite(rows[['prediction', 'simple_excess', 'log_return', 'drawdown']].to_numpy()).all():
        raise ValueError('complete finite source rank and outcomes required; never shrink the cohort')
    if 'log_excess' not in rows:
        cash = np.expm1(rows.log_return) - rows.simple_excess
        if (cash <= -1).any():
            raise ValueError('inconsistent cash outcome')
        rows['log_excess'] = rows.log_return - np.log1p(cash)
    rows['training_applicable'], rows['training_n'] = False, 0
    full, frame = economics.screen(rows, support, standard, prediction_target=economics.ORDINAL_TARGET)
    required = len(frame) + 3 + frame.entry_date.str[:4].nunique() + len(economics.calendar_years(frame))
    budget = meaning['rank_stress_budget'] if max_stress_comparisons is None else max_stress_comparisons
    if required > budget:
        raise ValueError(f'full rank deletion budget required: {required} > {budget}; no truncation')
    stress = economics._stress(frame, support, standard['opportunity_review'])
    status = ('not_passed' if full['status'] == 'not_passed' or stress['robustness_status'] == 'dependent'
              else 'insufficient' if full['status'] == 'insufficient' or stress['robustness_status'] == 'insufficient'
              else 'passed')
    action = {'not_passed': '序准不通过：先排除数据和检查错误，再优化评分算法；停止末端映射调优。',
              'insufficient': '序准样本不足：补充证据；不能靠映射凑通过。',
              'passed': '序准通过：再检查值准；分布好看不能替代值准。'}
    return dict(status=status, full=full, stress=stress, stress_comparisons=len(stress['tests']),
                support_policy=policy['standard_id'], applied_support=support,
                next_action=action[status], scope='原始排名；全样本与固定分组删除；不是独立前瞻认证')
