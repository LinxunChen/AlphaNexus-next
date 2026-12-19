"""Read-only, public projections of the archived judgments and their original comparisons."""

import sqlite3
from datetime import date, datetime
from html import escape

from .ai_observation_store import read_observation, web_input_review
from .score_numbers import score_number
from .time_presentation import beijing_time, date_html, date_label

BANDS = {3: '偏低', 5: '普通', 7: '偏高'}
INPUT_STATES = {'invalid': '输入异常', 'unverified': '输入待核验'}
UPDATE = {'pending': '等待生成', 'running': '正在生成', 'retry': '等待重试',
          'failed': '本次生成失败', 'missing': '尚无评分', 'unavailable': '归档暂不可读',
          'blocked': '输入未通过，暂停评分', **INPUT_STATES}


def update_label(view):
    if view.get('status') == 'blocked' and view.get('qualification_receipt'):
        return '暂停评分'
    return UPDATE.get(view.get('status'), '尚无评分')


def valid_session(day):
    try:
        return isinstance(day, str) and date.fromisoformat(day).isoformat() == day
    except ValueError:
        return False


def read_ai_observation(path, symbol, target, selected_date=None, *, as_of=None):
    """Serve only the requested archive, keeping the input snapshot and skill prompt private."""
    empty = {'target': target, 'selected_date': selected_date, 'dates': [], 'record': None}
    if (target is None or (selected_date is not None and
                           (not valid_session(selected_date) or selected_date > target))):
        return {**empty, 'status': 'missing'}
    try:
        view = read_observation(path, symbol, target=target, selected_date=selected_date, as_of=as_of)
    except (OSError, sqlite3.Error, ValueError):
        return {**empty, 'status': 'unavailable'}
    view['dates'] = [day for day in view['dates'] if day <= target]
    saved = view.get('record')
    if not saved:
        return {**view, 'record': None}
    result, metadata, comparison = saved.get('result'), saved.get('metadata'), saved.get('comparison')
    try:
        generated = datetime.fromisoformat(saved['generated_at'])
    except (ValueError, TypeError, KeyError):
        generated = None
    if (not isinstance(result, dict) or not isinstance(metadata, dict) or not valid_session(saved.get('session'))
            or not isinstance(result.get('reason'), str) or not isinstance(result.get('watch'), str)
            or (result.get('score') is not None and (type(result['score']) is not int or result['score'] not in BANDS))
            or generated is None or generated.tzinfo is None
            or (comparison is not None and not isinstance(comparison, dict))):
        return {**empty, 'status': 'unavailable'}
    record = {
        'session': saved['session'], 'generated_at': saved['generated_at'],
        'model': metadata.get('model'), 'effort': metadata.get('effort'),
        'skill_version': metadata.get('skill_version'),
        'score': result.get('score'), 'reason': result['reason'], 'watch': result['watch'],
        'comparison': ({key: comparison.get(key) for key in
                        ('status', 'online_score', 'online_band', 'online_model', 'summary',
                         'record_id', 'input_snapshot_id', 'observed_at')} if comparison else None),
    }
    if symbol == '518850' and metadata.get('gold_dollar_market'):
        from .gold_dollar_market import commentary_text
        market = metadata['gold_dollar_market']
        if market.get('session') == saved['session']:
            record['dollar_market_text'] = commentary_text(market)
    if symbol == 'BRK-B':
        review = web_input_review(path, symbol, saved['session'], saved['snapshot'], metadata, saved['enqueued_at'])
        record.update(review)
        if 'input_status' in review:
            record.update(watch='原始判断已归档。', comparison=None)
    return {**view, 'record': record}


def _comparison_text(comparison):
    if not comparison:
        return '同日对照', '等待同一交易日的量化评分。'
    title = {'same_band': '同档原因', 'different_band': '分歧原因',
             'different_purpose': '口径差异', 'insufficient': '同日对照'}.get(comparison.get('status'), '同日对照')
    score = comparison.get('online_score')
    prefix = ''
    if isinstance(score, (int, float)):
        band = {'低': '偏低', '中': '中性', '高': '偏高'}.get(comparison.get('online_band'))
        label = f" · {band}" if band else ''
        prefix = f'<strong>量化评分 {escape(score_number(score))} 分{label}。</strong> '
    summary = comparison.get('summary') or '暂无对照说明。'
    # The comparison is a system-generated sentence. Archived AI reasons and watch notes stay verbatim.
    if comparison.get('status') == 'different_purpose':
        summary = summary.replace('线上分衡量黄金近期下行风险，AI 评估', '量化评分衡量黄金近期下行风险，AI评分评估')
    elif comparison.get('status') in {'same_band', 'different_band'}:
        summary = (summary.replace('AI 更看好。', 'AI评分更高。').replace('AI 更谨慎。', 'AI评分更低。')
                   .replace('线上模型中，', '量化模型中，')
                   .replace('这条线上记录缺少', '这条量化评分记录缺少'))
    return title, prefix + escape(summary)


def _details(record, reference, *, active_model=None):
    title, comparison = _comparison_text(record.get('comparison'))
    if record.get('input_status') in INPUT_STATES:
        title, comparison = '同日对照', '本笔AI评分暂停展示。'
    elif record['score'] is None:
        title, comparison = '同日对照', '当日依据不足，AI评分留空。'
    prior = (record.get("comparison") or {}).get("online_model")
    if prior and active_model and prior != active_model and record.get("input_status") not in INPUT_STATES and record["score"] is not None:
        comparison += f' <small>对照使用切换前的量化模型 {escape(prior)}。</small>'
    generated = record['generated_at']
    local = beijing_time(generated, markup=False)
    short = f'{date_label(local[:10], reference)} {local[11:16]}'
    moment = f'<time datetime="{escape(generated)}" title="{escape(local)}">{escape(short)}</time>'
    market = (f'<dt>美元行情</dt><dd>{escape(record["dollar_market_text"])}</dd>'
              if record.get('dollar_market_text') else '')
    return (f'<dl class="ai-facts"><dt>需要留意</dt><dd>{escape(record["watch"])}</dd>'
            f'<dt>{title}</dt><dd>{comparison}</dd>{market}</dl>'
            f'<p class="ai-stamp"><span>行情截至 {date_html(record["session"], reference)}</span> · '
            f'<span>AI评分生成于 {moment}（北京时间）</span></p>')


def _history(asset, view, tracking_view, window, friction):
    chosen = view.get('selected_date')
    options = ''.join(
        f'<option value="{escape(day)}"{" selected" if chosen == day else ""}>{escape(day)}</option>'
        for day in view.get('dates', [])
    )
    form = '<p>暂无已归档的AI评分。</p>'
    if options:
        fields = {'asset': asset['symbol'], 'tracking_view': tracking_view, 'range': window, 'friction': friction}
        hidden = ''.join(f'<input type="hidden" name="{name}" value="{escape(str(value))}">' for name, value in fields.items())
        form = (f'<form class="ai-history-form" method="get" action="/#ai-history">{hidden}'
                f'<label>交易日 <select name="ai_day">{options}</select></label><button type="submit">查看</button></form>')
    original = ''
    if chosen:
        past = view.get('record')
        if past:
            grade = (f'{past["score"]} 分 · {BANDS[past["score"]]}' if past['score'] in BANDS
                     else INPUT_STATES.get(past.get('input_status'), '数据不足'))
            original = (f'<div class="ai-original"><p><strong>{escape(past["session"])} · {grade}</strong>　'
                        f'{escape(past["reason"])}</p>{_details(past, (asset.get("market_timing") or {}).get("read_at"), active_model=(asset.get("score") or {}).get("model_version"))}</div>')
        elif view.get('status') == 'blocked' and view.get('qualification_receipt'):
            original = f'<p>{escape(chosen)} · 暂停评分。{escape(view["input_limitation"])}</p>'
        else:
            original = '<p>所选交易日没有已归档的AI评分。</p>'
    return (f'<details class="ai-history" id="ai-history"{" open" if chosen else ""}>'
            '<summary><strong>历史AI评分</strong><span>按交易日查看 ›</span></summary>'
            f'{form}{original}</details>')


def render_ai_dashboard_heading(asset, *, tracking_view, window, friction):
    current = asset.get('ai_observation') or {'target': (asset.get('market_timing') or {}).get('expected_session')}
    history = asset.get('ai_observation_history')
    record = current.get('record')
    day = record['session'] if record else current.get('target')
    state = current.get('status', 'missing')
    stale = bool(record and record['session'] != current.get('target'))
    status = update_label(current)
    label = '上次AI评分' if stale else 'AI评分'
    score = record.get('score') if record else None
    if score in BANDS:
        badge = f'<strong class="ai-number">{score} 分</strong><span class="ai-band">{BANDS[score]}</span>'
    else:
        label_state = INPUT_STATES.get(record.get('input_status'), '数据不足') if record else status
        badge = f'<strong class="ai-state">{label_state}</strong>'
    paused = state == 'blocked' and current.get('qualification_receipt')
    reason = record['reason'] if record else None
    if paused:
        reason = current['input_limitation']
    lead = f'<span class="ai-lead">{escape(reason)}</span>' if reason else ''
    stamp = ''
    reference = (asset.get('market_timing') or {}).get('read_at')
    if day:
        stamp = f'<span class="ai-asof">{"数据" if record else "交易日"} {date_html(day, reference)}</span>'
    if record:
        detail = _details(record, reference, active_model=(asset.get("score") or {}).get("model_version"))
    elif paused:
        detail = '<p>当日未调用模型。</p>'
    else:
        detail = '<p>' + escape(current.get('input_limitation') or '该交易日尚无可查看的AI评分。') + '</p>'
    if stale:
        target = escape(current['target'])
        detail = f'<p class="ai-update">{target} {status}，当前展示上次AI评分。</p>' + detail
    history_view = {**history, 'dates': current.get('dates', [])} if history else current
    history_section = _history(asset, history_view, tracking_view, window, friction)
    return (f'<details class="ai-readout"{" open" if history else ""}><summary class="dashboard-heading ai-line">'
            f'<h2>投资仪表盘</h2><span class="ai-toggle"><span>{label}</span>{badge}'
            '<i class="ai-chevron" aria-hidden="true"></i></span>'
            f'{lead}{stamp}</summary><div class="ai-more">{detail}{history_section}</div></details>')
