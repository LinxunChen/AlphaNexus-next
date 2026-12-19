"""One compact daily result per market, with operational evidence after scores."""

from html import escape
from zoneinfo import ZoneInfo

from .notification_presentation import _message, _p


def _groups(evidence):
    from .issue_explanations import build_groups

    groups = evidence.get('issue_groups')
    return groups if groups is not None else build_groups(evidence.get('incidents', []))


def _score_section(heading, session, body):
    return (
        '<div class="score-section" style="margin:0 0 16px;padding:16px;'
        'border:1px solid #dce5e7;border-radius:12px;background:#fff;">'
        '<h2 style="margin:0 0 14px;color:#1e3437;font-size:21px;font-weight:700;line-height:1.4;">'
        + escape(heading)
        + ' <span style="display:inline-block;margin-left:4px;white-space:nowrap;'
        'color:#52656d;font-size:14px;font-weight:400;">' + escape(session) + '</span></h2>'
        + body + '</div>'
    )


def market_notification_content(batches, now):
    from .data_reminder_content import correction_cards, notice_cards
    from .score_brief import MARKET_NAMES, _detail, brief_title, score_rows, title_candidate

    cards = correction_cards(batches[0].get('corrections', [])) if batches else []
    ordered = sorted(batches, key=lambda b: any(title_candidate(s) for s in b['evidence'].get('ai_scores', ())),
                     reverse=True)
    for batch in ordered:
        name = MARKET_NAMES[batch['market']]
        evidence = batch['evidence']
        scores = evidence.get('scores', [])
        ai_scores = evidence.get('ai_scores', [])
        groups = evidence.get('issue_groups') or []
        body = ''
        if evidence.get('roster_known') is False:
            body += _p('本期量化评分应覆盖的完整标的名单暂时无法核实。', muted=True)
        elif not scores and not ai_scores:
            body += _p('暂时无法核实本市场的评分。')
        elif any(row['status'] != 'current' for row in [*scores, *ai_scores]):
            counts = [f"{label} {sum(s['status'] == 'current' for s in side)}/{len(side)}"
                      for label, side in [('量化评分', scores), ('AI评分', ai_scores)] if side]
            body += _p('已出分　' + ' · '.join(counts), muted=True)
        body += score_rows(scores, ai_scores, groups, data_context=batch.get('data_context', ()),
                           gold_fx_quote=batch.get('gold_fx_quote') if batch['market'] == 'CN' else None)
        if restored := batch.get('score_recoveries'):
            body += _detail(''.join(n['summary'] for n in restored), '评分恢复')
        cards.append(_score_section(name + '评分', batch['session'], body))
    cards.extend(notice_cards([n for batch in batches for n in batch.get('data_notices', ())], daily=True))
    supplements: dict[tuple[str, str], list[dict]] = {}
    for batch in batches:
        for score in batch.get('late_scores', ()):
            section = '更正' if score.get('misreported') else '补分'
            key = (MARKET_NAMES[score['market']] + section, score['session'])
            supplements.setdefault(key, []).append(score)
    for (heading, session), rows in supplements.items():
        research = [s for s in rows if s.get('score_kind') != 'ai']
        ai = [s for s in rows if s.get('score_kind') == 'ai']
        cards.append(_score_section(heading, session, score_rows(research, ai)))
    footer = now.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M（北京时间）')
    return brief_title(batches), _message(cards, footer)


def exception_notification_content(evidences, now):
    from .data_reminder_content import content, user_actions
    return content(user_actions(evidences), now)
