"""Use-specific input qualification at the production boundary, separate from model quality."""
from __future__ import annotations

import copy
import math
from datetime import datetime

from .factor_catalog import eligible_fields, load_catalog
from .factor_production_inputs import ai_fields, assess_fields, quant_fields
from .pipeline import digest

VERSION = 'production-input-qualification-v1'
# New production decisions only. Existing original results retain their original evidence.
EFFECTIVE_FROM = datetime.fromisoformat('2026-12-09T10:30:00+08:00')


class InputQualificationError(ValueError):
    def __init__(self, proof):
        self.input_qualification = proof
        names = proof.get('invalid', []) + proof.get('unverified', []) + proof.get('missing_required', [])
        super().__init__(proof.get('receipt_error') or '评分输入用途资格未通过：' + '、'.join(names))


def active(now):
    return now >= EFFECTIVE_FROM


def quant_check(record, snapshot, now, *, replay_catalog=None):
    fields = quant_fields(record, snapshot)
    if replay_catalog is None:
        rules = eligible_fields(now, record['symbol'], '量化评分')
        catalog = load_catalog(now)
    else:
        from .factor_catalog import fields_in_version
        rules = fields_in_version(replay_catalog, now, record['symbol'], '量化评分')
        catalog = {"version": replay_catalog["id"]}
    failed, unknown = assess_fields(fields, rules, bool(catalog['version']))
    by_key = {(r['field'], r['source'], r['source_version']): r for r in rules}
    for field in fields:
        rule = by_key.get((field['field'], field['source'], field['source_version']))
        if rule and field['kind'] == 'computed' and (rule.get('model') not in (None, record['model_version'])
                     or rule.get('definition_id') not in (None, record.get('model_definition_id'))):
            failed.append(field['field'])
        if (type(field.get('value')) not in (int, float) or not math.isfinite(field['value'])
                or not field.get('observation_date') or field['observation_date'] > record['date']):
            failed.append(field['field'])
    if not fields:
        unknown.append('actual_fields')
    receipt = {}
    if any("availability_policy" in rule for rule in rules):
        from .feature_timing import check_quant_timing
        # A calculation finishing after freeze must not move the selection horizon.
        stamp = snapshot.get("collected_at") or snapshot.get("captured_at")
        frozen = datetime.fromisoformat(stamp) if stamp else now
        if frozen.utcoffset() is None or frozen > now:
            failed.append("frozen_at")
            frozen = now
        if record.get("symbol") == "QQQM" and record.get("model_version") == "QQQM-RD-CAL-v3":
            from .qqqm_latest_model import check_timing as check_quant_timing
        if record.get("symbol") == "BRK-B" and record.get("model_version") == "BRK-B-X-CAL-v3":
            from .brkb_disclosure_model import check_timing as check_quant_timing
        if record.get("symbol") == "518850" and any(
            f.get("source") == "us-treasury" and f["field"] in {"DFII10", "DFII10_chg60"} for f in fields
        ):
            from .gold_treasury_qualification import check_timing as check_quant_timing
        invalid, checks = check_quant_timing(fields,snapshot,rules,record["date"],frozen)
        receipt["decision_at"] = frozen.isoformat()
        failed.extend(invalid)
        receipt['feature_timing'] = checks
    if any(r.get('receipt_policy')=='a500-daily-v1' for r in rules):
        from .a500_forward_review import EVIDENCE_ERRORS, FIELDS, daily_input_receipt
        try:
            if {f['field'] for f in fields}!=FIELDS or record['model_version'] not in {
                    'A500-PB-CYCLE-OBS-v1','A500-PB-CYCLE-OBS-v2'}:
                raise ValueError('使用市净率的字段或模型不符')
            receipt['source_receipt'] = daily_input_receipt(record,snapshot,now)
        except EVIDENCE_ERRORS as exc:
            failed.extend(FIELDS)
            receipt['receipt_error'] = ('中证800市净率：' + str(exc) if type(exc) is ValueError
                                        else '中证800市净率：本次收件原件不完整，无法复算')
    replay = None
    if fields and not failed and not unknown:
        from .explanation import additive_explanation
        from .factor_production_inputs import recompute_quant
        candidate = record if 'score' in record else additive_explanation(record, record['factors'])
        try:
            replay = recompute_quant(candidate, snapshot)
            if not all(replay[k] for k in ('inputs_match', 'score_matches', 'factors_match')):
                failed.append('frozen_recompute')
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, ArithmeticError):
            unknown.append('frozen_recompute')
    return dict(version=VERSION, consumer='量化评分', catalog_version=catalog['version'],
                target=record['date'], model_version=record['model_version'], checked_at=now.isoformat(),
                snapshot_sha256=digest(snapshot), candidate=record, fields=fields, recomputed=replay,
                status='blocked' if failed or unknown else 'passed',
                invalid=sorted(set(failed)), unverified=sorted(set(unknown)), **receipt)


def require_quant(record, snapshot, now):
    if not active(now):
        return None
    proof = quant_check(record, snapshot, now)
    if proof['status'] != 'passed':
        raise InputQualificationError(proof)
    return proof


def qualify_ai(primary, snapshot, *, qualification_asof=None):
    """Keep only actual dashboard fields whose values match the independently verified L2 packet."""
    from . import gold_ai_dollar
    from .asset_catalog import ASSETS
    from .factor_ai_shadow import freeze_inputs
    from .market_notifications import score_deadline
    asset = next(a for a in ASSETS if a['symbol'] == snapshot['symbol'])
    deadline = score_deadline(asset['market'], snapshot['session'])
    cutoff = min(datetime.fromisoformat(snapshot['as_of']), deadline)
    kwargs = {'qualification_asof':qualification_asof} if qualification_asof else {}
    proof = freeze_inputs(primary, snapshot['symbol'], snapshot['session'], cutoff, **kwargs)
    verified = {f['id']: f for f in proof['packet']['fields']}
    result = copy.deepcopy(snapshot)
    from datetime import UTC
    result['as_of'] = cutoff.astimezone(UTC).isoformat()
    used, omitted = {}, dict(proof['omitted'])
    requirements = proof.get("requirements")
    # Percentile units belong to their own window, never the parent PB/PE card.
    for metric in result['metrics']:
        for slot in ('percentile', 'other_window'):
            if slot in metric:
                key = metric['key'] + '.display_p' + str(metric[slot]['years'])
                if key in verified and (not requirements or not metric[slot].get('unit')):
                    metric[slot]['unit'] = verified[key].get('unit')
    actual = {f['field']: f for f in ai_fields(result)}
    # The gold card uses a fixed method and stores its endpoints as window_start/date.
    # Validate the actual card before translating its window to the verified packet schema.
    for metric in result['metrics']:
        if metric['key'] == gold_ai_dollar.FIELD and gold_ai_dollar.FIELD in actual:
            try:
                gold_ai_dollar.validate_metric(metric, result['session'], cutoff)
            except (ValueError, TypeError, KeyError):
                actual.pop(gold_ai_dollar.FIELD)
                omitted[gold_ai_dollar.FIELD] = '美元指标原件或计算区间未通过核对'
            else:
                actual[gold_ai_dollar.FIELD]['window'] = {
                    'start': metric['window_start'], 'end': metric['date'],
                    'method': '60个境内交易日两端定盘对数变化',
                    'start_date': metric['window_start'], 'end_date': metric['date'],
                }
    compare_window = ('years', 'method', 'actual_start', 'start', 'end', 'samples', 'coverage_fraction')
    if requirements:
        compare_window += ('start_date', 'end_date', 'window_start', 'price_basis')
    for name, field in actual.items():
        expected = verified.get(name)
        aliases = {'percent': '%', 'times': '倍', 'CNY/份': 'CNY/share', 'USD/份': 'USD/share'}
        unit = aliases.get(field.get('unit'), field.get('unit'))
        expected_unit = aliases.get((expected or {}).get('unit') or '', (expected or {}).get('unit'))
        unit_matches = unit is None or unit == expected_unit
        if requirements and expected:
            if (field.get('subject') != expected['subject']
                    or name != 'quote.close' and field.get('status') not in ('current', 'available')):
                omitted[name] = '仪表盘主体或当期状态不符'
                continue
        if expected and unit_matches and all(field.get(k) == expected.get(k) for k in
                            ('value', 'source', 'source_version', 'observation_date', 'revision')) and (
                not expected.get('window') or all(
                    field.get('window', {}).get(k) == v for k, v in expected['window'].items()
                    if k in compare_window)):
            used[name] = expected
        else:
            omitted[name] = omitted.get(name) or '实际仪表盘值、来源修订或观察日与当时合格原件不符'
    required = {r['field'] for r in proof['input_rules'] if r['role'] == 'required'}
    missing = sorted(required - used.keys())
    if requirements:
        from .ai_evidence import select

        selection, missing = select(requirements, used, proof['evidence'], omitted)
        for name in verified.keys() - used.keys():
            omitted.setdefault(name, '仪表盘缺少对应字段')
    for key, field in [('close', 'quote.close'), ('change_percent', 'quote.change1'),
                       ('previous_change_percent', 'quote.previous_change_percent')]:
        if field not in used:
            result['quote'].pop(key, None)
    if 'previous_change_percent' not in result['quote']:
        result['quote'].pop('previous_change_date', None)
        result['quote'].pop('previous_change_source', None)
    if 'quote.close' in used:
        result['quote']['unit'] = used['quote.close'].get('unit')
    metrics = []
    for metric in result['metrics']:
        card = metric['key']
        value_field = card if card == gold_ai_dollar.FIELD else card + '.value'
        if card == gold_ai_dollar.FIELD and value_field not in used:
            metrics.append(gold_ai_dollar.metric(None))
            continue
        if value_field not in used:
            metric['value'] = None
            metric['status'] = 'missing'
        for slot in ('percentile', 'other_window'):
            if slot in metric and card + '.display_p' + str(metric[slot]['years']) not in used:
                metric.pop(slot)
        metric['changes'] = {k: v for k, v in metric.get('changes', {}).items() if card + '.change' + k in used}
        if not metric['changes']:
            metric.pop('changes')
        if card + '.trend60' not in used:
            metric.pop('trend', None)
            metric.pop('trend_missing_dates', None)
        if 'book_basis' in metric:
            metric['book_basis'] = {k: v for k, v in metric['book_basis'].items()
                                    if card + '.book:' + k in used}
            if not metric['book_basis']:
                metric.pop('book_basis')
        metrics.append(metric)
    result['metrics'] = metrics
    bound = dict(version=VERSION, consumer='AI评分', checked_at=cutoff.isoformat(),
                 catalog_version=proof['catalog_version'], input_contract=proof['input_contract'],
                 rules_sha256=proof['rules_sha256'], packet_sha256=proof['packet_sha256'],
                 evidence=proof['evidence'], used=sorted(used), omitted=omitted,
                 missing_required=missing, snapshot_sha256=digest(result),
                 status='passed' if proof['outcome'] == 'ready' and not missing else 'blocked')
    if requirements:
        bound["selection"] = selection
        if selection == "insufficient" and "fallback" in requirements:
            bound["missing_fallback"] = sorted(set(requirements["fallback"]) - used.keys())
    if "feature_timing" in proof:
        bound["feature_timing"] = {name:check for name,check in proof["feature_timing"].items() if name in used}
    return result, bound


def require_ai(primary, snapshot, metadata):
    saved = metadata.get('input_qualification')
    if not saved or saved.get('status') != 'passed' or saved.get('snapshot_sha256') != digest(snapshot):
        raise InputQualificationError(dict(status='blocked', unverified=['缺少绑定实际输入的用途资格证明']))
    projected, proof = qualify_ai(primary, snapshot)
    if proof.get("selection") == "fallback":
        from .ai_evidence import preparation_time

        if datetime.fromisoformat(proof["checked_at"]) < preparation_time(snapshot["market"], snapshot["session"]):
            raise InputQualificationError(dict(status="blocked", unverified=["尚未到备用证据启用时间"]))
    if (projected != snapshot or proof['status'] != 'passed'
            or saved.get("selection") != proof.get("selection")
            or saved.get("feature_timing") != proof.get("feature_timing")
            or any(saved.get(k) != proof[k] for k in
                   ('version', 'catalog_version', 'input_contract', 'rules_sha256', 'packet_sha256', 'used', 'evidence'))):
        raise InputQualificationError(dict(status='blocked', unverified=['调用前评分输入资格或原件绑定失效']))
    return proof
