"""Shared human-facing names; evidence is never inferred from a green sibling."""

LABELS = {'rank': '序准', 'value': '值准', 'distribution': '分布', 'strategy': '策略'}
STATUSES = {'passed': '通过', 'not_passed': '不通过', 'insufficient': '样本不足', 'pending': '待检查'}


def item(kind, status, reason):
    return dict(name=LABELS[kind], status=STATUSES[status], code=status, reason=reason)


def summary(rank, value, distribution, strategy='pending'):
    r = rank['status']
    return {
        '序准': item('rank', r, rank['next_action']),
        '值准': item('value', value, '三档支持、普通机会含义、分档收益和删年检查分别保留；序准失败先处理算法。'),
        '分布': item('distribution', distribution, '不要求均匀；通过表示完整性与异常排查完成，不代表预测准确。'),
        '策略': item('strategy', strategy, '按同一评分复算满仓、固定75%、旧策略、同平均仓位及成本；保序不保证策略不变。'),
    }
