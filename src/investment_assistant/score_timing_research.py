"""Recompute a timing-only report from native rows and content-addressed receipts."""

import gzip
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

from . import a500_pb_cycle_sources as supplier
from . import a500_pb_cycle_today_model as today
from . import score_promotion_metrics as metrics
from .factor_catalog import fingerprint
from .feature_timing import instant, resolve_features
from .frozen_inputs import ResearchInputs
from .market_clock import session_close_at, sessions
from .market_notifications import score_deadline
from .pipeline import digest
from .replay import replay_daily
from .score_promotion_report import CONTRACTS, STANDARD
from .score_promotion_research import strategy_execution, strategy_replay
from .score_release_workflow import check_ref, ref
from .score_timing_promotion import POLICY, RULE, check_definition, evaluate


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _read(item):
    return json.loads(check_ref(item).read_bytes())


def witnessed_pb(inputs):
    """Separate the archived day-of observations from the research revision series."""
    state = _read(inputs["state"])
    _require(
        digest(state["content"]) == state["sha256"] and state["content"]["seed_sha256"] == supplier.SEED_HASH,
        "中证800历史原件不完整",
    )
    base = {**supplier.frozen_pb(), **state["content"]["values"]}
    originals = []
    for original in inputs["originals"]:
        capture = _read(original["capture"])
        _require(digest(capture) == Path(original["capture"]["path"]).stem, "采集原件损坏")
        snap = capture["snapshot"]
        day = snap["requested_target"]
        pb = snap["series"]["market800_pb"]
        received = instant(pb["collected_at"])
        today.validate_snapshot(snap, day, instant(snap["collected_at"]))
        old, new = [m.calculate(snap, day)[0] for m in (today.prior, today)]
        raw = [
            r["pb.mcw"] for r in capture["market800_pb"]["rows"] if r["stockCode"] == "000906" and r["date"][:10] == day
        ]
        _require(
            raw == [new["inputs"][0]["value"]] and old["subscore"] == original["score"], "原分或当日市净率与原件不符"
        )
        originals.append(
            dict(
                day=day,
                received=received.isoformat(),
                opt=old["subscore"],
                exp=new["subscore"],
                end=old["reference"]["end"],
                in_shift=session_close_at(day, "CN") <= received <= score_deadline("CN", day),
            )
        )
    _require(any(r["in_shift"] for r in originals), "缺少同日实收原件")
    deliveries = []
    day = inputs["through"]
    grid = sessions(today.PB_START, day, "CN")
    archive = check_ref(inputs["journal"])
    with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as c:
        for h, body in c.execute("SELECT sha256,evidence FROM events WHERE target=? ORDER BY id", (day,)):
            event = json.loads(body)
            _require(digest(event) == h, "收件记录损坏")
            for call in event["calls"]:
                raw = gzip.decompress(
                    c.execute("SELECT body_gzip FROM objects WHERE sha256=?", (call["object_sha256"],)).fetchone()[0]
                )
                _require(
                    hashlib.sha256(raw).hexdigest() == call["object_sha256"] == call["decoded_body_sha256"],
                    "供应商原件损坏",
                )
                rows = json.loads(raw)["data"]
                values = supplier.parse_rows(rows, call["start_date"], day, set(grid))
                time = instant(call["received_at"])
                _require(
                    call["end_date"] == day
                    and session_close_at(day, "CN")
                    <= instant(call["requested_at"])
                    <= time
                    <= instant(inputs["freeze"]),
                    "回执超出研究冻结时点",
                )
                batch = [(dict(startDate=call["start_date"], endDate=day), rows, dict(call, original=raw))]
                reviews = [
                    supplier.compare_frozen(
                        grid, base, values, batch, {}, policy=supplier.LATEST_SCHEMA, scoring_model=m, latest_valid=True
                    )
                    for m in (today.prior, today)
                ]
                old, new = reviews
                _require(
                    new["window_end"] == day and new["points"] == 1260 and new["uses"]["market800_pb"] == values[day],
                    "当日采用窗口错误",
                )
                _require(not deliveries or time > instant(deliveries[-1]["at"]), "批次冲突或收件乱序")
                deliveries.append(
                    dict(
                        at=time.isoformat(),
                        eligible=time <= score_deadline("CN", day),
                        pb=values[day],
                        opt=old["uses"]["pb_cycle"],
                        exp=new["uses"]["pb_cycle"],
                        sha256=call["object_sha256"],
                    )
                )
                last = {**base, **new["appended"]}
    _require(any(x["eligible"] for x in deliveries), "没有收盘后截止前的真实当日收件")
    return last, dict(originals=originals, receipts=deliveries)


def paired_panel(plan):
    inputs = plan["inputs"]
    old = today.prior
    check_definition(old.definition(), today.definition())
    values, witness = witnessed_pb(inputs)
    _require(witness == _read(plan["witnesses"]), "同日原件复算不一致")
    firm = _read(plan["freeze"])
    _require(firm["frozen_at"] == inputs["freeze"], "研究冻结时点不一致")
    root = check_ref(plan["freeze"]).parents[3]
    for key in ("panel", "state", "journal"):
        p = check_ref(inputs[key])
        _require(firm["files"][str(p.relative_to(root))] == inputs[key]["sha256"], "研究冻结版本不一致")
    frame = pd.read_csv(check_ref(inputs["panel"]), float_precision="round_trip").rename(columns={"score": "opt"})
    _require(frame.date.iloc[0] == old.HISTORY_START and frame.date.iloc[-1] == plan["as_of"], "原生区间改变")
    calendar = sessions(today.PB_START, plan["as_of"], "CN")
    q = next(r for r in plan["rules"] if r["field"] == "market800_pb")
    points = []
    for day in calendar:
        value = values[day]
        _require(type(value) in (int, float) and value > 0 and math.isfinite(value), "原生窗口缺值")
        decision = day + "T18:00:00+08:00"
        row = dict(observation_date=day, value=value, first_available_at=decision, availability_basis="inferred")
        resolved = resolve_features(
            [q],
            {q["key"]: [row]},
            signal_session=day,
            decision_at=decision,
            mode="latest_revised",
            frozen_at=inputs["freeze"],
        )
        _require(not resolved["missing"] and resolved["selected"][q["key"]]["age"] == 0, "当日特征不可用")
        points.append(dict(date=day, value=resolved["selected"][q["key"]]["value"]))
    snap = dict(series={"market800_pb": {"observations": points}}, prices=[dict(date=d) for d in frame.date])
    for k, m in (("revised", old), ("exp", today)):
        frame[k] = m.raw_scores(m.frames(snap)).to_numpy()
    paired = pd.read_csv(check_ref(inputs["comparison"]), float_precision="round_trip")
    _require(frame[paired.columns].equals(paired) and len(frame) == len(paired), "完整研究面板与原生两版逐日重算不一致")
    return frame


def strategy(frame, market):
    dates = frame.date.to_numpy()
    periods = pd.DatetimeIndex(dates).to_period("M")
    signals = np.where(periods[1:] != periods[:-1])[0]
    valid = frame[["opt", "revised", "exp"]].notna().all(axis=1).to_numpy()[signals]
    skipped = dates[signals[~valid]].tolist()
    signals = signals[valid]
    start = signals[0] + 1
    p = frame.iloc[start:]
    execute = signals + 1 - start
    rules = {k: frame[k].to_numpy()[signals] for k in ("opt", "revised", "exp")}

    def flat(s):
        return np.full(len(execute), s)

    rules.update(fixed75=flat(5), full=flat(10))
    inputs = ResearchInputs(
        dates[start:],
        p.open.to_numpy(),
        p.close.to_numpy(),
        p.cash_factor.to_numpy(),
        dates[signals],
        execute,
        np.r_[execute[1:] - 1, len(p) - 1],
        np.empty(0),
        rules["exp"],
        market,
    )
    result = dict(start=dates[start], skipped=skipped)
    for fee in RULE["fees_bps"]:

        def run(values, hold=False, fee=fee):
            return replay_daily(inputs, values, friction=fee / 10000, buy_and_hold=hold)

        outputs = {k: run(v, k == "full") for k, v in rules.items()}
        target = outputs["exp"].daily_weight.mean()
        lo, hi = 0, 10
        for _ in range(30):
            mid = (lo + hi) / 2
            if run(flat(mid)).daily_weight.mean() < target:
                lo = mid
            else:
                hi = mid
        outputs["matched"] = run(flat(mid))
        result[str(fee)] = {
            k: dict(
                net=v.daily_nav[-1] - 1,
                cagr=v.cagr,
                dd=v.max_drawdown,
                weight=v.daily_weight.mean(),
                count=v.trade_count,
            )
            for k, v in outputs.items()
        }
    return result


def _verify_grants(plan):
    grants = plan["grants"]
    _require(
        grants["asset"] == today.SYMBOL and grants["use"] == "量化评分" and len(grants["fields"]) == 2,
        "时效切换用途或标的不符",
    )
    rules = {r["field"]: r for r in plan["rules"]}
    _require(set(rules) == {"market800_pb", "pb_cycle"} and len(plan["rules"]) == 2, "缺少市净率或计算特征")
    expected = []
    for field, source, version in (
        ("market800_pb", "lixinger", "cn/index/fundamental;pb.mcw;v1"),
        ("pb_cycle", "模型计算", today.VERSION),
    ):
        r = rules[field]
        p = r["availability_policy"]
        _require(
            (r["model"], r["definition_id"], r["source"], r["source_version"], r["asset"], r["use"])
            == (today.VERSION, digest(today.definition()), source, version, today.SYMBOL, "量化评分")
            and (r["lag_sessions"], r["carry_sessions"], r["window_sessions"], r["receipt_policy"])
            == (0, 0, 1260, "a500-daily-v1")
            and (
                p["join_method"],
                p["window"],
                p["lag_sessions"],
                p["max_staleness"],
                p["available_by"],
                p["role"],
                p["revision"],
                p["missing"],
            )
            == ("same_session", 1260, 0, 0, "19:30", "required", "latest_valid", "wait_then_block"),
            "候选规则与当日收件约束不符",
        )
        expected.append(
            dict(field=field, source=source, source_version=version, role="required", qualification_id=r["key"])
        )
    _require(
        expected == plan["factor_inputs"]
        and grants["fields"] == [dict(f, rule_sha256=fingerprint(rules[f["field"]])) for f in expected],
        "候选资格与冻结规则不一致",
    )
    return grants


def build_timing_report(path):
    from .score_promotion_research import quality_checks

    plan = json.loads(Path(path).read_bytes())
    grants = _verify_grants(plan)
    before = _read(plan["before"])
    frozen = before["baseline"][today.SYMBOL]
    old = today.prior
    _require((frozen["model"], frozen["definition"]) == (old.VERSION, digest(old.definition())), "基线身份错误")
    frame = paired_panel(plan)
    market = today.MARKET
    native = frame[["date", "open", "close", "cash_factor", "exp"]].rename(columns={"exp": "score"})
    _require(
        native.equals(pd.read_csv(check_ref(plan["native"]), float_precision="round_trip")),
        "候选原生文件与逐日复算不符",
    )
    prior = dict(zip(frame.date, frame.revised, strict=True))
    pair = metrics.evaluate_replacement(native, prior, market=market, mode="ranking", target="advantage")
    study = dict(rows=len(native), timing_only=dict(comparison=pair), strategy=strategy(frame, market))
    for k in ("revised", "exp"):
        quality = metrics.evaluate_daily_promotion(frame.assign(score=frame[k]), market=market)
        study[k] = dict(valid=int(frame[k].count()), quality=quality)
        _require(quality == frozen[k]["quality"], "绝对评价与原冻结复算不符")
    _require(pair == frozen["timing_only"]["comparison"], "新旧配对结果发生变化")
    checks = evaluate(study)
    account = strategy_replay(native, market, prior)
    if account["status"] != "passed":
        checks["strategy"] = dict(status=account["status"], detail=account["detail"])
    return dict(
        standard_id=STANDARD,
        upgrade_mode="timing",
        report_kind="formal_candidate",
        asset=today.SYMBOL,
        market=market,
        as_of=plan["as_of"],
        model_version=today.VERSION,
        model_definition_id=digest(today.definition()),
        prior_version=old.VERSION,
        prior_definition_id=digest(old.definition()),
        strategy_scope="score_only",
        strategy_validation=dict(status="unverified", detail="原仓位规则和资格不变，未申请独立策略晋升。"),
        timing_policy=dict(
            id=POLICY,
            rules=RULE,
            markdown=(CONTRACTS / (POLICY + ".md")).read_text(),
            stage=today.STAGE,
            scope="same_qualification_only",
            seen_before_registration=True,
            historical_availability="inferred",
            live_receipts_required=True,
        ),
        implementation={
            name: ref(Path(__file__).with_name(name))["sha256"]
            for name in [
                *today.CODE_DEPENDENCIES,
                "score_timing_promotion.py",
                "score_timing_research.py",
                "feature_timing.py",
                "score_promotion_metrics.py",
                "score_promotion_research.py",
                "replay.py",
                "a500_forward_review.py",
            ]
        },
        source_plan=ref(path),
        factor_qualification=grants,
        factor_inputs=plan["factor_inputs"],
        sources=dict(
            native_backtest=dict(**plan["native"], subject=today.SYMBOL, detail="原生逐日复算。历史发布时间为推定。"),
            index_backtest="没有用代理指数替代 ETF 的收益标签。",
            live_observation=dict(**plan["witnesses"], detail="原件受控复算。当日版尚未实际运行。"),
        ),
        checks=checks,
        absolute_checks=quality_checks(study["exp"]["quality"]),
        metrics=study["exp"]["quality"],
        prior_metrics=study["revised"]["quality"],
        replacement=pair,
        strategy_replay=account,
        strategy_execution=strategy_execution(market),
        cost_comparison=study["strategy"],
    )


def timing_summary(report):
    prior, current = report["prior_metrics"], report["metrics"]
    pair = report["replacement"]
    gain = (pair["differences"]["new"]["advantage"] - pair["differences"]["old"]["advantage"]) * 100
    worst = pair["stress"]["minima"]["gain"]["value"] * 100
    old, new = (abs(q["value"]["differences"]["middle_bias"]) * 100 for q in (prior, current))
    support = current["value"]["support"]["high"]
    peaks = [q["distribution"]["full"]["peak"]["n"] for q in (prior, current)]
    recent = [q["distribution"]["recent"]["peak"]["n"] for q in (prior, current)]
    raw = _read(report["sources"]["live_observation"])
    early = next(r for r in raw["receipts"] if r["eligible"])
    late = raw["receipts"][-1]
    lines = [
        f"base 与 opt 为 {report['prior_version']}，exp 为 {report['model_version']}。仅把中证800市净率的窗口从前两个交易日移至当天，仍用连续 1,260 个交易日。保留研究观察资格。",
        "",
        f"按 {POLICY} 复核。两版在 {pair['common_days']} 个交易日均可复算，共有 {pair['common_mature_days']} 个已满一年的买点。排序优势变化 {gain:+.3f} 个百分点，删月后的最小变化 {worst:+.3f} 个百分点。",
        "",
        "## 仍然存在的限制",
        "",
        f"中档偏差绝对值由 {old:.3f} 降至 {new:.3f} 个百分点，仍超出 3 个百分点。两版高档成熟样本只有 {support['days']} 天、{support['months']} 个月。"
        f"全期最密两分区间由 {peaks[0]} 天增至 {peaks[1]} 天，近期由 {recent[0]} 天变为 {recent[1]} 天。按原始市净率逐日滚动复算，没有补值或重复滞后。",
        "",
        *[
            f"- {name}　{report['absolute_checks'][k]['detail']}"
            for k, name in (("rank", "序准"), ("value", "值准"), ("distribution", "分布"))
        ],
        "",
        "## 同一份数据上的账户复算",
        "",
        "月末信号，下一交易日开盘成交，单边 5 基点。原账户和策略权限不变。",
        "",
        "| 对照 | 年化 | 最大回撤 | 平均仓位 |",
        "|---|---:|---:|---:|",
    ]
    for key, name in (
        ("revised", "opt 同版修订数据"),
        ("exp", "exp 当日"),
        ("full", "满仓"),
        ("fixed75", "固定 75%"),
        ("matched", "同平均仓位"),
    ):
        item = report["cost_comparison"]["5"][key]
        lines.append(f"| {name} | {item['cagr']:.3%} | {item['dd']:.3%} | {item['weight']:.3%} |")
    lines.extend(["", "## 实收与推定分开核验", ""])
    for item in raw["originals"]:
        lines.append(
            f"- {item['day']} 的原分 {item['opt']:.6f} 来自 {item['end']}，同一原件改取当天得到 {item['exp']:.6f}。"
        )
    lines.extend(
        [
            f"- {early['at'][:10]} 班次内第一份合格市净率为 {early['pb']:.6f}，当日版模拟 {early['exp']:.6f} 分。当天末次收件模拟 {late['exp']:.6f} 分，超过截止时间的版本不用于当次评分。",
            "",
            "原生日历研究以冻结的最新修订数据重算，历史可用时刻部分为推定。上述收件回放没有改动历史原分。规则修订前已看过这组对照，未另设独立留出期，结果只说明本样本内未见主要指标下降。线上必须收到当日原件，缺失时等到北京时间 19:30。",
            "",
        ]
    )
    return lines
