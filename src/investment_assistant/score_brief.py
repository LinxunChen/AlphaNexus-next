"""Score changes and short mobile copy for the scheduled market brief."""

import math
import re
from decimal import ROUND_HALF_UP, Decimal
from html import escape

from .asset_labels import asset_label
from .market_clock import calendar
from .notification_presentation import _divider, _p

MARKET_NAMES = {'US': '美股', 'CN': 'A 股'}
SHORT_NAMES = {'QQQM': 'QQQM', 'BRK-B': '伯克希尔', '563020': '红利低波',
               '159209': '红利质量', '159361': 'A500', '518850': '黄金 ETF'}


def rounded(value):
    number = Decimal(str(value)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    return abs(number) if not number else number


def change_between(current, older):
    return rounded(Decimal(str(current)) - Decimal(str(older)))


def score_change(record, earlier, market, eligible):
    """Walk back only to the nearest confirmed side, stopping at a gap or a new model."""
    cal = calendar(market)
    newest = record
    last_date = record['date']
    previous = None
    confirmed_side = None
    for older in earlier:
        if older['date'] >= last_date:
            continue
        last_date = older['date']
        if any(older.get(k) != record.get(k) for k in
               ('model_version', 'model_definition_id', 'evaluation_version', 'final_score_mapping')):
            break
        if cal.previous_session(newest['date']).date().isoformat() != last_date or not eligible(older):
            break
        older_side = rounded(older['score']) >= 6
        if previous is None:
            previous = older
        else:
            newer_side = rounded(newest['score']) >= 6
            if newer_side == older_side or abs(change_between(newest['score'], older['score'])) >= Decimal('.50'):
                confirmed_side = newer_side
                break
        confirmed_side = older_side
        newest = older
    if previous is None:
        return {'change': None, 'previous_score': None, 'previous_date': None, 'sessions': None, 'crossing': None}
    today_side = rounded(record['score']) >= 6
    previous_side = rounded(previous['score']) >= 6
    change = change_between(record['score'], previous['score'])
    crossing = None
    if today_side != confirmed_side and (today_side == previous_side or abs(change) >= Decimal('.50')):
        crossing = 'above' if today_side else 'below'
    return {'change': float(change), 'previous_score': previous['score'], 'previous_date': previous['date'],
            'sessions': 1, 'crossing': crossing}


def _major_change(score):
    return (score.get('sessions') == 1 and score.get('change') is not None
            and abs(rounded(score['change'])) >= 1)


def title_candidate(score):
    return score['status'] == 'current' and (_major_change(score) or bool(score.get('crossing')))


def brief_title(batches):
    prefix = '、'.join(MARKET_NAMES[b['market']] for b in batches) + '评分'
    for source in ('scores', 'ai_scores'):
        candidates = (s for batch in batches for s in batch['evidence'].get(source, ())
                      if title_candidate(s))
        lead = max(candidates, key=lambda s: (_major_change(s), abs(rounded(s['change']))), default=None)
        if lead is not None:
            break
    if lead is None:
        return prefix
    name = SHORT_NAMES.get(lead['symbol'], lead['symbol'])
    kind = 'AI评分' if source == 'ai_scores' else '量化评分'
    if _major_change(lead):
        label = '上升' if lead['change'] > 0 else '下降'
    else:
        label = '达到 6 分' if lead['crossing'] == 'above' else '跌回 6 分以下'
    return f'{prefix}｜{name} {kind}{label}'


def _score_amount(score, *, ai):
    value = rounded(score['score'])
    precision = '.0f' if ai else '.2f'
    amount = '不足 0.01 分' if value == 0 and score['score'] > 0 else f'{value:{precision}} 分'
    if value >= 6:
        amount = '<strong>' + amount + '</strong>'
    if score.get('sessions') == 1 and score.get('change') is not None:
        change = rounded(score['change'])
        delta = f'{change:+{precision}}'
        if change == 0:
            previous = score.get('previous_score')
            if previous is None:
                delta = '持平' if ai else '变动不足 0.01 分'
            elif score['score'] == previous:
                delta = '持平'
            else:
                delta = '微升' if score['score'] > previous else '微降'
        if title_candidate(score):
            delta = '<strong>' + delta + '</strong>'
        amount += f' <span style="margin-left:6px;color:#52656d;font-size:14px;white-space:nowrap;">{delta}</span>'
    return amount


def _research_gap(score, groups):
    from .asset_catalog import DATASETS
    from .data_reminder_content import impact_badges

    symbol = score['symbol']
    state = {'blocked': '本期暂不可用', 'unverified': '待核验', 'not_due': '等数据发布'}.get(score['status'], '本期未出分')
    incidents = []
    score_dataset = 'model' if symbol == 'QQQM' else symbol + ':model'
    for group in groups:
        incident = group.get('incident') or {}
        if symbol in incident.get('score_assets', ()) or (
            score['status'] == 'unverified' and symbol in incident.get('assets', ()) and any(
                c.get('dataset') == score_dataset and c.get('status') == 'unknown'
                for c in group.get('checks', ())
            )
        ):
            incidents.append(incident)
    scopes = ['score'] if score['status'] in {'missing', 'blocked'} else []
    if any('dashboard' in i.get('scopes', ()) and any(
            k == 'price:' + symbol or symbol in DATASETS.get(k.partition(':')[0], {}).get('assets', ())
            for k in i.get('dashboard_fields', ())) for i in incidents):
        scopes.append('dashboard')
    badges = impact_badges(scopes, pending=score['status'] == 'unverified')
    verified_deadline = next((g['incident']['summary'] for g in groups if g.get('cutoff_receipts',{}).get('day')
                              == score.get('target') and symbol in g.get('incident',{}).get('score_assets',())
                              and 'cutoff_receipts' in g),None)
    from .history_dispositions import score_block_scope
    dated = next((review['summary'] for g in groups if (review := g.get('score_block_review'))
                  and review.get('admission_id') and review.get('scope_sha256') == score_block_scope(g)
                  and (review['symbol'],review['day'],review.get('model_version')) ==
                      (symbol,score.get('target'),score.get('expected_model_version'))), None)
    reason = dated or verified_deadline or score.get('brief_reason') or next((i['summary'] for i in incidents if i.get('summary')), '')
    return f'{state} {badges}'.rstrip(), reason


def quant_basis(record):
    """Only attribute points where the original contributions reconcile to the displayed score."""
    try:
        if (record.get('kind') != 'exact_additive' or record['baseline'] != 5
                or record.get('clip_adjustment') or record.get('final_mapping_adjustment')):
            return None
        score = record['score']
        factors = record['factors']
        raw = 5 + sum(f['contribution'] for f in factors)
        if not math.isclose(raw, score, abs_tol=1e-8) or not 0 <= score <= 10:
            return None
        rows = [f for f in factors if f['contribution'] * (score - 5) > 0
                and abs(f['contribution']) >= .05 and f['label'] and '综合评分' not in f['label']]
        lead = sorted(rows, key=lambda f: -abs(f['contribution']))[:2]
        if lead:
            verb = '拉低' if score < 5 else '拉高'
            details = '，'.join(f"{f['label']}{verb}{abs(f['contribution']):.2f}分" for f in lead)
            return f'以5分为基准，{details}。'
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return None


def _diverge(score, ai):
    if not (score and score.get('quant_basis') and score.get('record_id') and score['status'] == 'current'
            and score['symbol'] == ai['symbol'] and score.get('date') and score['date'] == ai.get('date')):
        return False
    q, a = rounded(score['score']), rounded(ai['score'])
    return (q - 5) * (a - 5) < 0 and abs(q - a) >= 3


_DATA_UNIT = re.compile(
    r'(?<![\d#])(?:(?:\d{4}-)?\d{2}-\d{2}(?!\d)|(?:\d{4}年)?\d{1,2}月(?:\d{1,2}日)?|\d{1,2}:\d{2}|'
    r'第\d+分位|[+-]?\d+(?:\.\d+)?(?:%|年期|个(?:中国)?交易日|分)?)'
)


def _detail(text, label=None, *, keep_data_units=False):
    body = escape(text)
    if keep_data_units:
        body = _DATA_UNIT.sub(r'<span style="white-space:nowrap;">\g<0></span>', body)
    if label:
        body = f'<span style="font-weight:600;color:#42555c;">{escape(label)}</span> · ' + body
    return f'<p style="margin:6px 0 0;color:#495c64;font-size:15px;line-height:1.6;">{body}</p>'


def _ai_reason(ai):
    """Retain the original wording. Only the meaning of the grade can be added."""
    reason = ai['brief_reason']
    extra = ai.get('brief_context')
    text = reason + (f'（{extra}）' if extra else '')
    meaning = {3: '偏低', 5: '一般', 7: '偏高'}.get(ai.get('score'))
    if (ai['status'] == 'current' and meaning
            and not re.search('吸引力|买点|入场|划算|性价比|机会成本|便宜|昂贵|偏贵|抵消|相抵', reason)):
        stop = '' if text.endswith(('。', '！', '？', '）')) else '。'
        text += f'{stop}买入吸引力{meaning}。'
    return text


def score_line(score, groups=(), *, ai_score=None, notes=()):
    """Keep both score sources and their supporting facts under one asset heading."""
    symbol = (score or ai_score)['symbol']
    label = asset_label(symbol)
    name, mark, code = label.partition('（')
    heading = escape(name)
    if mark:
        heading += (f'<span style="display:inline-block;white-space:nowrap;font-weight:400;'
                    f'font-size:14px;color:#52656d;">{escape(mark + code)}</span>')
    parts = [f'<h3 style="margin:0 0 7px;font-size:18px;font-weight:600;line-height:1.4;">{heading}</h3>']

    def add_value(label, value, row):
        if row['status'] == 'current' and row.get('crossing'):
            crossing = '达到 6 分' if row['crossing'] == 'above' else '跌回 6 分以下'
            value += f' <span style="color:#61717b;font-size:13px;">· {crossing}</span>'
        parts.append(f'<p class="score-value" style="margin:2px 0;font-size:16px;'
                     f'line-height:1.5;font-variant-numeric:tabular-nums;">{label} {value}</p>')

    if score is not None:
        if score['status'] == 'current':
            add_value('量化评分', _score_amount(score, ai=False), score)
        else:
            value, reason = _research_gap(score, groups)
            add_value('量化评分', value, score)
            if reason:
                parts.append(_detail(reason, '缺分原因'))
    if ai_score is not None:
        status = ai_score['status']
        if status == 'current':
            value = _score_amount(ai_score, ai=True)
        else:
            value = {'missing': '尚未出分', 'insufficient': '依据不足',
                     'blocked': '本期暂不可用',
                     'not_captured': '当日未留下仪表盘快照',
                     'failed': '本期评估未完成'}.get(status, '待核验')
        add_value('AI评分', value, ai_score)
        if status == 'current' and _diverge(score, ai_score):
            parts.append(_detail(score['quant_basis'], '量化评分依据', keep_data_units=True))
        if status in {'current', 'insufficient'} and ai_score.get('brief_reason'):
            parts.append(_detail(_ai_reason(ai_score), 'AI评分理由', keep_data_units=True))
        if status in {'missing', 'blocked', 'unverified', 'failed'} and ai_score.get('input_limitation'):
            parts.append(_detail(ai_score['input_limitation'], '缺分原因'))
        if ai_score.get('macro_limitation'):
            parts.append(_detail(ai_score['macro_limitation'], '数据说明', keep_data_units=True))
    for note in dict.fromkeys(notes):
        if not any(escape(note) in part for part in parts):
            parts.append(_detail(note, keep_data_units=note.startswith('汇率参考')))
    return '<div class="score-asset">' + ''.join(parts) + '</div>'


def score_rows(scores, ai_scores, groups=(), *, data_context=(), gold_fx_quote=None):
    research = {s['symbol']: s for s in scores}
    ai = {s['symbol']: s for s in ai_scores}
    symbols = dict.fromkeys([*research, *ai])
    ordered = sorted(symbols, key=lambda s: bool(s in ai and title_candidate(ai[s])), reverse=True)
    rows = []
    shown = set()
    for symbol in ordered:
        notes = []
        if symbol == '518850' and gold_fx_quote is not None:
            from .gold_fx_brief import brief_quote_text
            notes.append('汇率参考 · ' + brief_quote_text(gold_fx_quote, compact=True))
        for note in data_context:
            if note.get('already_in_notice') or note['id'] in shown or symbol not in note.get('assets', ()):
                continue
            shown.add(note['id'])
            notes.append(note['summary'])
        rows.append(score_line(research.get(symbol), groups, ai_score=ai.get(symbol), notes=notes))
    body = _divider().join(rows)
    for note in data_context:
        if not note.get('already_in_notice') and note['id'] not in shown and escape(note['summary']) not in body:
            body += _p(note['summary'], muted=True)
    return body
