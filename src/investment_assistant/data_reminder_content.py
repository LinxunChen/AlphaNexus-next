"""Render only verified human actions and corrections to communicated results."""

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from .alert_policy import SCOPES, visible_groups
from .asset_labels import asset_label
from .notification_presentation import _message, _p
from .pipeline import digest
from .score_brief import SHORT_NAMES

BEIJING = ZoneInfo("Asia/Shanghai")


def source_notice_id(semantic_id, stage, recovered_fields=()):
    suffix = ":" + digest(sorted(recovered_fields)) if stage == "partial" else ""
    return f"source-notice-v1:{semantic_id}:{stage}{suffix}"


def packet_notices(evidences, *, urgent_only=False):
    """Identify what can actually be said to the user from each current packet."""
    result = {}
    for evidence in evidences:
        for fact in evidence.get("source_notices", ()):
            stage = fact.get("stage")
            if stage not in {"brief", "persistent", "action", "partial", "recovered"}:
                continue
            if urgent_only and stage not in {"persistent", "action"}:
                continue
            if not all(fact.get(k) for k in ("source", "scope", "generation", "first_seen", "title", "summary")):
                continue
            if stage == "action" and not fact.get("action"):
                continue
            semantic_id = digest(["source-event-v1", fact["source"], fact["scope"], fact["generation"]])
            key = source_notice_id(semantic_id, stage, fact.get("recovered_fields", ()))
            first_transition = next((t.get("at") for t in fact.get("transitions", ())
                                     if t.get("stage") == stage and t.get("at")), fact["first_seen"])
            result[key] = {**fact, "id": key, "semantic_id": semantic_id, "kind": "source",
                           "stage_first_seen": first_transition,
                           "market": evidence["market"], "body_excerpt": fact["summary"]}
    for item in user_actions(evidences):
        result[item["id"]] = item
    return list(result.values())


def user_actions(evidences):
    from .market_notification_presentation import _groups

    result = {}
    for evidence in evidences:
        for group in _groups(evidence):
            if group.get("status") == "recovered":
                continue
            item = group.get("incident")
            if item is None:
                projected = visible_groups([group], exception=True)
                item = projected[0].get("incident", {}) if projected else {}
            generation = item.get("action_generation") or item.get("first_seen")
            if item.get("visible") is False or not (
                item.get("action_id") and item.get("action") and generation
            ):
                continue
            key = digest(["user-action", item["action_id"], generation])
            if key not in result:
                result[key] = {**item, "id": key, "kind": "action", "action_generation": generation,
                               "market": evidence["market"], "body_excerpt": item["action"]}
            else:
                old = result[key]
                old["scopes"] = [
                    scope for scope in SCOPES if scope in old["scopes"] or scope in item["scopes"]
                ]
                if item["summary"] != old["summary"]:
                    old["summary"] += " " + item["summary"]
    return list(result.values())


def _window_context(group, market, summary):
    """The same missing observation can roll through several periods without becoming a new fault."""
    from .quality_dimensions import unavailable_window, window_endpoint_roles, window_gap_dates

    checks = group.get("checks") or ()
    if not checks or not all(unavailable_window(c) and window_gap_dates(c) for c in checks):
        return [], summary
    assets = sorted(group.get("assets") or ())
    dates = {day for c in checks for day in window_gap_dates(c)}
    omitted = sorted(day for day in dates if day not in summary)
    if omitted:
        summary += "另有缺值日期 " + "、".join(omitted) + "。"
    identities = set()
    for check in checks:
        roles = window_endpoint_roles(check)
        for day in window_gap_dates(check):
            for asset in assets:
                key = ["display-window-gap-v1", market, asset, group["source"], check["dataset"], day, check["field"]]
                if day in roles:
                    key.extend(["calendar_endpoints", roles[day]])
                identities.add(digest(key))
    return sorted(identities), summary


def brief_context(batch, reminders, *, unreported=None):
    """Daily evidence about interpreting this session, independently of reminder quota."""
    from .incident_facts import NAMES

    packet = batch["evidence"]
    session, market = batch["session"], batch["market"]
    result = []
    # Replace only the stock missing-score sentence. Preserve every other
    # impact, including a dashboard limitation or a separate user action.
    gap_reasons = {
        s['symbol']: s['brief_reason'] for s in packet.get('scores', ())
        if s.get('target') == session and s.get('status') in {'missing', 'blocked'} and s.get('brief_reason')
    }
    omitted_rank = next((row for row in packet.get('ai_scores', ()) if row.get('symbol') == 'BRK-B'
                         and row.get('date') == session and row.get('status') == 'current' and row.get('record_id')
                         and (row.get('factor_input') or {}).get('field') == 'brkb_pb.display_p10'
                         and row['factor_input'].get('status') == 'omitted'), None)
    rank_covered = False
    summaries = {n["summary"] for n in reminders if n.get("summary")}
    source_facts = [n for n in packet_notices([packet]) if n["kind"] == "source"]
    for n in source_facts:
        if n["stage"] == "recovered" or n["summary"] in summaries:
            continue
        summaries.add(n["summary"])
        key = digest(["brief-context", market, session, n["semantic_id"]])
        result.append({**n, "id": key, "kind": "context", "action": "", "body_excerpt": n["summary"]})
    for group in packet.get("issue_groups", ()):
        incident = group.get("incident") or {}
        summary = incident.get("summary")
        if (group.get("source_notice") or group.get("status") == "recovered" or not incident.get("visible")
                or (group.get("alert") or {}).get("delivery") not in {"digest", "push"} or not summary):
            continue
        for symbol in incident.get('score_assets', ()):
            if symbol in gap_reasons and summary == f'{NAMES.get(symbol, symbol)}的本期量化评分暂不可用。':
                summary = gap_reasons[symbol]
        if any(c.get('dataset') == 'brkb_pb' and c.get('field') == 'provider_percentile:10'
               and c.get('rule') == 'numeric_verification' and c.get('status') == 'action'
               and c.get('target') == session for c in group.get('checks', ())):
            from .incident_facts import incident_facts
            incident = incident_facts(group, brk_ten_year_omitted=bool(omitted_rank))
            summary = incident['summary']
            rank_covered = True
        gaps, summary = _window_context(group, market, summary)
        if summary in summaries and not gaps:
            continue
        identities = gaps or [digest(["brief-context", market, session, group["id"]])]
        ongoing = any(isinstance(c.get('actual'), dict) and c.get('rule') == 'ai_input_qualification'
                      and c['actual'].get('current_gap', {}).get('fields')
                      and not c['actual']['current_gap'].get('unverified') for c in group.get('checks', ()))
        if ongoing and not gaps:
            from .alert_policy import incident_anchor
            identities = [digest(['ai-qualification-context', market, incident_anchor(group)])]
        if (gaps or ongoing) and unreported is not None:
            identities = unreported(identities)
        if not identities:
            continue
        # Several check cells can explain one user-facing sentence. Each cell
        # gets its own durable proof only if the sentence actually makes it into HTML.
        covered = next((n for n in [*reminders, *result] if summary in n.get("summary", "")), None)
        for identity in identities:
            result.append({"id": identity, "kind": "context", "market": market, "incident_id": group["id"],
                           "datasets": group.get("datasets", []), "scopes": incident.get("scopes", []),
                           "assets": incident.get("assets") or group.get("assets", []),
                           "title": incident.get("title"), "summary": summary, "body_excerpt": summary,
                           **({"already_in_notice": covered["id"]} if gaps and covered else {})})
        summaries.add(summary)
    if omitted_rank and not rank_covered:
        from .incident_facts import date_label
        summary = '伯克希尔十年 PB 分位未采用。'
        quant = next((row for row in packet.get('scores', ()) if row.get('symbol') == 'BRK-B'
                      and row.get('date') == session and row.get('status') == 'current' and row.get('record_id')), None)
        if quant is not None:
            summary += f"{date_label(session)}量化评分 {quant['score']:.2f} 分仍有效。"
        if summary not in summaries:
            result.append({'id': digest(['brief-context', market, session, omitted_rank['record_id'], 'brkb_pb.display_p10']),
                           'kind': 'context', 'market': market, 'datasets': ['brkb_pb'], 'scopes': [],
                           'assets': ['BRK-B'], 'title': '伯克希尔十年 PB 分位未采用', 'summary': summary, 'body_excerpt': summary})
    return result


def impact_badges(scopes, *, pending=False):
    labels = [label for key, label in SCOPES.items() if key in scopes]
    text, background = "#88440d", "#fff0dc"
    if not labels and pending:
        labels, text, background = ["影响待核"], "#526268", "#eaf0f1"
    return " ".join(
        f'<span style="display:inline-block;color:{text};background:{background};'
        'padding:2px 8px;border-radius:5px;font-size:13px;">' + escape(label) + "</span>"
        for label in labels
    )


def _card(body):
    return (
        '<div style="padding:16px;margin:0 0 12px;background:#fff;border:1px solid #d9e2df;border-radius:10px;">'
        + body
        + "</div>"
    )


def correction_cards(corrections):
    cards = []
    for item in corrections:
        body = impact_badges(item.get("scopes", ["score"])) + _p(correction_heading(item))
        body += _p(correction_text(item))
        cards.append(_card(body))
    return cards


def correction_heading(item):
    name = asset_label(item["symbol"]).split("（")[0]
    return f"更正 · {item['target']} {name}"


def correction_text(item):
    score = f"{item['score']:.2f} 分"
    prefix = "如已看到此前简报，其中的 " if item.get("original_delivery") == "ambiguous" else "此前简报中的 "
    if 'ai_score' in item.get('scopes', ()):
        proof = item.get('proof') or {}
        label = '富途十年市净率分位' if proof.get('field') == 'brkb_pb.display_p10' else '富途市净率'
        return prefix + f"AI评分 {item['score']:.0f} 分的{label}输入核验失败，请停止参考该分数。"
    return prefix + score + " 已失效，请停止参考该分数。"


def rendered_notices(notices, body):
    """A frozen evidence ID alone never counts as telling the user."""
    from .notification_presentation import contains_visible_text, visible_text

    text = visible_text(body)
    rendered = []
    for n in notices:
        excerpt = correction_text(n) if n["kind"] == "correction" else n["body_excerpt"]
        fragments = [excerpt]
        if n["kind"] == "correction":
            fragments.append(f"{correction_heading(n)} {excerpt}")
        if n["kind"] == "source":
            fragments.append(n["title"])
        if n.get("action") and n["action"] != excerpt:
            fragments.append(n["action"])
        if all(contains_visible_text(text, fragment) for fragment in fragments):
            rendered.append({**n, "body_excerpt": excerpt, "body_fragments": fragments})
    return rendered


def notice_cards(notices, *, daily=False):
    cards = []
    for item in notices:
        if item["kind"] == "correction":
            cards.extend(correction_cards([item]))
            continue
        body = impact_badges(item.get("scopes") or (["dashboard"] if item["kind"] == "source" else []),
                             pending=item.get("pending", False))
        market = {"US": "美股", "CN": "A 股"}.get(item.get("market"))
        heading = (market + " · " if daily and market else "") + item["title"]
        body += _p(heading) + _p(item["summary"])
        if item.get("action"):
            body += _p(item["action"])
        if not daily and item.get("first_seen"):
            first = datetime.fromisoformat(item.get("stage_first_seen") or item["first_seen"]).astimezone(BEIJING)
            suffix = " 确认需人工处理" if item.get("stage") == "action" else " 首次发现"
            body += _p(first.strftime("%m 月 %d 日 %H:%M") + suffix, muted=True)
        cards.append(_card(body))
    return cards


def content(notices, now):
    corrections = [n for n in notices if n["kind"] == "correction"]
    if not notices:
        return None, ""
    if corrections:
        symbols = {n["symbol"] for n in corrections}
        who = (
            SHORT_NAMES.get(corrections[0]["symbol"], corrections[0]["symbol"])
            if len(symbols) == 1
            else f"{len(symbols)} 只标的"
        )
        kinds = {"AI评分" if "ai_score" in n.get("scopes", ()) else "量化评分" for n in corrections}
        title = who + ("、".join(sorted(kinds))) + "需更正"
    else:
        title = notices[0]["title"]
    return title, _message(notice_cards(notices), now.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M（北京时间）"))
