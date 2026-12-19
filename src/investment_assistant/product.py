"""Public product and traceability reads; no pipeline calls or writes."""

import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .ai_observation_view import read_ai_observation
from .asset_catalog import ASSETS, DATASETS
from .daily_health import read_daily_health
from .dashboard_metrics import project_metric
from .dashboard_store import read_dashboard
from .futu_quote_fallback import apply_quote
from .market_clock import sessions, timing
from .quality_store import input_fingerprint, read_quality
from .runtime import read_runtime
from .score_usage import check_previous, input_usage
from .scoring import public_score, read_scores
from .source_issues import read_source_issues
from .storage import assert_symbol, connection, latest
from .technical import coverage, indicators
from .tracking import public_tracking, read_tracking
from .yahoo_cooldown import YahooCooldown


def _dashboard_clocks(now):
    clocks = {}
    for market in ("US", "CN"):
        try:
            clocks[market] = timing(now, market)
        except ValueError as exc:
            clocks[market] = {"market": market, "status": "unavailable", "reason": str(exc)}
        clocks[market]["read_at"] = now.isoformat()
    return clocks


def _dashboard_keys(symbol):
    return {key for key, contract in DATASETS.items() if symbol in contract['assets']}


def _visible_us_publications(conn, path, now, clock, saved, dashboard):
    if clock.get('status') == 'unavailable':
        return None
    from .us_dashboard import visible_publication
    saved = visible_publication(conn, 'QQQM', saved, clock, now)
    publications = dashboard['publications']
    if 'price:BRK-B' in publications:
        publications['price:BRK-B'] = visible_publication(conn, 'BRK-B', publications['price:BRK-B'], clock, now)
    if publications.get('brkb_pb'):
        from . import brk_close_evidence, brk_close_precision, factor_catalog
        from .factor_catalog_values import _bindings, _open, _publication
        try:
            release = factor_catalog._release(now)
            original = publications['brkb_pb']
            forward = brk_close_precision.active(release)
            later = any(original.get(k) and factor_catalog._timestamp(original[k]) > now
                        for k in ('published_at', 'collected_at'))
            if forward or later:
                # Load the signed publication visible at this read. A later revision
                # in read_dashboard must not supply a value to an earlier view.
                with closing(_open(path)) as source:
                    if release:
                        pb, _ = _publication(source, 'BRK-B', 'brkb_pb', now, _bindings(release))
                    else:
                        # Legacy dates precede the factor registry. They retain
                        # the original display rule and the data actually received then.
                        row = source.execute("""SELECT payload FROM dashboard_publications WHERE key='brkb_pb'
                            AND factor_instant(published_at)<=? ORDER BY factor_instant(published_at) DESC,id DESC LIMIT 1""",
                            (factor_catalog._timestamp(now).isoformat(timespec='microseconds'),)).fetchone()
                        pb = json.loads(row[0]) if row is not None else None
                        if pb and factor_catalog._timestamp(pb['collected_at']) > now:
                            pb = None
                publications['brkb_pb'] = pb
            if forward:
                pb = publications['brkb_pb']
                session = pb['target']
                price = brk_close_evidence.price_publication(path, session, now)
                verified = brk_close_precision.verify_registered(release, pb, price, session, now)
                earlier = brk_close_precision.earlier_window(path, pb, now, release)
                publications['brkb_pb'] = brk_close_precision.dated_window(release, verified, earlier, price, session, now)
        except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, sqlite3.Error):
            publications.pop('brkb_pb', None)
    return saved


def _latest_display_runs(conn, runs):
    latest = {run["key"]: run for run in runs}
    failed = [run["run_id"] for run in latest.values() if run["status"] == "failed"]
    if failed:
        placeholders = ",".join("?" for _ in failed)
        # Inspect only the last run per dataset, without loading the raw responses.
        rows = conn.execute(f"""SELECT d.key, CASE WHEN step.type='object'
              THEN json_extract(step.value,'$.source_failure.classification') END
            FROM dashboard_runs d, json_each(CASE WHEN json_valid(d.attempt_log)
              THEN CASE WHEN json_type(d.attempt_log)='array' THEN d.attempt_log END END) step
            WHERE d.run_id IN ({placeholders})""", failed)
        categories: dict = {}
        for key, category in rows:
            categories.setdefault(key, set()).add(category)
        for key, kinds in categories.items():
            if len(kinds) == 1 and None not in kinds:
                latest[key] = {**latest[key], "failure_classification": next(iter(kinds))}
    return latest


def read_blind_dashboard_asset(path: Path, now: datetime, symbol: str) -> dict[str, Any]:
    """Freeze the visible, independent dashboard in one read-only market-data transaction."""
    if now.tzinfo is None:
        raise ValueError("as_of must be timezone aware")
    identity = next((item for item in ASSETS if item['symbol'] == symbol), None)
    if identity is None:
        raise ValueError("unknown dashboard asset")
    clocks = _dashboard_clocks(now)
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, "QQQM")
        saved = latest(conn) if symbol == "QQQM" else None
        keys = _dashboard_keys(symbol)
        from .gold_fx_brief import KEY as gold_fx_key
        from .gold_fx_brief import visible_publication as visible_gold_fx
        dashboard = read_dashboard(conn, keys=keys)
        if symbol == '518850' and gold_fx_key in keys:
            dashboard['publications'][gold_fx_key] = visible_gold_fx(conn, now)
        saved = _visible_us_publications(conn, path, now, clocks['US'], saved, dashboard)
    runs = {run['key']: run for run in dashboard['runs']}
    return _project_asset_dashboard(identity, now, clocks, saved, dashboard, runs, path.parent)


def read_refresh_observation(path: Path, now: datetime, key: str) -> tuple[str, str | None]:
    """Project just the refreshed primary source with the same public date and freshness rules."""
    observation = read_refresh_basis(path, now, key)
    return observation["status"], observation["date"]


def read_refresh_basis(path: Path, now: datetime, key: str, *, run_id: str | None = None) -> dict:
    """Public source readings for refresh comparison, excluding fetch and run metadata."""
    clocks = _dashboard_clocks(now)
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, "QQQM")
        saved = latest(conn) if key == "price:QQQM" else None
        dashboard = read_dashboard(conn, keys=[key])
        from .gold_fx_brief import KEY as gold_fx_key
        from .gold_fx_brief import visible_publication as visible_gold_fx
        if key == gold_fx_key:
            dashboard['publications'][key] = visible_gold_fx(conn, now, run_id=run_id)
            dashboard['runs'] = [run for run in dashboard['runs']
                                 if (run_id is None or run['run_id'] == run_id)
                                 and datetime.fromisoformat(run.get('finished_at') or run['started_at']) <= now]
        saved = _visible_us_publications(conn, path, now, clocks['US'], saved, dashboard)
    runs = {run["key"]: run for run in dashboard["runs"]}
    if key.startswith("price:"):
        symbol = key.removeprefix("price:")
        identity = next(item for item in ASSETS if item["symbol"] == symbol)
        asset = _project_asset_dashboard(identity, now, clocks, saved, dashboard, runs, path.parent,
                                        include_quote_fallback=False)
        quote = asset.get("quote") or {}
        return {"status": asset["data_status"], "date": quote.get("date"), "value": quote.get("close"),
                "pending": asset["data_status"] == "stale",
                "readings": [quote.get("change_percent"),
                             [(m["key"], m.get("value"), m.get("status")) for m in asset["technical"]]]}
    contract = DATASETS[key]
    metric = project_metric(key, contract, dashboard["publications"].get(key), runs.get(key), clocks[contract["market"]])
    freshness = metric.get("freshness") or {}
    comparisons = {p: (c.get("value"), c.get("status"), c.get("start_date"), c.get("end_date"), c.get("missing_dates"))
                   for p, c in (metric.get("changes") or {}).items()}
    percentiles = {p: (v.get("value"), v.get("status"), v.get("method")) for p, v in metric["display_percentiles"].items()}
    return {"status": metric.get("freshness_status", metric["status"]), "date": metric["date"], "value": metric.get("value"),
            "pending": freshness.get("raw_market_current") is False,
            "readings": [(metric.get("change") or {}).get("value"),
                         comparisons, percentiles, metric.get("trend")]}


def _project_asset_dashboard(identity, now, clocks, saved, dashboard, display_runs, data_dir,
                             *, include_quote_fallback=True):
    asset: dict[str, Any] = {**identity, "market_timing": clocks[identity["market"]]}
    asset.update(
        quote=None,
        technical=[],
        coverage=None,
        revision=None,
        research_qualification="unverified",
        data_status="not_connected",
    )
    if asset["market_timing"].get("status") == "unavailable":
        asset.update(data_status="calendar_unavailable", dashboard=[], dashboard_status="degraded")
        return asset
    if identity["symbol"] == "QQQM":
        asset["technical"] = indicators([], "2020-10-13", symbol=asset["symbol"], market=asset["market"])
    if identity["symbol"] == "QQQM" and saved:
        cutoff = clocks["US"].get("closed_session", (now - timedelta(days=1)).date().isoformat())
        rows = [row for row in saved["rows"] if row["date"] <= cutoff]
        if rows:
            current = rows[-1]
            days = sessions(saved["history_start"], current["date"])
            previous = next((row for row in rows if len(days) >= 2 and row["date"] == days[-2]), None)
            asset["quote"] = {
                "close": current["close"],
                "date": current["date"],
                "unit": "USD/share",
                "change_percent": (current["adj_close"] / previous["adj_close"] - 1) * 100 if previous else None,
                "change_basis": "同来源前复权收盘价，较上一交易日；报价保留未复权收盘价",
                "source": saved["source"],
                "source_available_at": current.get("source_available_at"),
            }
        asset.update(
            technical=indicators(rows, saved["history_start"], symbol=asset["symbol"], market=asset["market"]),
            coverage=coverage(rows, saved["history_start"], rows[-1]["date"]) if rows else None,
            revision=saved["revision"],
            source=saved["source"],
            source_version=saved["source_version"],
            collected_at=saved["collected_at"],
            reconciled_at=saved["reconciled_at"],
            data_status=(
                "calendar_unavailable"
                if clocks["US"].get("status") == "unavailable"
                else "current"
                if rows and rows[-1]["date"] >= clocks["US"]["expected_session"]
                else "stale"
            ),
            price_provenance=({"adjustment": "Tiingo EOD；Close 用于报价，含分红与拆股的 adjClose 用于技术指标。",
                               "source_url": "https://www.tiingo.com/documentation/end-of-day"}
                              if saved["source"] == "tiingo" else {"adjustment": "Yahoo auto_adjust=False, repair=False；Close用于报价，Adj Close用于技术指标。",
                              "source_url": "https://finance.yahoo.com/quote/QQQM/history/"}),
        )
    if identity["symbol"] != "QQQM":
        price_key = "price:" + identity["symbol"]
        price = dashboard["publications"].get(price_key)
        asset["technical"] = indicators([], identity["history_start"], symbol=asset["symbol"], market=asset["market"])
        if price:
            market_clock = clocks[asset["market"]]
            rows = [row for row in price["rows"] if row["date"] <= market_clock.get("closed_session", now.date().isoformat())]
            if rows:
                current = rows[-1]
                days = sessions(price["history_start"], current["date"], asset["market"])
                previous = next((row for row in rows if len(days) >= 2 and row["date"] == days[-2]), None)
                asset.update(
                    quote={"close": current["close"], "date": current["date"], "unit": asset["currency"] + "/share",
                           "change_percent": (current["adj_close"] / previous["adj_close"] - 1) * 100 if previous else None,
                           "change_basis": "同来源前复权收盘价，较上一交易日；报价保留未复权收盘价", "source": price["source"],
                           "source_available_at": current.get("source_available_at")},
                    technical=indicators(rows, price["history_start"], symbol=asset["symbol"], market=asset["market"]),
                    coverage=coverage(rows, price["history_start"], current["date"], asset["market"]),
                    revision=price["revision"], source=price["source"], source_version=price["source_version"],
                    collected_at=price["collected_at"], reconciled_at=price.get("reconciled_at", price["collected_at"]),
                    price_provenance={key: price.get(key) for key in ("adjustment", "adjustment_base_date", "adjustment_base_factor", "identity_sources", "source_url", "terms")},
                    data_status="calendar_unavailable" if market_clock.get("status") == "unavailable" else "current" if current["date"] >= market_clock["expected_session"] else "stale",
                )
    if asset['market'] == 'US':
        from .us_dashboard import publication_clock
        publication = saved if asset['symbol'] == 'QQQM' else dashboard['publications'].get('price:' + asset['symbol'])
        asset['market_timing'] = publication_clock(asset['market_timing'], now, asset['symbol'], publication)
    asset["dashboard"] = [
        project_metric(key, contract, dashboard["publications"].get(key), display_runs.get(key),
                       asset['market_timing'] if contract['market'] == asset['market'] else clocks[contract['market']])
        for key, contract in DATASETS.items()
        if contract["kind"] == "series" and asset["symbol"] in contract["assets"]
    ]
    for metric in asset["technical"]:
        if metric["status"] == "available" and asset["data_status"] in {"stale", "calendar_unavailable"}:
            metric.update(status="stale", reason="保留上次有效行情计算；观察日期未改变")
    revision_check = (saved if identity['symbol'] == 'QQQM' else dashboard['publications'].get('price:' + identity['symbol'])) or {}
    if revision_check.get('revision_assessment', {}).get('blocked'):
        for metric in asset['technical']:
            if metric['status'] == 'available' or metric['status'] == 'no_completed_cycle':
                metric.update(status='unavailable', value=None, reason='来源复权修订尚未核验，暂停采用本次技术指标')
        asset['data_status'] = 'revision_blocked'
    asset["dashboard_status"] = "current" if asset["data_status"] == "current" and all(metric["status"] == "current" for metric in asset["dashboard"]) else "degraded"
    if include_quote_fallback:
        apply_quote(asset, now, data_dir)
    return asset


def read_product(path: Path, now: datetime, *, include_evidence: bool = True, include_overview: bool = True,
                 asset_symbol: str | None = None, tracking_friction: float | None = None,
                 include_ai: bool = False, promotion_ledger: Path | None = None) -> dict[str, Any]:
    if now.tzinfo is None:
        raise ValueError("as_of must be timezone aware")
    selected = next((a['symbol'] for a in ASSETS if a['symbol'] == asset_symbol), 'QQQM') if asset_symbol is not None else None
    needs_qqqm = selected in (None, 'QQQM')
    clocks = _dashboard_clocks(now)
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, "QQQM")
        saved = latest(conn) if needs_qqqm else None
        saved_scores = read_scores(conn, include_snapshots=False) if needs_qqqm else {'records': [], 'snapshots': [], 'attempts': []}
        if needs_qqqm:
            from .qqqm_models import active_activation
            activation = active_activation(conn, now)
            version = activation['model_version'] if activation else None
            if version:
                saved_scores = {**saved_scores,
                                'records': [r for r in saved_scores['records'] if r['model_version'] == version],
                                'attempts': [r for r in saved_scores['attempts']
                                             if r['payload'].get('model_version') == version
                                             or (r['payload'].get('model_version') is None
                                                 and r['attempted_at'] >= activation['activated_at'])]}
        if needs_qqqm and activation and activation.get('tracking_id'):
            from .offline_settlement import existing
            from .tracking_read import active_tracking
            child = existing(conn, activation["tracking_id"], now)
            if child and json.loads(child["payload"]).get("history_source") == "tiingo":
                saved_tracking = active_tracking(conn, child["id"], friction=tracking_friction, include_inputs=False)
            else:
                saved_tracking = active_tracking(conn, activation['tracking_id'], friction=tracking_friction,
                                                 include_inputs=False)
                if child:
                    current = active_tracking(conn, child["id"], friction=tracking_friction, include_inputs=False)
                    saved_tracking = {key: saved_tracking[key] + current[key] for key in saved_tracking}
        else:
            saved_tracking = read_tracking(conn, include_inputs=False, friction=tracking_friction) if needs_qqqm else {}
        keys = _dashboard_keys(selected) if selected else None
        dashboard = read_dashboard(conn, keys=keys)
        saved = _visible_us_publications(conn, path, now, clocks['US'], saved, dashboard)
        display_runs = _latest_display_runs(conn, dashboard["runs"])
        quality, runtime, recent_source_issues = {}, {}, []
        daily_health: dict[str, Any] = {'calendar': []}
        score_notifications = []
        if include_overview:
            quality = read_quality(conn, now, summary=not include_evidence)
            runtime = read_runtime(conn, now, include_payloads=include_evidence)
            recent_source_issues = read_source_issues(conn, now)
            daily_health = read_daily_health(conn, now, clocks, input_fingerprint(conn), quality, runtime)
            from .score_notifications import read_notifications
            score_notifications = read_notifications(conn)
            from .observation_models import registered_symbols
            from .x0599_runtime import model_path
            for symbol in registered_symbols(path):
                companion = model_path(path,symbol)
                if companion.exists():
                    with connection(companion, readonly=True) as model_conn:
                        score_notifications += read_notifications(model_conn)
            quality['score_notifications'] = score_notifications
            from .notification_store import read_status
            quality['market_notifications'] = read_status(path)
        last_run = conn.execute(
            "SELECT * FROM runs WHERE mode IN ('manual','scheduled') ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assets = []
    yahoo_state = YahooCooldown(path.parent / 'provider-state').status(now)
    for identity in ASSETS:
        if selected is not None and identity['symbol'] != selected:
            continue
        asset = _project_asset_dashboard(identity, now, clocks, saved, dashboard, display_runs, path.parent)
        if asset["data_status"] == "calendar_unavailable":
            reason = asset["market_timing"]["reason"]
            score = public_score({"records": [], "attempts": []}, identity["symbol"], "", now)
            score.update(status="unavailable", reason=reason)
            asset.update(score=score, score_status="unavailable", collection_status=None, source_cooldown=None,
                         tracking=dict(status="unavailable", scenarios=[], research_views=[]),
                         tracking_status="unavailable", model_input_qualification=dict(status="unavailable", reason=reason))
            assets.append(asset)
            continue
        if identity['symbol'] == '518850':
            from .gold_dollar_market import dashboard_ecb
            asset['ecb_dollar'] = dashboard_ecb(path, now)
        asset['collection_status'] = dict(last_run) if identity['symbol'] == 'QQQM' and last_run else display_runs.get('price:' + identity['symbol'])
        asset['source_cooldown'] = (yahoo_state if asset.get('source') == 'yfinance' else None)
        asset["score"] = public_score(
            saved_scores, asset["symbol"], asset["market_timing"].get("expected_session", now.date().isoformat()), now
        )
        observation = None
        score_db = path
        if identity["symbol"] in {"563020","518850","BRK-B","159361","159209"}:
            from .x0599_runtime import model_path, read_observation
            kwargs = {'expected_session': asset['market_timing'].get('expected_session')} if identity['market'] == 'US' else {}
            observation = read_observation(path, now, friction=tracking_friction, symbol=identity["symbol"], **kwargs)
            if identity["symbol"] == "518850":
                from .gold_score_detail import with_summaries
                observation = {**observation, "score": with_summaries(observation["score"])}
            asset["score"] = observation["score"]
            asset["model_monitor"] = observation
            score_db = model_path(path,identity["symbol"])
        score = asset["score"]
        if score.get('explanation'):
            from .score_admission import score_eligible
            with connection(score_db, readonly=True) as conn:
                eligible = score_eligible(conn, score['explanation'], now=now)
                check_previous(conn, score, now)
                if eligible and score.get("model_version") == "159209-PCDD-RESEARCH-OBS-v3":
                    row = conn.execute("SELECT json_extract(payload,'$.collection_freshness.ppi') "
                                       "FROM score_snapshots WHERE id=?",
                                       (score["explanation"]["input_snapshot_id"],)).fetchone()
                    proof = json.loads(row[0]) if row and row[0] else {}
                    score["input_usage"] = input_usage(score, {"collection_freshness": {"ppi": proof}})
                if score.get('status') == 'stale':
                    from .score_gap_evidence import pending_score_update
                    if gap := pending_score_update(path, conn, asset, now, original_eligible=eligible):
                        asset["score"] = score = {**score, "reviewed_gap": gap}
                if eligible and identity['symbol']=='563020':
                    from .yield_revision_review import read_effect
                    reviewed=read_effect(conn,score_db,score,now)
                    if reviewed:
                        score['yield_revision_review']=reviewed
            if not eligible:
                score.update(status='stale', reason=score.get('reason') or '当期暂停出分：相关输入质量尚未核验恢复；原始评分保留。')
        if score.get("value") is not None and score.get("model_version") in {"QQQM-R006-v1", "QQQM-EWPRICE-MACRO4-v1", "QQQM-RD-SIMPLE-NEUTRAL-v1", "QQQM-RD-CAL-v2", "QQQM-RD-CAL-v3"}:
            with connection(path, readonly=True) as conn:
                snapshot = conn.execute("SELECT json_extract(payload,'$.series.T10YIE') FROM score_snapshots WHERE id=?",
                                        (score["explanation"]["input_snapshot_id"],)).fetchone()
            score["input_usage"] = input_usage(score, {'series': {'T10YIE': json.loads(snapshot[0])}} if snapshot and snapshot[0] else {})
        asset["score_status"] = (
            "model_pending"
            if asset["score"].get("qualification") is None and asset["score"]["value"] is None
            else asset["score"]["status"]
        )
        asset["tracking"] = public_tracking(saved_tracking, now) if asset["symbol"] == "QQQM" else {"status": "not_started", "scenarios": [], "research_views": []}
        if observation is not None:
            asset["tracking"] = observation["tracking"]
        if asset["symbol"] == "QQQM" and asset["tracking"].get("history_source") == "tiingo":
            from .tracking_read import tiingo_proxy_view
            asset["tracking"]["research_views"] = tiingo_proxy_view(path.parent / "research" / "tiingo")
        strategy_track = asset["tracking"]
        if strategy_track.get("previous_strategy"):
            asset["tracking"] = strategy_track["previous_strategy"]
        if asset['symbol'] in {'QQQM', '563020','518850','BRK-B','159361','159209'} and score_db.exists():
            from .score_history import read_history
            with connection(score_db, readonly=True) as history_conn:
                asset['score_history'] = read_history(history_conn, asset['symbol'], now, asset['tracking'])
                from .score_display_reviews import reviewed_history
                asset['score_history'] = reviewed_history(history_conn, asset['score_history'], asset['tracking'], now)
        asset["tracking_status"] = asset["tracking"]["status"]
        if asset['tracking'].get('status') == 'active' and score_db.exists():
            from .score_effect_monitor import inspect as inspect_effects
            from .score_effects import read_effects
            with connection(score_db, readonly=True) as effect_conn:
                from .tracking_read import later_valuations
                supplements = later_valuations(effect_conn, asset['tracking'], now, tracking_friction)
                if supplements:
                    asset['tracking'] = {**asset['tracking'], 'later_valuations': supplements}
                effect_records = saved_scores['records'] if asset['symbol'] == 'QQQM' else read_scores(effect_conn, include_snapshots=False)['records']
                asset['score_effects'] = read_effects(effect_conn, asset['tracking'], effect_records, now)
                asset['score_effect_monitor'] = inspect_effects(effect_conn, asset['tracking'], effect_records, now,
                                                               projection=asset['score_effects'])
            from .score_evaluation_view import reviewed_effects
            asset['score_effects'] = reviewed_effects(asset['score_effects'], asset.get('score_history'), asset['tracking'])
        from .research_observation import enrich_asset
        enrich_asset(asset)
        from .research_score_view import apply_reference
        apply_reference(asset, path.parent / 'score-reference-views', now)
        if asset.get('score_history'):
            from .score_check_display import project
            from .score_promotion_display import approved_score
            from .score_promotion_display import project as project_promotion
            asset['score_history']['four_check_display'] = project(asset)
            asset['score_history']['promotion_review'] = project_promotion(asset, path, now, promotion_ledger=promotion_ledger)
            account = asset['tracking']
            if approved_score(asset, account.get('model_version'), account.get('model_definition_id')):
                account['limitations'] = ['历史回测按当时可取得的市场数据重建。', '调仓策略的独立效果随上线后的模拟账户积累。']
                if account.get('first_real_month_end') == 'unverified':
                    account['limitations'].append('首个自然月末的模拟成交待观察。')
        asset["model_input_qualification"] = {
            "status": "model_pending" if asset["score_status"] == "model_pending" else asset["score"]["status"],
            "date": asset["score"].get("date"),
            "reason": (asset["score"].get("reviewed_gap") or {}).get("summary") or asset["score"].get("reason"),
            "qualification": asset["score"].get("qualification"),
            "refresh": asset["score"].get("refresh"),
        }
        if include_ai:
            current = read_ai_observation(path, asset['symbol'], asset['market_timing'].get('expected_session'), as_of=now)
            if current['status'] != 'missing' or current['record'] is not None:
                asset['ai_observation'] = current
        if strategy_track.get("previous_strategy"):
            asset["tracking"] = {**strategy_track, "previous_strategy": asset["tracking"]}
        from .score_scope_views import attach_scope
        attach_scope(asset, path, now)
        assets.append(asset)
    if selected is not None:
        return {'contract_version': 'six-assets-display-v1', 'read_at': now.isoformat(),
                'assets': assets, 'timing': clocks, 'navigation_assets': list(ASSETS)}
    issues = []
    for market, clock in clocks.items():
        if clock.get("status") == "unavailable":
            issues.append({"impact": f"{market} 市场日历不可验证；该市场更新时点待核验", "reason": clock["reason"]})
    if last_run and last_run["status"] in ("failed", "interrupted"):
        issues.append({"impact": "QQQM 最近一次采集失败，保留上次结果及原日期", "reason": last_run["reason"]})
    primary = assets[0]
    if primary["data_status"] != "current":
        issues.append({"impact": "QQQM 行情与技术指标待更新", "reason": primary["data_status"]})
    if primary["coverage"] and not primary["coverage"]["complete"]:
        issues.append(
            {"impact": "QQQM 历史存在缺口，相关窗口暂停计算", "reason": primary["coverage"]["missing_sessions"]}
        )
    model_score = primary["score"]
    if saved_scores["attempts"] and model_score.get("status") != "current":
        issues.append({"impact": "QQQM 当期分数不可用；行情与独立指标继续展示", "reason": model_score.get("reason")})
    for asset in assets:
        name = asset.get("display_name", asset["symbol"])
        if asset["symbol"] != "QQQM" and asset["data_status"] != "current":
            issues.append({"symbol": asset["symbol"], "impact": f"{name} 报价与技术面等待有效行情；不影响QQQM评分", "reason": asset["data_status"]})
        for metric in asset["technical"]:
            if metric["status"] in {"incomplete_history", "incomplete_window", "insufficient_history"}:
                issues.append({"symbol": asset["symbol"], "key": metric["key"], "impact": f"{name} · {metric['label']} 暂停计算；其余完整窗口独立可用", "reason": metric["reason"]})
        for metric in asset["dashboard"]:
            reasons = []
            if metric["status"] != "current":
                reasons.append(metric["reason"] or metric["status"])
            selected = (metric.get("display_percentiles") or metric["percentiles"]).get(str(metric.get("percentile_years") or 5))
            if selected and selected["status"] != "available":
                reasons.append(selected["reason"])
            if metric["change"] and metric["change"]["status"] != "available":
                reasons.append(metric["change"]["reason"])
            if reasons:
                issues.append({"symbol": asset["symbol"], "key": metric["key"], "impact": f"{name} · {metric['label']} 的展示或历史比较受限；模型输入资格单独判断", "reason": "；".join(dict.fromkeys(reasons))})
    if include_overview:
        from .issue_explanations import read_groups
        from .overview import reconcile_reviewed_status
        daily_health['issue_groups'] = read_groups(path, now, daily_health, recent_source_issues, clocks=clocks)
        reconcile_reviewed_status(daily_health)
    overview = {
        "quality": quality,
        'score_notifications': score_notifications,
        "daily_health": daily_health,
        "model_monitors": [a["model_monitor"] for a in assets if a.get("model_monitor", {}).get("status") != "not_started" and "model_monitor" in a],
        "recent_source_issues": recent_source_issues,
        "issue_groups": daily_health.get('issue_groups', []),
        "update_calendar": daily_health["calendar"],
        "runtime": runtime,
        "issues": issues,
        "assets": assets,
        "timing": clocks,
        "last_run": dict(last_run) if last_run else None,
        "research": "展示可用性不代表研究或出分准入；历史 PIT 未验证",
    }
    return {
        "contract_version": "six-assets-display-v1",
        "daily_health": daily_health,
        "recent_source_issues": recent_source_issues,
        "update_calendar": daily_health["calendar"],
        "read_at": now.isoformat(),
        "assets": assets,
        "timing": clocks,
        "data_overview": overview,
        "health": {
            "status": "degraded" if issues else "ok",
            "qqqm_status": primary["data_status"],
            "revision": primary["revision"],
            "last_run": dict(last_run) if last_run else None,
            "scope": "六资产独立仪表盘；QQQM研究观察评分与连续模拟账户；展示资格和模型准入分别判断",
        },
    }


def read_asset_page(path: Path, now: datetime, symbol: str, *, friction='0', navigation_cache=None,
                    ai_day: str | None = None, evidence_scope='current') -> dict[str, Any]:
    try:
        cost = float(friction)
    except ValueError:
        cost = -1
    product = read_product(path, now, include_evidence=False, include_overview=False,
                           asset_symbol=symbol, tracking_friction=cost, include_ai=True)
    if evidence_scope != 'current':
        from .score_scope_views import attach_scope
        attach_scope(product['assets'][0], path, now, evidence_scope)
    if ai_day:
        asset = product['assets'][0]
        asset['ai_observation_history'] = read_ai_observation(
            path, asset['symbol'], asset['market_timing'].get('expected_session'), selected_date=ai_day, as_of=now)
    from .asset_navigation import read_navigation_assets
    with navigation_cache.scope() if navigation_cache else nullcontext():
        product['navigation_assets'] = read_navigation_assets(path, now, product['assets'][0], product['timing'])
    return product


def read_records(path: Path, symbol: str = "QQQM", *, reference=False) -> dict[str, Any]:
    if reference:
        from datetime import UTC, datetime

        from .research_score_view import read_reference
        view = read_reference(path.parent / 'score-reference-views', symbol, datetime.now(UTC))
        return view.get('records', view) if view else {'status':'unavailable','reason':'尚无研究展示快照'}
    archived_models = []
    if symbol in {"563020","518850","BRK-B","159361","159209"}:
        with connection(path, readonly=True) as registry:
            if registry.execute("SELECT 1 FROM sqlite_master WHERE name='observation_model_history'").fetchone():
                archived_models = [dict(r) for r in registry.execute("SELECT * FROM observation_model_history WHERE symbol=?", (symbol,))]
        from .x0599_runtime import model_path
        path = model_path(path,symbol)
        archived_models = [r for r in archived_models if r["path"] != str(path.resolve())]
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, symbol)
        publication = latest(conn)
        saved_scores = read_scores(conn)
        saved_tracking = read_tracking(conn)
        observations = [dict(row) for row in conn.execute("SELECT * FROM observations ORDER BY date,collected_at,id")]
        runs = [dict(row) for row in conn.execute("SELECT * FROM runs ORDER BY rowid")]
        raw = [dict(row) for row in conn.execute("SELECT * FROM raw_batches ORDER BY id")]
        dashboard = read_dashboard(conn, include_history=True) if symbol == "QQQM" else {}
    for row in raw:
        row["payload"] = json.loads(row["payload"])
    return {
        "archived_models": archived_models,
        "publication": publication,
        "observations": observations,
        "runs": runs,
        "raw_batches": raw,
        "scores": saved_scores,
        "tracking": saved_tracking,
        "dashboard": dashboard,
        "historical_visibility": "unknown; collected_at is not historical PIT proof",
    }
