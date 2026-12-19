"""Static, single-column HTML for PushPlus; notification policy lives elsewhere."""

import re
from datetime import datetime
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
HIDDEN_STYLE = re.compile(r'(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|mso-hide\s*:\s*all)\s*(?:!\s*important\s*)?(?:;|$)', re.I)


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        concealed = (tag in {"script", "style", "head", "template"} or "hidden" in attrs
                     or (attrs.get("aria-hidden") or "").strip().lower() == "true"
                     or HIDDEN_STYLE.search(attrs.get("style") or ""))
        if tag not in VOID and (self.hidden or concealed):
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if tag in self.hidden:
            index = len(self.hidden) - 1 - self.hidden[::-1].index(tag)
            del self.hidden[index:]

    def handle_data(self, text):
        if not self.hidden:
            self.parts.append(text)


def visible_text(html):
    parser = _VisibleText()
    parser.feed(html)
    return " ".join(" ".join(parser.parts).split())


def contains_visible_text(text, fragment):
    return bool(fragment and " ".join(fragment.split()) in text)


def _p(text, *, muted=False):
    style = 'margin:0 0 8px;'
    if muted:
        style += 'color:#61717b;font-size:13px;'
    return f'<p style="{style}">{escape(str(text))}</p>'


def _heading(text):
    return f'<h2 style="margin:0 0 6px;font-size:21px;line-height:1.45;">{escape(str(text))}</h2>'


def _status(text, color):
    return f'<p style="margin:0 0 12px;color:{color};"><strong>{escape(text)}</strong></p>'


def _divider():
    return '<hr style="margin:18px 0;border:0;border-top:1px solid #e6ecef;">'


def _card(group, body):
    return ('<div style="margin:0 0 18px;padding:22px;background-color:#ffffff;'
            'border:1px solid #e6ecef;border-radius:12px;">'
            + _p(group, muted=True) + body + '</div>')


def _message(cards, footer):
    return ('<div style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\','
            '\'Microsoft YaHei\',sans-serif;font-size:15px;line-height:1.7;color:#26333a;">'
            + ''.join(cards) + _p(footer, muted=True) + '</div>')


def _time(value):
    return datetime.fromisoformat(value).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M（北京时间）')


def _number(value, boundary=None):
    rounded = round(value, 2)
    # Avoid displaying exactly 1/6 (or zero) when the trigger uses a value on
    # the other side of that boundary. Ordinary scores stay easy to scan.
    return f'{value:.8g}' if rounded != value and rounded in {0, boundary} else f'{value:.2f}'


def score_notification_content(event, now):
    change = event['change']
    direction = '量化评分上升' if change is not None and change > 0 else '量化评分下降' if change is not None and change < 0 else '量化评分提醒'
    title = f"AlphaNexus · {event['symbol']} · {direction}"
    body = _heading(f"{event['symbol']} · {direction}") + _p(f"本期交易日：{event['date']}", muted=True)
    body += ('<p style="margin:18px 0 4px;"><strong style="font-size:34px;line-height:1.2;">'
             + _number(event['score'], 6) + '</strong><span style="font-size:14px;color:#61717b;"> / 10 分</span></p>')
    if change is not None:
        movement = ('上升' if change > 0 else '下降') + f' {_number(abs(change), 1)} 分' if change else '持平'
        body += _status('较上次' + movement, '#21675f' if change >= 0 else '#aa453b')
        body += _p(f"上次有效量化评分：{_number(event['previous_score'], 6)} 分 · {event['previous_date']}；跨{event['sessions']}个交易日", muted=True)
    else:
        body += _p('暂无同模型的上次有效量化评分可比较。', muted=True)
    labels = {'score_change': '较上次有效量化评分变动超过 1 分', 'high_score': '本期量化评分达到 6 分'}
    body += _divider() + _p('提醒原因')
    body += ''.join(_p(labels[reason]) for reason in event['reasons'])
    body += _p(f"模型：{event['model_version']}", muted=True)
    link = 'http://127.0.0.1:8767/?' + urlencode({'asset': event['symbol']})
    body += f'<p style="margin:8px 0 0;"><a href="{escape(link, quote=True)}">查看量化评分与拆解（仅运行电脑可打开）</a></p>'
    return title, _message([_card('量化评分变化', body)], _time(now.isoformat()))


def quality_notification_content(report, summary):
    events = summary.get('events', [])
    counts = {state: sum(e['transition'] == state for e in events) for state in ('new', 'worsened', 'recovered')}
    normal = summary['status'] == 'normal' and not summary.get('incidents')
    headline = '数据检查已恢复正常' if normal and counts['recovered'] else '数据需要关注' if summary['status'] != 'normal' else '数据检查状态更新'
    title = 'AlphaNexus · ' + headline
    cards = []
    intro = _heading(headline) + _p(f"新增 {counts['new']} 项 · 加重 {counts['worsened']} 项 · 恢复 {counts['recovered']} 项", muted=True)
    labels = {'new': '新增问题', 'worsened': '问题加重', 'recovered': '已恢复'}
    # Group current issues before recoveries, keeping source-level merging and
    # the original event payload/identity untouched.
    ordered = [e for e in events if e['transition'] != 'recovered'] + [e for e in events if e['transition'] == 'recovered']
    for event in ordered:
        issue = event['incident']
        recovered = event['transition'] == 'recovered'
        body = _heading('、'.join(issue['assets']) + ' · ' + issue['source'] if issue['assets'] else issue['source'])
        label = labels[event['transition']]
        if not recovered and issue.get('admission_id'):
            label += ' · 暂停生成量化评分'
        elif not recovered and issue.get('category') == 'inspection':
            label += ' · 待复核'
        body += _status(label, '#21675f' if recovered else '#aa453b' if issue.get('admission_id') else '#8b5d22')
        body += _p(('原问题：' if recovered else '') + issue['summary'])
        if recovered:
            body += _p('本项问题已完成复核。', muted=True)
            if not normal:
                body += _p('其他待处理问题请查看本次检查报告。', muted=True)
        else:
            body += _p('历史问题，不影响今日更新' if issue['scope'] == 'history' else '影响今日更新或检查', muted=True)
            body += _p(issue['handling'], muted=True)
            body += _divider() + _p('处理建议') + _p(issue['human_action'])
        cards.append(_card('数据恢复' if recovered else '数据异常', body))
    link = 'http://127.0.0.1:8767/?' + urlencode({'tab': 'data', 'report': report['run_id']})
    detail = f'<p style="margin:0 0 8px;"><a href="{escape(link, quote=True)}">查看检查报告（仅运行电脑可打开）</a></p>'
    footer = _time(report['finished_at']) + ' · 报告 ' + report['run_id']
    return title, _message([intro, *cards, detail], footer)
