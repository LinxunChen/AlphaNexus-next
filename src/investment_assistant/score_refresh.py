"""Raw capture freshness is independent of the fixed R006 lag/carry formula."""

import copy
import hashlib
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
from pandas.tseries.holiday import USFederalHolidayCalendar

from .pipeline import digest
from .source_release import publication_wait


def input_freshness(snapshot: dict, target: str, *, now: datetime | None = None) -> dict:
    details = {}
    for key, item in snapshot["series"].items():
        rows = item["observations"]
        day = max((r["date"] for r in rows if r["value"] is not None), default=None)
        expected = target
        if key in {"DGS1MO", "DGS2", "DGS5", "T10YIE"}:
            start = (pd.Timestamp(target) - pd.Timedelta(days=14)).date().isoformat()
            holidays = USFederalHolidayCalendar().holidays(start, target)
            grid = pd.bdate_range(start, target).difference(holidays)
            expected = grid[-1].date().isoformat()
        value = next((r['value'] for r in reversed(rows) if r['date'] == day), None)
        details[key] = {"date": day, "value": value, "expected_date": expected, "current": day is not None and day >= expected}
        if now and item.get('release_evidence'):
            release = publication_wait(item, key, now, day)
            if release and not details[key]['current']:
                details[key].update(raw_market_current=False, publication_state='scheduled_wait', release_evidence=release)
    return {"status": "current" if all(i["current"] for i in details.values()) else "pending", "series": details}


def data_revision(snapshot: dict) -> str:
    """Capture timestamps must not turn identical data into another score."""
    if snapshot.get("symbol") == "518850" and "v18_origin_receipts" in snapshot:
        series = snapshot["series"]
        return digest({
            "kind": snapshot["kind"], "symbol": snapshot["symbol"],
            "prices": snapshot["prices"], "price_source": [snapshot["source"], snapshot["source_version"]],
            "cash": {key: series["cash"].get(key) for key in ("source", "source_version", "observations")},
            "macro": {key: series[key] for key in ("DFII10", "DFII10_chg60", "ECB_FIXED6_CHANGE")},
            "training_origins": snapshot["v18_origin_receipts"],
        })
    if snapshot.get('symbol')=='BRK-B':
        return digest(dict(symbol='BRK-B',kind=snapshot.get('kind'),prices=snapshot.get('prices'),
            financials=snapshot.get('series',{}).get('financials',{}).get('reports'),
            cash=snapshot.get('series',{}).get('cash',{}).get('observations')))
    return digest({"price_revision": snapshot.get("price_revision"), "prices": snapshot.get("prices"),
                   "kind": snapshot.get("kind", "current_capture"),
                   "series": {key: {field: item.get(field) for field in
                              ("object", "unit", "source", "source_version", "observations")}
                              for key, item in snapshot["series"].items()}})


def effective_revision(snapshot: dict, target: str, version: str) -> str | None:
    """Conservative causal prefix, before transformations or factor cancellation.

    Only the two known QQQM contracts declare this alignment convention. Keep
    every earlier raw observation (including nulls/provenance) and every price;
    discard only observations that cannot reach the FIRST lag stage by target.
    Inflation's second lag is deliberately not used to widen this exemption.
    Unknown models continue to require exact data_revision equality.
    """
    if snapshot.get('symbol') != 'QQQM' or snapshot.get('model_version') != version:
        return None
    from .market_clock import sessions
    from .qqqm_models import for_version
    try:
        model = for_version(version, strict=True)
    except ValueError:
        return None
    mapping = model.algorithm_definition()['mapping']
    if mapping['semantics'] not in {'r006-raw-nine-expression-v1', 'ewprice-macro4-synthesis-v1','rd-simple-ordinary-neutral-v1'}:
        return None
    if set(snapshot['series']) != model.REQUIRED_SERIES - {'adj_close'}:
        return None
    days = sessions((pd.Timestamp(target) - pd.Timedelta(days=30)).date().isoformat(), target)
    if not days or days[-1] != target:
        return None
    filtered = {}
    for key, item in snapshot['series'].items():
        lag = mapping['lag']['inflation_level' if key == 'T10YIE' else 'valuation_and_rates']
        if type(lag) is not int or lag < 1 or lag >= len(days):
            return None
        # searchsorted(raw_date, side='right') + lag - 1 <= target_index.
        # A strict boundary also retains weekend/holiday observations that can
        # enter the next exchange session; a previous-session cutoff would not.
        first_unadopted = days[-lag]
        filtered[key] = {**item, 'observations': [r for r in item['observations'] if r['date'] < first_unadopted]}
    return data_revision({**snapshot, 'series': filtered})


def reviewed_metadata_match(conn, explanation, old, fresh, version):
    """A reviewed finite list of legacy snapshots may gain method labels only."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_implementation_reviews'").fetchone():
        return False
    row = conn.execute('SELECT payload FROM model_implementation_reviews ORDER BY rowid DESC LIMIT 1').fetchone()
    if not row:
        return False
    from .source_admission import admit_model, review_contract_matches
    try:
        review = json.loads(row[0])
        if not review_contract_matches(review, explanation['symbol']):
            return False
        raw = Path(review['parity_path']).read_bytes()
        if hashlib.sha256(raw).hexdigest() != review['parity_sha256']:
            return False
        proof = json.loads(raw)
        activation = json.loads(conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()[0])
        if (review['activation_id'] != digest(activation) or proof.get('model_version') != version
                or proof.get('model_definition_id') != explanation.get('model_definition_id')):
            return False
        entry = proof.get('source_metadata_compatibility', {}).get(explanation['input_snapshot_id'])
        if not entry or digest(old) != explanation['input_snapshot_id']:
            return False
        admit_model(fresh)
        if any(old.get(k) != fresh.get(k) for k in ('source', 'source_version', 'symbol', 'market')):
            return False
        normalized = copy.deepcopy(old)
        for key, version_label in entry['series_versions'].items():
            if old['series'][key].get('source_version') is not None or fresh['series'][key].get('source_version') != version_label:
                return False
            normalized['series'][key]['source_version'] = version_label
        return data_revision(normalized) == entry['normalized_data_revision'] == data_revision(fresh)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def unchanged_score(conn, target: str, version: str, snapshot: dict) -> dict | None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_records'").fetchone():
        return None
    effective = effective_revision(snapshot, target, version)
    if effective is not None:
        from .qqqm_models import for_version
        definition = digest(for_version(version, strict=True).algorithm_definition())
        # Prefer the immutable original when a prior over-broad comparison has
        # already minted a harmless recomputation. Never delete that evidence.
        original = conn.execute("""SELECT r.payload,s.payload FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id
            WHERE r.symbol='QQQM' AND r.date=? AND r.model_version=? AND r.record_kind='original'
            ORDER BY r.rowid LIMIT 1""", (target, version)).fetchone()
        if original:
            explanation, old = map(json.loads, original)
            if explanation.get('model_definition_id') == definition and effective_revision(old, target, version) == effective:
                return explanation
    row = conn.execute("""SELECT r.payload,s.payload FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id
                          WHERE r.date=? AND r.model_version=? ORDER BY r.rowid DESC LIMIT 1""", (target, version)).fetchone()
    if row and data_revision(json.loads(row[1])) == data_revision(snapshot):
        return json.loads(row[0])
    original = conn.execute("""SELECT r.payload,s.payload FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id
        WHERE r.date=? AND r.model_version=? AND r.record_kind='original' ORDER BY r.rowid LIMIT 1""", (target, version)).fetchone()
    if original:
        explanation, old = map(json.loads, original)
        if version in ('159209-PCDD-RESEARCH-OBS-v1', '159209-PCDD-RESEARCH-OBS-v3') and old.get('symbol') == snapshot.get('symbol') == '159209':
            from .observation_models import model_for_version
            dividend_quality_model = model_for_version(version)
            from .dividend_index import DividendIndex
            from .source_admission import admit
            before, after = (s['series']['index_total'] for s in (old, snapshot))
            if (snapshot.get('input_scope') == 'score_only' and old.get('kind') == snapshot.get('kind') == 'current_capture'
                    and old.get('prefix_sha256') == snapshot.get('prefix_sha256') == dividend_quality_model.PREFIX_SHA256
                    and digest(old) == explanation.get('input_snapshot_id')
                    and explanation.get('model_definition_id') == digest(dividend_quality_model.definition())):
                # An original combined capture may include account prices and cash. Compare
                # every raw scoring series, including source identity and its entire history.
                keys = {'index_total', 'ppi', 'cd1y', 'cn1y'}
                if set(snapshot['series']) == keys and keys <= old['series'].keys():
                    old_signal = {key: old['series'][key] for key in keys}
                    if data_revision({'series': old_signal}) == data_revision({'series': snapshot['series']}):
                        return explanation
            if (before.get('source_version') == 'CSI-bootstrap+932315-r_cp;exact-overlap;v1'
                    and after.get('source_version') == DividendIndex.version
                    and digest(old) == explanation.get('input_snapshot_id')
                    and explanation.get('model_definition_id') == digest(dividend_quality_model.definition())):
                admit('model/159209/index_total', after)
                normalized = {**old, 'series': {**old['series'], 'index_total': {**before, 'source_version': after['source_version']}}}
                if data_revision(normalized) == data_revision(snapshot):
                    return explanation
        if reviewed_metadata_match(conn, explanation, old, snapshot, version):
            return explanation
    return None
