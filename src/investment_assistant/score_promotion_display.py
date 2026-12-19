"""Read-only projection of the version-bound promotion report for the asset page."""

import re
import sqlite3
from html import escape
from zoneinfo import ZoneInfo

from .score_promotion_report import STANDARD, deployed_report_id, latest_report, ledger_path

FIELDS = (("rank", "序准"), ("value", "值准"), ("distribution", "分布"),
          ("strategy", "调仓验算"), ("upgrade", "旧版改进"))
STATUS = {"passed": "通过", "failed": "未通过", "insufficient": "未通过", "unverified": "未通过",
          "not_applicable": "不适用"}
SOURCE_LABELS = (("index_backtest", "指数回测"), ("native_backtest", "标的自身回测"),
                 ("live_observation", "实盘观察（模拟账户）"))


def _present(saved):
    checks = {}
    for key, _ in FIELDS:
        # Timing clearance leaves all three absolute ratings on the asset page.
        item = saved.get("absolute_checks", {}).get(key, saved["checks"][key])
        if item["status"] not in STATUS or not isinstance(item["detail"], str) or not item["detail"].strip():
            raise ValueError("invalid report check")
        checks[key] = {"status": item["status"], "detail": item["detail"]}
    sources = {}
    for key, label in SOURCE_LABELS:
        entry = saved["sources"][key]
        sources[key] = ((entry.get("detail") or f"{label}已留存同版证据。")
                        if isinstance(entry, dict) else entry)
    if not all(isinstance(v, str) and v.strip() for v in sources.values()):
        raise ValueError("report evidence scope missing")
    approval = saved.get("approval")
    validation = saved.get("strategy_validation") or {}
    report = dict(report_id=saved["report_id"], as_of=saved["as_of"], decision=saved["decision"],
                  report_kind=saved["report_kind"], checks=checks, sources=sources,
                  strategy_validation={"status": validation.get("status", "unverified"),
                                       "detail": validation.get("detail") or "本报告未验证独立策略表现。"},
                  approved_at=approval["approved_at"] if approval else None)
    return report


def project(asset, primary, now, *, promotion_ledger=None):
    history = asset["score_history"]
    tracking = asset.get("tracking") or {}
    score = asset.get("score") or {}
    explanation = score.get("explanation") or {}
    version = history.get("model_version")
    definition = explanation.get("model_definition_id") or tracking.get("model_definition_id")
    dates = [point["date"] for point in history.get("points", []) if point.get("date")]
    if score.get("date"):
        dates.append(score["date"])
    through = max(dates, default=None)
    base = dict(standard_id=STANDARD, asset=asset["symbol"], model_version=version,
                model_definition_id=definition, curve_through=through, report=None)
    versions = {v for v in (version, score.get("model_version"), tracking.get("model_version"),
                            explanation.get("model_version")) if v}
    definitions = {v for v in (definition, tracking.get("model_definition_id")) if v}
    if not version or not definition or len(versions) != 1 or len(definitions) != 1:
        return dict(base, status="unverified", detail="当前评分、曲线与账户的模型身份尚未核对一致。")
    try:
        as_of = now.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
        pinned = (deployed_report_id(asset["symbol"], version, definition, tracking.get("tracking_id"),
                                     required=score.get("qualification") == "qualified-score")
                  if promotion_ledger is None else None)
        saved = latest_report(promotion_ledger or ledger_path(primary), asset["symbol"], version, definition,
                              as_of=as_of, known_at=None if promotion_ledger is not None else now, report_id=pinned)
        if pinned and (not saved or not saved.get("approval") or saved["report_kind"] != "formal_candidate"):
            raise ValueError("缺少当前版本的原始晋升审批")
        if saved is None:
            return dict(base, status="missing", detail="未找到本版已登记的晋升报告。")
        if (saved["model_version"] != version
                or saved["model_definition_id"] != definition or saved["asset"] != asset["symbol"]
                or saved["as_of"] > as_of or saved["decision"] not in {"eligible", "ineligible", "timing_eligible"}):
            raise ValueError("report identity differs")
        base["standard_id"] = saved["standard_id"]
        report = _present(saved)
        if pinned:
            try:
                latest = latest_report(ledger_path(primary), asset["symbol"], version, definition,
                                       as_of=as_of, known_at=now)
                if latest and latest["report_id"] != pinned:
                    base["current_review"] = _present(latest)
            except (KeyError, IndexError, TypeError, ValueError, OSError, sqlite3.Error):
                base["current_review"] = None
    except (KeyError, IndexError, TypeError, ValueError, OSError, sqlite3.Error):
        return dict(base, status="unverified", detail="本版报告的身份或证据未通过读取核验。")
    status = "archived" if base["standard_id"] != STANDARD or through and through > report["as_of"] else "current"
    return dict(base, status=status, report=report)


def approved_score(asset, version, definition):
    """Bind display language to the selected version and its approved formal report."""
    review = (asset.get("score_history") or {}).get("promotion_review") or {}
    report = review.get("report") or {}
    return bool(version and definition and (asset.get("score") or {}).get("qualification") == "qualified-score"
                and review.get("asset") == asset["symbol"]
                and (review.get("model_version"), review.get("model_definition_id")) == (version, definition)
                and report.get("decision") == "eligible" and report.get("report_kind") == "formal_candidate"
                and report.get("approved_at"))


def check_label(status, *, explain=False):
    if status in ("insufficient", "unverified"):
        reason = "样本不足" if status == "insufficient" else "待核验"
        return f"未通过（{reason}）" if explain else reason
    return STATUS[status]


def _brief(key, item):
    """Summarise only facts recorded in the selected report, never the newer chart."""
    text, status = item["detail"], item["status"]
    if key == "rank" and status == "passed":
        if match := re.search(r"高低收益差\s*([+−-]?[\d.]+)\s*个百分点", text):
            return f"高低组一年收益差 <b>{match[1]}</b> 个百分点"
    if key == "value" and status in ("passed", "failed"):
        if match := re.search(r"中档(?:收益)?偏差\s*([+−-]?[\d.]+)\s*个百分点(?:，允许范围为±([\d.]+))?", text):
            if status == "passed" or match[2]:
                limit = f'<span class="history-limit">（允许 ±{match[2]}）</span>' if match[2] else ""
                return f"中档偏差 <b>{match[1]}</b> 个百分点{limit}"
    if key == "distribution" and status == "passed":
        months = re.findall(r"天/(\d+)个月", text)
        if len(months) == 3:
            return f"三档均覆盖至少 <b>{min(map(int, months))} 个月</b>"
    if status == "insufficient":
        gaps = re.findall(r"([低中高])档(\d+)(?:天|笔)、(\d+)个月，缺(?:(\d+)(?:天|笔))?", text)
        if len(gaps) == 1 and key == "distribution" and gaps[0][0] == "高":
            _, days, months_seen, missing = gaps[0]
            if missing:
                if days == "0":
                    return "没有高于 <b>6 分</b> 的交易日"
                return f"仅 <b>{days} 天</b> 超过 6 分，至少需要 {int(days) + int(missing)} 天"
            return f"高分档仅覆盖 <b>{months_seen} 个月</b>"
        if gaps and key == "rank" and len({g[2] for g in gaps}) == 1 and not any(g[3] for g in gaps):
            groups = "、".join(g[0] for g in gaps)
            return f"{groups}排名组仅覆盖 <b>{gaps[0][2]} 个月</b>"
    first = re.split("[；。\n]", text, maxsplit=1)[0].strip()
    return escape(first if len(first) <= 27 else first[:26] + "…")


def _badge(item):
    return f'<b class="history-result {item["status"]}">{check_label(item["status"])}</b>'


def brief_assessment(projection):
    report = projection.get("current_review", projection["report"])
    if not report:
        return '<aside class="history-assessment">本版晋升报告待核验</aside>'
    label = "上次评估" if projection["status"] == "archived" else "本次评估"
    rows = []
    for key, name in FIELDS[:3]:
        item = report["checks"][key]
        rows.append(f'<article><h3>{name}{_badge(item)}</h3><p>{_brief(key, item)}</p></article>')
    return (f'<aside class="history-assessment"><header><h3>{label}</h3>'
            f'<time>{escape(report["as_of"])}</time></header>{"".join(rows)}</aside>')


def badges(projection):
    report = projection.get("current_review", projection["report"])
    if report is None:
        return '<span class="history-checks"><span class="history-check pending">本版晋升报告待核验</span></span>'
    items = []
    for key, name in FIELDS[:3]:
        item = report["checks"][key]
        label = check_label(item["status"])
        items.append(f'<span class="history-check" aria-label="{name}：{label}" '
                     f'title="{escape(item["detail"], quote=True)}"><span>{name}</span>{_badge(item)}</span>')
    as_of = escape(report["as_of"])
    dated = (f'<span class="history-rating-source">上次报告 {as_of}</span>'
             if projection["status"] == "archived" else '')
    return '<span class="history-checks">' + dated + ''.join(items) + '</span>'


def assessment(projection):
    report = projection.get("current_review", projection["report"])
    if "current_review" in projection and not report:
        return '<p class="history-scope">新版复核证据待核验，原上线验收保留。</p>'
    if report is None:
        return ('<div class="history-quality-heading"><h3>晋升报告</h3></div>'
                f'<p class="history-scope">{escape(projection["detail"])}</p>')
    rows = []
    for key, name in FIELDS:
        item = report["checks"][key]
        label = check_label(item["status"], explain=True)
        rows.append(f'<div data-promotion-check="{key}"><dt>{name}</dt>'
                    f'<dd><b>{label}</b> · {escape(item["detail"])}</dd></div>')
    if report["decision"] == "timing_eligible":
        decision = "仅时效切换 · 研究观察 · " + ("用户已批准" if report["approved_at"] else "待批准")
    elif report["decision"] == "ineligible":
        decision = "研究不满足晋升条件"
    elif report["approved_at"]:
        decision = "研究满足晋升条件 · 用户已批准"
    elif report["report_kind"] == "retrospective":
        decision = "在用版复核满足研究标准"
    else:
        decision = "研究满足晋升条件 · 尚待用户批准"
    if "current_review" in projection:
        decision = '最新复核 · ' + decision + ' · 原上线验收保留'
    elif projection["status"] == "archived":
        decision = '上次报告：' + decision
    return (f'<div class="history-quality-heading"><h3>晋升报告</h3><small>{decision} · '
            f'截至 <time>{escape(report["as_of"])}</time></small></div>'
            '<dl class="history-quality-reasons promotion-reasons">' + ''.join(rows[:3]) + '</dl>'
            '<details><summary>调仓验算、版本对比与证据来源</summary>'
            '<dl class="history-quality-reasons promotion-reasons">' + ''.join(rows[3:]) + '</dl>'
            f'<p class="history-scope"><b>独立策略效果</b> {escape(report["strategy_validation"]["detail"])}</p>'
            + sources_text(projection) + '</details>')


def sources_text(projection):
    report = projection.get("current_review", projection["report"])
    if report is None:
        return ""
    return "".join('<p class="history-scope"><b>' + label + '</b> ' + escape(report["sources"][key]) + '</p>'
                   for key, label in SOURCE_LABELS)
