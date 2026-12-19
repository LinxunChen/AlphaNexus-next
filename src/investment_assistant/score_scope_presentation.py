"""Display one identified score and account history at a time."""
from html import escape
from math import isclose
from urllib.parse import urlencode

from .time_presentation import beijing_time


def scope_menu(symbol, view):
    selected = view['selected']
    links = ''.join(
        f'<a href="/?{escape(urlencode({"asset":symbol,"evidence":key}))}#effect-tracking" '
        f'aria-current="{"page" if key == selected else "false"}">{escape(label)}</a>'
        for key, label in view['options'].items()
    )
    return ('<details class="score-scope-menu"><summary>查看范围 · '
            + escape(view['options'].get(selected, '未知范围'))
            + '</summary><nav aria-label="效果跟踪范围">' + links + '</nav></details>')


def _plot(rows, labels, *, score=False, historical=False):
    if not rows or not any(v is not None for row in rows for v in row[1:]):
        return '<p class="effect-empty">尚无可绘制的记录。</p>'
    values = [v for row in rows for v in row[1:] if v is not None]
    lo, hi = (0, 10) if score else (min(values), max(values))
    if isclose(hi, lo):
        lo, hi = lo - 1, hi + 1
    def y(value):
        return 98 - 82 * (value-lo)/(hi-lo)
    svg = []
    for tick in (lo, (lo+hi)/2, hi):
        svg.append(f'<line x1="38" x2="472" y1="{y(tick):.1f}" y2="{y(tick):.1f}" stroke="#dce5e1"/>'
                   f'<text x="32" y="{y(tick)+3:.1f}" text-anchor="end">{tick:.0f}</text>')
    for col, color in enumerate(('#137c70','#ac5a15')[:len(labels)], 1):
        segment = []
        for i, row in enumerate([*rows, [None]*(len(labels)+1)]):
            value = row[col]
            if value is not None:
                segment.append((38 + 434 * i / max(1,len(rows)-1), y(value)))
            elif segment:
                if len(segment) == 1:
                    x, level = segment[0]
                    radius = 4 if len(labels) == 2 and col == 1 else 2.8
                    svg.append(f'<circle cx="{x:.2f}" cy="{level:.2f}" r="{radius}" fill="{color}"/>')
                else:
                    path = ' '.join(f'{x:.2f},{level:.2f}' for x,level in segment)
                    dash = ' stroke-dasharray="4 2"' if historical else ''
                    svg.append(f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="1.6"{dash}/>')
                segment = []
    legend = ' · '.join(escape(x) for x in labels)
    return (f'<svg class="score-scope-plot" role="img" aria-label="{legend}" viewBox="0 0 480 108">'
            + ''.join(svg) + '</svg><div class="score-scope-axis"><time>' + escape(rows[0][0])
            + '</time><time>' + escape(rows[-1][0]) + '</time></div>')


def _number(value, digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def _pct(value):
    return '—' if value is None else f'{value:+.2%}'


def _returns(data, model_label):
    stats = data['statistics']
    rows = []
    for key, label in [('model', model_label), ('fixed75', '固定 75%')]:
        item = stats[key]
        drawdown = item.get('max_drawdown')
        rows.append(f'<tr><th>{escape(label)}</th><td>{_pct(item["interval_return"])}</td>'
                    f'<td>{_pct(-drawdown) if drawdown is not None else "—"}</td>'
                    f'<td>{_number(item.get("sharpe"))}</td></tr>')
    return ('<div class="effect-table-wrap"><table class="effect-table"><thead><tr>'
            '<th>策略</th><th>区间收益</th><th>最大回撤</th><th>夏普率</th></tr></thead><tbody>'
            + ''.join(rows) + '</tbody></table></div>')


def _daily(data):
    scores = {day:score for day,score in data['scores']}
    navs = {day:(a,b) for day,a,b in data['accounts']}
    stamps = data.get('observed_at')
    rows = []
    for day in sorted(set(scores) | set(navs),reverse=True):
        a,b = navs.get(day,(None,None))
        stamp = ('<td>' + (beijing_time(stamps.get(day)) if day in stamps else '—') + '</td>'
                 if stamps is not None else '')
        rows.append(f'<tr><th>{escape(day)}</th><td>{_number(scores.get(day),4)}</td>'
                    f'<td>{_number(a,4)}</td><td>{_number(b,4)}</td>{stamp}</tr>')
    time_heading = '<th>量化评分实际保存时间</th>' if stamps is not None else ''
    return ('<details class="scope-detail"><summary>逐日量化评分与模拟净值</summary><div class="tracking-table-wrap">'
            '<table><thead><tr><th>交易日</th><th>量化评分</th><th>模型净值</th><th>固定 75%</th>' + time_heading
            + '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div></details>')


def _observed_score(data):
    forward = data.get('forward')
    if forward is None:
        return '<p>一年期到期记录待核验。</p>'
    return (f'<p>实际保存 {len(data["observed_at"])} 个日分，{forward.get("monthly_cases",0)} 个合格月末信号，'
            f'{forward.get("n",0)} 个已满一年，{forward.get("pending_n",0)} 个待满一年。</p>')


def _historical_score(data):
    ratings = data['ratings']
    bands = []
    for key, label in [('low','低于 4 分'),('middle','4–6 分'),('high','高于 6 分')]:
        item = data['bands'][key]
        bands.append(f'<tr><th>{label}</th><td>{item["n"]}</td><td>{_pct(item["actual_mean"])}</td></tr>')
    return (f'<p>序准 <strong>{escape(ratings["序准"])}</strong> · 值准 <strong>{escape(ratings["值准"])}</strong>'
            f' · {data["n"]} 个满一年的月末买点。截至 {escape(data["outcome_cutoff"])}。</p>'
            '<div class="effect-table-wrap"><table class="effect-table"><thead><tr><th>分档</th><th>买点</th>'
            '<th>一年平均超现金收益</th></tr></thead><tbody>' + ''.join(bands) + '</tbody></table></div>')


def render_scope(asset):
    view = asset['score_evidence_scope']
    mode, binding = view['selected'], view['binding']
    heading = scope_menu(asset['symbol'], view)
    body = f'<section id="effect-tracking" class="panel effect-tracking score-scope"><h2>效果跟踪</h2>{heading}'
    if view.get('error'):
        return body + '<p class="notice">' + escape(view['error']) + '</p></section>'
    data = view['data']
    frozen = mode in ('index','etf')
    model = binding['archive_label'] if mode == 'archive' else binding['current_label']
    source = binding['index_label'] if mode == 'index' else asset['symbol'] + ' ETF'
    if frozen:
        method = (f'{source}，以{binding[mode+"_execution"]}模拟成交。'
                  f'按月末评分调仓，单边费用 0.05%，其余资金计入人民币现金。')
        if mode == 'index':
            method += (f'指数发布于 {binding["index_publication"]}。满一年样本中，'
                       f'{binding["index_prelaunch_months"]} 个信号来自发布前回溯，'
                       f'{binding["index_postlaunch_months"]} 个来自发布后历史。')
    else:
        method = (f'{source}，评分取该版实际保存的记录。两组模拟账户分别以 {data["boundary"]} '
                  '的收盘余额为 100，单边费用 0.05%。')
    evidence = _historical_score(data) if frozen else _observed_score(data)
    title = model+' · '+view['options'][mode] if frozen else view['options'][mode]
    if not frozen and len(data['accounts']) <= 1:
        method += '上线后收益从下一个有效估值日开始累计。'
    body += (f'<p class="score-scope-source"><b>{escape(title)}</b> · '
             + escape(method) + '</p><div class="effect-columns"><section class="score-effects"><h3>逐日量化评分</h3>'
             + _plot(data['scores'], ['量化评分（0–10 分）'],score=True,historical=frozen) + evidence
             + '</section><section class="tracking"><h3>模型策略与固定 75%</h3>'
             + '<p class="scope-legend"><span>模型策略</span><span>固定 75%</span></p>'
             + _plot(data['accounts'], [model+'净值','固定 75% 净值'],historical=frozen)
             + _returns(data,model) + '</section></div>' + _daily(data))
    if not frozen:
        events = data.get('executions') or []
        names = {'model':model, 'fixed75':'固定 75%'}
        labels = {'executed':'已模拟成交','skipped':'已跳过','pending':'等待执行'}
        reasons = {'missed opening session; no retrospective fill':'错过约定开盘'}
        listing = ''.join(f'<li>{escape(day)} · {escape(names[strategy])} · {escape(labels.get(status,status))}'
                          + (f' · {escape(reasons.get(reason,reason))}' if reason else '') + '</li>'
                          for day,strategy,status,reason in events)
        body += (f'<details class="scope-detail"><summary>模拟调仓与版本记录（{len(events)} 条）</summary>'
                 + ('<ul>'+listing+'</ul>' if events else '<p>本段还没有模拟执行记录。</p>')
                 + f'<p>模型 {escape(data["version"])} · 跟踪记录 {escape(data["tracking_id"])}</p></details>')
    return body + '</section>'
