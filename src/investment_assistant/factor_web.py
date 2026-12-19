"""Read-only views of the registered catalogue and the most recently bound weekly evidence."""

import json
from collections import Counter
from datetime import date
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from .factor_catalog import DIRECTORY, LOCAL

LEVELS = ("L1", "L2", "L3")
LEVEL_NAMES = {"L1": "研究展示层", "L2": "评分层", "L3": "线上生产层"}
STATUS_NAMES = {
    "passed": "通过",
    "failed": "异常",
    "insufficient": "证据不足",
    "not_applicable": "有据不适用",
    "unchecked": "未检查",
}
BASE = Path(__file__).parent / "static"


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _page(title, contents):
    return (
        f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>'
        f'<link rel="stylesheet" href="/static/factor-library.css"></head><body><main>'
        f"{contents}</main></body></html>"
    ).encode()


def _link(url, text):
    return f'<a href="{escape(url, quote=True)}">{escape(str(text))}</a>'


def _review_url(**params):
    return "/factor-review?" + urlencode({k: v for k, v in params.items() if v})


def _summary(catalog):
    rows = []
    for level in LEVELS:
        items = catalog["levels"][level]
        counts = Counter(s for item in items for s in item["sources"] if "待核" not in s)
        kinds = Counter(catalog["taxonomy"]["assignments"][item["id"]][0] for item in items)
        topics = {t["id"]: t["label"] for t in catalog["taxonomy"]["topics"]}
        rows.append(
            {
                "level": level,
                "count": len(items),
                "name": LEVEL_NAMES[level],
                "topics": [topics[t] for t, _ in kinds.most_common(3)],
                "sources": [source for source, _ in counts.most_common(3)],
            }
        )
    return {"version": catalog["version"], "levels": rows}


def _catalog_uses(catalog):
    # A feature can share a display name with a different series or input version.
    def identity(item, variant):
        fields = ("field", "subject", "source", "version", "uses", "unit")
        return (tuple(item["assets"]), *(variant.get(k) for k in fields))

    admitted, linked = set(), set()
    for item in catalog["levels"]["L2"]:
        for variant in item["variants"]:
            key = identity(item, variant)
            if variant.get("historical_field_id"):
                # A newly admitted use can impose a tighter clock than its dated L3 record.
                linked.add((variant["historical_field_id"], key))
            else:
                admitted.add((key, variant.get("definition"), variant.get("clock")))
    result = {}
    for item in catalog["levels"]["L3"]:
        by_use: dict[str, bool] = {}
        for v in item["variants"]:
            use = v["uses"]
            key = identity(item, v)
            matches = (key, v.get("definition"), v.get("clock")) in admitted or (item["id"], key) in linked
            by_use[use] = by_use.get(use, True) and matches
        result[item["id"]] = by_use
    return result


def _field_reviews(catalog, now):
    """Bind display-only review notes to the exact L3 input that was assessed."""
    as_of = now.astimezone(LOCAL).date()
    for path in sorted(DIRECTORY.glob("production-gap-review-*.json"), reverse=True):
        try:
            review = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(review, dict) or review.get("catalog_version") != catalog["version"]:
                continue
            if date.fromisoformat(review.get("as_of") or "") > as_of or not isinstance(review.get("items"), list):
                continue
        except (OSError, TypeError, ValueError):
            continue
        identities = {
            (item["id"], asset, v["field"], v["version"], v["uses"])
            for item in catalog["levels"]["L3"]
            for asset in item["assets"]
            for v in item["variants"]
        }
        notes: dict[str, list] = {}
        required = ("id", "asset", "field", "source_version", "use", "disposition", "label", "reason", "condition")
        for row in review["items"]:
            if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k].strip() for k in required):
                continue
            key = (row["id"], row["asset"], row["field"], row["source_version"], row["use"])
            if key in identities and row["disposition"] in ("eligible", "pending", "retire"):
                note = {k: row[k] for k in required}
                notes.setdefault(row["id"], []).append({**note, "as_of": review["as_of"]})
        return notes
    return {}


def _e(value):
    return escape("" if value is None else str(value))


def _item_label(item):
    if item.get("consumer") and item.get("symbol"):
        return " · ".join(filter(None, [item["symbol"], item["consumer"], item.get("session")]))
    evidence = item.get("evidence", {})
    return item.get("name") or item.get("field") or evidence.get("field") or item["id"]


def _item_view(item):
    evidence = item.get("evidence", {})
    contents = [
        '<section class="panel block"><h2>' + _e(_item_label(item)) + "</h2>",
        "<p>" + _e(STATUS_NAMES.get(item["status"])) + " · " + _e(item["reason"]) + "</p>",
    ]
    if item.get("dimensions"):
        labels = {"accuracy": "值算得对", "timeliness": "到点拿得到", "reproducibility": "当时能还原"}
        meta = [item.get(k) for k in ("asset", "use", "source", "source_version")]
        contents.append('<p class="small">' + _e(" · ".join(str(x) for x in meta if x)) + "</p><dl>")
        for dimension, label in labels.items():
            state = item["dimensions"].get(dimension, "unchecked")
            contents.append("<dt>" + label + "</dt><dd>" + _e(STATUS_NAMES.get(state, state)) + "</dd>")
        contents.append("</dl>")
    if item.get("review_state"):
        contents.append("<p>升层审查　" + _e(item["review_state"]) + "</p>")
    if item.get("consumer"):
        outcomes = {
            "scored": "已出分",
            "blocked": "已阻断",
            "missing": "漏分",
            "pending": "等待",
            "insufficient_basis": "依据不足留空",
            "unavailable": "记录缺失",
        }
        values = [item.get("model_version"), outcomes.get(evidence.get("outcome"), evidence.get("outcome"))]
        if evidence.get("score") is not None:
            values.append(str(evidence["score"]) + " 分")
        contents.append('<p class="small">' + _e(" · ".join(str(v) for v in values if v is not None)) + "</p>")
        fields = evidence.get("fields_seen", [])
        if fields:
            contents.append(
                '<div class="tablewrap"><table><thead><tr><th>实取字段</th><th>读数</th><th>观察日期</th><th>来源</th><th>L2 资格</th></tr></thead><tbody>'
            )
            for f in fields:
                raw = f.get("value")
                value = f"{len(raw)} 个观察值" if isinstance(raw, list) else str(raw) if raw is not None else "缺失"
                role = {True: "已准入", False: "未准入", None: "待核"}.get(f.get("qualified"))
                cells = [f.get("field"), value, f.get("observation_date"), f.get("source"), role]
                contents.append("<tr>" + "".join("<td>" + _e(c) + "</td>" for c in cells) + "</tr>")
            contents.append("</tbody></table></div>")
        for key, label in [
            ("missing_required", "缺少必需项"),
            ("missing_optional", "未取选配项"),
            ("outside_field_contract", "计划外字段"),
        ]:
            if evidence.get(key):
                contents.append("<p>" + label + "　" + _e("、".join(evidence[key])) + "</p>")
    contents.extend(
        [
            '<details><summary>逐项核验依据</summary><pre class="review-evidence">',
            _e(json.dumps(item, ensure_ascii=False, indent=2)),
            "</pre></details></section>",
        ]
    )
    return "".join(contents)


def _weekly_findings(record):
    groups = record.get("headlines", {}).get("alerts", {})
    table = []
    for key, label in (("strong", "线上重点核查"), ("weak", "L2 备用项弱提醒"), ("impact_unconfirmed", "生产影响待核")):
        for issue in groups.get(key, []):
            dates = [v for v in issue["sessions"] if v]
            cells = [label, issue["asset"], issue["use"], issue["issue"], "、".join(dates), issue["count"]]
            table.append("<tr>" + "".join("<td>" + _e(v) + "</td>" for v in cells) + "</tr>")
    if not table:
        return ""
    return (
        '<section class="panel block"><h2>影响范围</h2><div class="tablewrap"><table><thead>'
        "<tr><th>处理级别</th><th>标的</th><th>用途</th><th>发现</th><th>日期</th><th>项数</th></tr>"
        "</thead><tbody>" + "".join(table) + "</tbody></table></div></section>"
    )


def _review(db, params):
    from .factor_weekly import list_factor_reviews, read_latest_factor_review

    level = params.get("level", [""])[0]
    item_id = params.get("item", [""])[0]
    status = params.get("status", [""])[0]
    pinned = params.get("run_id", [""])[0]
    if level and level not in LEVELS or status and status not in STATUS_NAMES:
        raise ValueError("invalid filter")
    record = read_latest_factor_review(db, detail=bool(level), run_id=pinned or None)
    title = "周二因子库巡检"
    head = '<div class="hero"><h1>' + title + "</h1>" + _link("/factor-library", "返回因子库") + "</div>"
    if not record:
        if pinned:
            return 404, _page(title, head + "<p>找不到这次归档的周检。</p>")
        return 200, _page(
            title,
            head + '<section class="panel block"><h3>尚无三层周检记录</h3>'
            '<p class="lead">完成首次周检后，这里显示实际覆盖、异常与逐字段证据。</p></section>',
        )
    run = str(record["run_id"])
    if pinned and pinned != run:
        return 409, _page(title, head + "<p>周报已更新，请从本周概览重新选择记录。</p>")
    coverage = record["coverage"]
    header = (
        '<section class="panel"><div class="block"><h2>'
        + _e(record["week"])
        + '</h2><p class="small">'
        + "核验至 "
        + _e(record["as_of"])
        + " · "
        + _e(
            {"complete": "检查已完成", "partial": "部分检查"}.get(
                record["execution_status"], record["execution_status"]
            )
        )
        + "</p></div>"
    )
    rows = []
    if proof := record.get("factor_supplement"):
        header += (
            '<p class="block">原深检未含三层。独立审阅已定向补查，实际执行时间 '
            + _e(proof["started_at"])
            + " 至 "
            + _e(proof["finished_at"])
            + "。</p>"
        )
    for lv in ("L3", "L2", "L1"):
        counts = coverage.get(lv, {})
        cells = [_link(_review_url(level=lv, run_id=run), lv + " " + LEVEL_NAMES[lv])]
        cells += [_e(counts[k]) if counts.get(k) is not None else "待核" for k in ("planned", "checked")]
        cells += [
            _link(_review_url(level=lv, status=s, run_id=run), str(counts[s])) if counts.get(s) is not None else "待核"
            for s in STATUS_NAMES
        ]
        cells.append(_e(counts.get("unexpected", "待核")))
        rows.append("<tr>" + "".join("<td>" + v + "</td>" for v in cells) + "</tr>")
    header += (
        '<div class="tablewrap"><table><thead><tr>'
        + "".join("<th>" + x + "</th>" for x in ["层级", "应查", "实查", *STATUS_NAMES.values(), "计划外"])
        + "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div></section>"
    )
    if not level:
        previous = list_factor_reviews(db)
        history = ""
        if len(previous) > 1:
            history = (
                '<details class="panel block"><summary>历次巡检</summary><ul>'
                + "".join(
                    "<li>" + _link(_review_url(run_id=r["run_id"]), r["week"] + " · " + str(r["started_at"])) + "</li>"
                    for r in previous
                )
                + "</ul></details>"
            )
        errors = "、".join(map(str, record.get("errors", {}).values()))
        missing = "<p>覆盖缺口　" + _e(errors) + "</p>" if errors else ""
        return 200, _page(title, head + header + missing + _weekly_findings(record) + history)
    if not record.get("items"):
        return 200, _page(title, head + header + "<p>本次未取得逐项证据，请查看部分周报的覆盖缺口。</p>")
    items = record["items"][level]
    if item_id:
        item = next((v for v in items if str(v.get("id") or v.get("key")) == item_id), None)
        if item is None:
            return 404, _page(title, head + "<p>找不到这份报告中的记录。</p>")
        return 200, _page(title, head + header + _item_view(item))
    if status:
        items = [i for i in items if i["status"] == status]
    page = max(1, int(params.get("page", ["1"])[0]))
    size = 25
    count = len(items)
    page = min(page, max(1, (count + size - 1) // size))
    rows = []
    for item in items[(page - 1) * size : page * size]:
        identity = str(item.get("id") or item.get("key"))
        label = _item_label(item)
        rows.append(
            "<tr><td>"
            + _link(_review_url(level=level, item=identity, run_id=run), label)
            + "</td><td>"
            + _e(STATUS_NAMES.get(item["status"], item["status"]))
            + "</td><td>"
            + _e(item.get("reason"))
            + "</td></tr>"
        )
    links = []
    for target, text in [(page - 1, "上一页"), (page + 1, "下一页")]:
        if target >= 1 and (target - 1) * size < count:
            links.append(_link(_review_url(level=level, status=status, run_id=run, page=target), text))
    details = (
        f'<section class="panel"><div class="block"><h2>{level} {LEVEL_NAMES[level]}</h2>'
        + f'<p class="small">{count:,} 项 · 第 {page} 页　'
        + "　".join(links)
        + "</p></div>"
        + "<table><thead><tr><th>核验项</th><th>结论</th><th>说明</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></section>"
    )
    return 200, _page(title, head + header + details)


def response(db, route, query, now):
    """Return an independent response; a bad catalogue cannot break a product/summary read."""
    if route == "/factor-review":
        status, body = _review(db, query)
        return status, body, "text/html"
    if route == "/factor-library":
        return 200, (BASE / "factor-library.html").read_bytes(), "text/html"
    from .factor_catalog import load_catalog, releases
    from .factor_daily_catalog import daily_catalog

    catalog = load_catalog(now)
    view = query.get("view", ["summary"])[0]
    scope = query.get("scope", ["daily"])[0]
    if scope not in ("daily", "baseline"):
        raise ValueError("invalid catalogue scope")
    if not catalog.get("version") and view in ("summary", "catalog"):
        return 200, _json({"version": None, "levels": catalog["levels"]}), "application/json"
    if not catalog.get("version"):
        return 409, b'{"error":"catalog_version_changed"}', "application/json"
    if scope == "baseline":
        catalog = load_catalog(releases()[0]["effective_from"])
    else:
        catalog = daily_catalog(db, now, catalog)
    context = {"scope": scope, "projection_id": catalog.get("projection_id", catalog["version"]),
               "production": catalog.get("production")}
    if view == "summary":
        data = _summary(catalog) | context
    elif view == "catalog":
        data = {
            k: v
            for k, v in catalog.items()
            if k
            in {
                "counts",
                "basis",
                "taxonomy",
                "market",
                "groups",
                "registry",
                "history",
                "links",
                "version",
                "effective_from",
            }
        }
        data["levels"] = {
            level: [{k: v for k, v in i.items() if k != "variants"} for i in items]
            for level, items in catalog["levels"].items()
        }
        data.update(context)
        data["qualified_uses"] = catalog["qualified_uses"] if scope == "daily" else _catalog_uses(catalog)
        data["qualification_states"] = catalog.get("qualification_states", {})
        data["field_reviews"] = {} if scope == "daily" else _field_reviews(catalog, now)
    elif view == "field":
        tier = query.get("tier", [""])[0]
        if tier not in LEVELS:
            raise ValueError("invalid tier")
        if query.get("version") != [catalog["version"]] or (
            scope == "daily" and query.get("projection") != [context["projection_id"]]
        ):
            return 409, b'{"error":"catalog_version_changed"}', "application/json"
        key = query.get("id", [""])[0]
        data = next((i for i in catalog["levels"][tier] if i["id"] == key), None)
        if data is None:
            return 404, b'{"error":"unknown_field"}', "application/json"
        if scope == "daily" and tier in {"L2","L3"}:
            from .feature_delivery import field_detail
            data = field_detail(db, data, now)
    else:
        raise ValueError("invalid view")
    return 200, _json(data), "application/json"
