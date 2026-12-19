"""Show the last price-source check inside the asset's provenance disclosure."""

from html import escape

from .time_presentation import beijing_time


def render_collection_record(asset):
    run = asset.get('collection_status') or {}
    provider = asset.get('source_cooldown') or {}
    fields = []
    if run:
        status = run.get('status')
        reason = str(run.get('reason') or '')
        target = run.get('target')
        day = (asset.get('quote') or {}).get('date')
        subject = f'{escape(target)} 行情' if target else '行情'
        if status == 'failed':
            if 'YFRateLimitError' in reason or 'Yahoo 暂时限制' in reason or ('Yahoo' in reason and '429' in reason):
                outcome = 'Yahoo 限制了这次请求'
            else:
                outcome = '这次核对未完成'
            expected = (asset.get('market_timing') or {}).get('expected_session')
            if day and (target or expected) and day >= (target or expected):
                outcome += '，未能核对已保存的行情是否有修订'
        else:
            outcome = {'complete': '已完成', 'running': '正在核对', 'interrupted': '核对中断',
                       'deferred': '请求已暂缓'}.get(status or '', '结果待核验')
        stamp = beijing_time(run.get('finished_at') or run.get('started_at'))
        details = (f'<details class="collection-technical"><summary>技术详情</summary>'
                   f'<p>{escape(reason)}</p></details>') if reason else ''
        fields.append(f'<dt>最近行情核对</dt><dd>{stamp} · {subject} · {outcome}。{details}</dd>')
    state = provider.get('status')
    if state == 'cooling':
        fields.append(f'<dt>Yahoo 请求状态</dt><dd>最早可在 {beijing_time(provider.get("retry_at"))} 重试。</dd>')
    elif state == 'ready_to_retry':
        fields.append('<dt>Yahoo 请求状态</dt><dd>已可重试，仍待后续请求验证。</dd>')
    elif state == 'unavailable':
        fields.append(f'<dt>Yahoo 请求状态</dt><dd>{escape(provider.get("reason") or "暂缓请求。")}</dd>')
    if not fields:
        return ''
    return '<dl class="provenance collection-record">' + ''.join(fields) + '</dl>'
