"""Paired research comparisons for separately frozen combination and deletion paths."""

import pandas as pd

from . import score_promotion_metrics as m
from .score_rolling import diagnose, forward_selection
from .score_validation import compare


def validate_combinations(pool, *, panels, development=None, native=None, periods=()):
    """Validate one asset on a common calendar, without manufacturing combined scores.

    Each tuple keys the *refitted* rolling and native scores with those components.
    () is the incumbent. An omitted subset, a changed calendar or missing evidence
    vetoes the step. This evaluator has no release or holdout authority.
    """
    comparisons = []
    periods = tuple(periods)

    def assess(before, after):
        check = dict(before=before, after=after, passed=False)
        comparisons.append(check)
        if before not in panels or after not in panels:
            check["reason"] = "未登记组合或对应的删除路径"
            return False
        old, new = panels[before], panels[after]
        if not all(panel.get("verified") is True for panel in (old, new)):
            check["reason"] = "组合或对照缺少本版输入及时间验证"
            return False
        if not periods or native is None or development is None:
            raise ValueError("缺少共同验证段或成熟买点")
        for key, index in (("rolling", development.index), ("native", native.index)):
            a, b = old[key], new[key]
            if not a.index.equals(b.index) or not a.index.is_unique or not index.isin(a.index).all():
                raise ValueError("组合与删除对照的交易日不一致")
            if not a.isna().equals(b.isna()) or a.loc[index].isna().any():
                raise ValueError("组合与删除对照的样本不同")
            if not all(s.dropna().between(0, 10).all() for s in (a, b)):
                raise ValueError("组合分数越界")
        added = [k for k in after if k not in before]
        variable = pool[added[0]]["case"]["change"] if len(added) == 1 else {}
        target = "middle_error" if "calibrate" in variable else "advantage"
        rolling = pd.DataFrame(dict(control=old["rolling"], trial=new["rolling"]))
        check["rolling"] = diag = diagnose(development, rolling, periods, target)
        check["native"] = pair = compare(native, old["native"], new["native"], target)
        rows = native.assign(score=new["native"])
        check["rank"] = m._quality(rows, "rank")
        check["value"] = m._quality(rows, "value")
        passed = diag["status"] == "有效" and pair["passed"] and check["rank"]["passed"]
        if "calibrate" in variable:
            passed = passed and check["value"]["passed"]
        if "risk" in variable:
            risk = variable["risk"]
            for item in (diag["pair"], pair):
                stats = item["high_group_comparison"]
                new_risk, old_risk = stats["new"][risk], stats["old"][risk]
                passed = passed and new_risk is not None and old_risk is not None and new_risk < old_risk - m.EPS
        check["passed"] = bool(passed)
        return check["passed"]

    kept, log = forward_selection(pool, assess)
    return dict(kept=kept, log=log, comparisons=comparisons, independent="未验收", release_eligible=False)
