"""Descriptive plots on entry dates. Never smooth, fit, shift or fill missing data."""
from pathlib import Path

import numpy as np


def month(date):
    return int(date[:4])*12 + int(date[5:7])


def finite(value):
    return value is not None and np.isfinite(value)


def diagnostics(rows, outcome_field='log_excess'):
    rows = sorted(rows, key=lambda r: r['entry_date'])
    field = 'display_score' if any(finite(r.get('display_score')) for r in rows) else 'prediction'
    values = [r[field] for r in rows if finite(r.get(field)) and r.get('included_in_evaluation', True)]
    paired = [(r[field], r[outcome_field]) for r in rows if r.get('included_in_evaluation', True)
              and finite(r.get(field)) and finite(r.get(outcome_field))]
    correlation = None
    if len(paired) >= 3:
        x, y = np.asarray(paired).T
        if len(np.unique(x)) > 1 and len(np.unique(y)) > 1:
            correlation = float(np.corrcoef(x, y)[0, 1])
    changes = []
    for a, b in zip(rows, rows[1:], strict=False):
        if (month(b['entry_date']) - month(a['entry_date']) == 1
                and a.get('included_in_evaluation', True) and b.get('included_in_evaluation', True)
                and finite(a.get(field)) and finite(b.get(field))):
            changes.append(abs(b[field] - a[field]))
    return dict(field=field, frequency='monthly', n=len(values), paired_n=len(paired),
                correlation=correlation, correlation_kind='descriptive_Pearson_no_inference',
                missing_n=sum(r.get('included_in_evaluation', True) and not finite(r.get(field)) for r in rows),
                minimum=min(values) if values else None, maximum=max(values) if values else None,
                unique_n=len(set(values)), constant=bool(values) and len(set(values)) == 1,
                quantiles=[float(v) for v in np.quantile(values, [.1, .5, .9])] if values else None,
                adjacent_pairs=len(changes), median_abs_change=float(np.median(changes)) if changes else None,
                max_abs_change=max(changes) if changes else None,
                unchanged_fraction=float(np.mean(np.asarray(changes) == 0)) if changes else None,
                endpoint_fraction=float(np.mean((np.asarray(values) == 0) | (np.asarray(values) == 10)))
                if field == 'display_score' and values else None)


def limits(values, fixed=None):
    if fixed:
        return fixed
    values = [v for v in values if finite(v)]
    if not values:
        return (-1., 1.)
    low, high = min(values), max(values)
    pad = (high-low)*.08 or max(abs(high)*.08, .01)
    return low-pad, high+pad


def write_charts(result, directory, filename_prefix="", compact=False):
    from PIL import Image, ImageDraw, ImageFont
    font_path = next((p for p in [Path('/System/Library/Fonts/Hiragino Sans GB.ttc'),
                                 Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'),
                                 Path('C:/Windows/Fonts/msyh.ttc')] if p.exists()), None)
    font = ImageFont.truetype(str(font_path), 18) if font_path else ImageFont.load_default(size=18)
    title_font = ImageFont.truetype(str(font_path), 23) if font_path else ImageFont.load_default(size=23)
    def tr(chinese, english):
        return chinese if font_path else english
    colors = ['#1667a5', '#dc7723', '#777777']
    cells = [r for r in result['results'] if r['scope'] == 'common']
    paths = []
    term = '一年' if result.get('primary_horizon', 36) == 12 else '三年'
    years = result.get('primary_horizon', 36) // 12
    for cell in cells:
        rows = sorted(cell['rows'], key=lambda r: r['entry_date'])
        diag = diagnostics(rows)
        field = diag['field']
        score = field == 'display_score' and not compact
        scale = 1 if score else 100
        peers = [r for c in cells if c['clock'] == cell['clock'] for r in c['rows']]
        months = [month(r['entry_date']) for r in peers]
        xlim = (min(months)-.5, max(months)+.5) if months else (-1., 1.)
        value_lim = limits([r.get(field)*scale for r in peers if finite(r.get(field))], (0, 10) if score else None)
        return_lim = limits([r.get(k)*100 for r in peers for k in ['prediction', 'baseline_prediction', 'log_excess'] if finite(r.get(k))])
        step_lim = limits([0, *[diagnostics(c['rows'])['max_abs_change']*scale for c in cells
                              if c['clock'] == cell['clock'] and diagnostics(c['rows'])['field'] == field
                              and diagnostics(c['rows'])['max_abs_change'] is not None]])
        step_lim = (0., max(step_lim[1], .01))
        offset = 200 if score else 0
        im = Image.new('RGB', (1200, 425 if compact else 1160+offset), 'white')
        draw = ImageDraw.Draw(im)
        draw.text((30, 15), f'{result.get("report_context", {}).get("asset", "")} | {cell["candidate_id"]} / {cell["clock"]}' + (' | 合成演示' if result.get('conventions', {}).get('validation_status') == 'synthetic' else ''), fill='#222222', font=title_font)
        draw.text((30, 48), tr('每个点对应一个买入月份及其随后持有收益；不是持有期间的净值曲线。',
                              'X = entry date; future returns aligned to entry, not concurrent returns; gaps kept.'), fill='#555555', font=font)

        def axes(box, domain_x, domain_y, title, x_label, y_label, dates=False, draw=draw):
            left, top, right, bottom = box
            draw.text((left, top-52), title, fill='#222222', font=font)
            draw.text((left, top-28), y_label, fill='#555555', font=font)
            def convert(plot_x, plot_y):
                return (left+(plot_x-domain_x[0])/(domain_x[1]-domain_x[0])*(right-left),
                        bottom-(plot_y-domain_y[0])/(domain_y[1]-domain_y[0])*(bottom-top))
            for value in np.linspace(domain_y[0], domain_y[1], 4):
                _, py = convert(domain_x[0], value)
                draw.line((left, py, right, py), fill='#dddddd')
                precision = 2 if domain_y[1]-domain_y[0] < 1 else 1
                label = f'{value:.{precision}f}' if abs(value) < 1000 else f'{value/1000:.0f}k'
                draw.text((left-10, py), label, fill='#333333', font=font, anchor='rm')
            ticks = (np.ceil(domain_x[0]), np.floor(domain_x[1])) if dates else domain_x
            for i, value in enumerate(np.linspace(ticks[0], ticks[1], 3)):
                px, _ = convert(value, domain_y[0])
                label = (f'{(round(value)-1)//12:04d}-{(round(value)-1)%12+1:02d}' if dates else f'{value:.1f}')
                draw.text((px, bottom+6), label, fill='#333333', font=font, anchor=['la', 'ma', 'ra'][i])
            draw.rectangle(box, outline='#aaaaaa', width=1)
            draw.text(((left+right)/2, bottom+32), x_label, fill='#333333', font=font, anchor='ma')
            return convert

        def time_plot(box, fields, domain_y, title, unit, axes=axes, xlim=xlim, rows=rows, draw=draw):
            xy = axes(box, xlim, domain_y, title, tr('买入日期', 'Entry date'), unit, dates=True)
            for key, color, multiplier in fields:
                previous, previous_month = None, None
                for row in rows:
                    m = month(row['entry_date'])
                    value = row.get(key)
                    point = xy(m, value*multiplier) if finite(value) and row.get('included_in_evaluation', True) else None
                    if previous is not None and point is not None and m-previous_month == 1:
                        draw.line((*previous, *point), fill=color, width=3)
                    if point is not None:
                        draw.ellipse((point[0]-2, point[1]-2, point[0]+2, point[1]+2), fill=color)
                    previous, previous_month = point, m

        if score:
            time_plot((95, 125, 1160, 245), [('display_score', colors[0], 1)], value_lim,
                      tr('冻结展示评分（蓝）；与下图共用买入日期轴', 'Frozen display score (blue); shared entry axis below'), tr('评分（0—10 分）', 'Score (0-10)'))
        time_plot((95, 125+offset, 1160, 325+offset),
                  [('prediction', colors[0], 100), ('log_excess', colors[1], 100), ('baseline_prediction', colors[2], 100)],
                  return_lim, tr(f'预测（蓝）／随后{term}实际收益（橙）／历史均值基准（灰）',
                                 f'Forecast (blue) / realized next {years} years (orange) / baseline (gray)'),
                  tr('年化对数超现金收益（%）', 'Annualized log cash-excess return (%)'))
        if compact:
            draw.text((30, 395), tr('蓝／橙／灰同单位；各买入月随后12个月收益。未成熟、缺失处断开，不作平滑。',
                                  'Same return units; future outcomes aligned to entry. Selected by 1-year J and checks.'), fill='#555555', font=font)
            path = Path(directory) / f'forecast-{filename_prefix}{cell["candidate_id"]}-{cell["clock"]}.png'
            im.save(path)
            paths.append(path)
            continue
        selected_label = tr('评分（分）', 'Score') if score else tr('预测收益（年化对数超现金 %）', 'Forecast log cash-excess (%)')
        values = [r[field]*scale for r in rows if r.get('included_in_evaluation', True) and finite(r.get(field))]
        counts, edges = np.histogram(values, bins=np.linspace(value_lim[0], value_lim[1], 11))
        peer_max = max((max(np.histogram(
            [r[field]*scale for r in c['rows'] if r.get('included_in_evaluation', True) and finite(r.get(field))],
            bins=edges)[0]) for c in cells if c['clock'] == cell['clock']), default=0)
        hist_y = (0, max(1, int(peer_max))*1.15)
        xy = axes((95, 435+offset, 535, 615+offset), value_lim, hist_y,
                  tr('分布（含尚未成熟的预测）', 'Distribution (includes pending forecasts)'), selected_label, tr('案例数', 'Count'))
        for i, count in enumerate(counts):
            x0, y0 = xy(edges[i], count)
            x1, y1 = xy(edges[i+1], 0)
            draw.rectangle((x0+2, y0, x1-2, y1), fill=colors[0])
        xy = axes((720, 435+offset, 1160, 615+offset), value_lim, return_lim,
                  tr(f'与随后{term}实际收益的对应关系', f'Association with next {years}-year return'), selected_label,
                  tr('实际年化对数超现金收益（%）', 'Actual log cash-excess (%)'))
        for row in rows:
            if row.get('included_in_evaluation', True) and finite(row.get(field)) and finite(row.get('log_excess')):
                x, y = xy(row[field]*scale, row['log_excess']*100)
                draw.ellipse((x-3, y-3, x+3, y+3), fill=colors[0])
        changes = []
        for a, b in zip(rows, rows[1:], strict=False):
            if (month(b['entry_date']) - month(a['entry_date']) == 1 and finite(a.get(field)) and finite(b.get(field))
                    and a.get('included_in_evaluation', True) and b.get('included_in_evaluation', True)):
                changes.append((month(b['entry_date']), abs(b[field]-a[field])*scale))
        xy = axes((95, 735+offset, 1160, 855+offset), xlim, step_lim,
                  tr('相邻月份绝对变化（不跨缺月连接、不事后平滑）', 'Absolute monthly changes (no bridging gaps or smoothing)'),
                  tr('买入日期', 'Entry date'), tr('变化（分）', 'Change (score)') if score else tr('变化（百分点）', 'Change (percentage points)'), dates=True)
        for m, change in changes:
            x, y = xy(m, change)
            _, zero = xy(m, 0)
            draw.line((x, zero, x, y), fill=colors[0], width=4)
        wealth_lim = limits([r.get(k) for r in peers for k in ['terminal_amount', 'cash_terminal_amount']])
        time_plot((95, 970+offset, 1160, 1080+offset), [('terminal_amount', colors[1], 1), ('cash_terminal_amount', colors[2], 1)],
                  wealth_lim, tr(f'{term}期末金额：标的（橙）／现金（灰）；各起点单独计算', 'Terminal wealth: asset (orange) / cash (gray); separate cases'), result['currency'])
        draw.text((30, 1130+offset), tr(f'相关和形态只作诊断；{term}窗口重叠，不能据此认定独立预测能力。正式选优仍看 J 与辅助检查。',
                                      'Correlation and shape are diagnostic only; overlapping cases. Selection remains J plus checks.'), fill='#555555', font=font)
        path = Path(directory) / f'forecast-{filename_prefix}{cell["candidate_id"]}-{cell["clock"]}.png'
        im.save(path)
        paths.append(path)
    return paths


def write_annual_charts(result, directory):
    from .forecast_reporting import selected_primary_row
    paths = []
    for horizon, evaluation in [(12, result), (36, result['auxiliary_evaluations']['36'])]:
        paths.extend(write_charts(evaluation, directory, filename_prefix=f'h{horizon}-'))
    winner = selected_primary_row(result)
    if winner:
        paths.extend(write_charts(dict(result, results=[winner]), directory, filename_prefix='main-', compact=True))
    return paths
