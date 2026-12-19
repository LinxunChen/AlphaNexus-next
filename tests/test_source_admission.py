"""Formal writers fail closed even if an unqualified source returns valid numbers."""
import copy
import json
from datetime import UTC, datetime

import pytest

from investment_assistant import source_admission as gate
from investment_assistant.dashboard_store import update_dashboard
from investment_assistant.pipeline import collect
from investment_assistant.storage import connection, initialize, latest

NOW = datetime(2026, 10, 21, 0, tzinfo=UTC)


def payload(binding):
    return copy.deepcopy(gate.load_contract()[0]['bindings'][binding]['expected'])


@pytest.fixture
def policy(tmp_path, monkeypatch):
    path = tmp_path / 'policy.json'
    path.write_bytes(gate.CONTRACT_PATH.read_bytes())
    monkeypatch.setattr(gate, 'CONTRACT_PATH', path)
    return path


@pytest.mark.parametrize('fault', ['missing', 'json', 'empty', 'version', 'coverage', 'duplicate', 'method_missing'])
def test_unreadable_or_incomplete_policy_never_means_allow(policy, fault):
    value = json.loads(policy.read_text())
    if fault == 'missing':
        policy.unlink()
    elif fault == 'json':
        policy.write_text('{')
    elif fault == 'empty':
        policy.write_text('{}')
    elif fault == 'duplicate':
        policy.write_text('{"version":"one","version":"two"}')
    else:
        if fault == 'version':
            value['version'] = 'unreviewed'
        elif fault == 'coverage':
            value['bindings'].pop('dashboard/DFII10')
        else:
            value['bindings']['price/QQQM']['expected'].pop('source_version')
        policy.write_text(json.dumps(value))
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit('price/QQQM', {})


@pytest.mark.parametrize('field,value', [('source', 'yfinance_backup'), ('source_version', 'repair=true'),
                                      ('symbol', 'QQQ'), ('currency', 'CNY'), ('unit', 'points')])
def test_same_values_and_provider_approval_labels_cannot_override_contract(field, value):
    data = payload('price/QQQM')
    data.update(rows=[{'date': '2026-10-20', 'close': 100, 'adj_close': 100}],
                qualification='verified', fallback_ready=True, source_admission={'status': 'passed'})
    data[field] = value
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit('price/QQQM', data)


@pytest.mark.parametrize('status', ['shadow', 'revoked', 'verified_backup'])
def test_no_candidate_promotion_by_status_flag(policy, status):
    data = payload('price/QQQM')
    value = json.loads(policy.read_text())
    value['bindings']['price/QQQM']['status'] = status
    policy.write_text(json.dumps(value))
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit('price/QQQM', data)


@pytest.mark.parametrize('fault', ['policy', 'payload'])
def test_commit_rechecks_contract_and_exact_payload(policy, fault):
    data = payload('dashboard/DFII10')
    proof = gate.admit('dashboard/DFII10', data)
    if fault == 'policy':
        policy.write_text(policy.read_text() + '\n')
    else:
        data['observations'] = [{'date': '2026-10-20', 'value': 99}]
    with pytest.raises(gate.SourceAdmissionError):
        gate.recheck(proof, data)


def test_every_current_binding_is_exact_and_unknown_binding_is_rejected():
    rules, _ = gate.load_contract()
    for binding, rule in rules['bindings'].items():
        if rule['status'] != 'existing_primary':
            with pytest.raises(gate.SourceAdmissionError, match='未准入'):
                gate.admit(binding, rule['expected'])
        elif binding == 'dashboard/CFETS_USDCNY_1630':
            from investment_assistant.display_source_admission import admit
            with pytest.raises(gate.SourceAdmissionError, match='官方发布原件'):
                admit(binding, rule['expected'])
        elif binding.endswith('/tiingo'):
            with pytest.raises(gate.SourceAdmissionError, match='原始日线'):
                gate.admit(binding, rule['expected'])
        elif binding in {'model/159209/index_total', 'model/159209/session-tushare', 'model/159209/session-tencent'}:
            with pytest.raises(gate.SourceAdmissionError, match='回执'):
                gate.admit(binding, rule['expected'])
        else:
            assert gate.admit(binding, rule['expected'])['semantic_id']
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit('model/QQQM/DTWEXBGS', {'source': 'fred'})


def test_changed_adapter_cannot_reuse_unchanged_version_label(policy):
    data = payload('price/QQQM')
    value = json.loads(policy.read_text())
    rule = value['bindings']['price/QQQM']
    rule['implementation'][next(iter(rule['implementation']))] = '0' * 64
    policy.write_text(json.dumps(value))
    with pytest.raises(gate.SourceAdmissionError, match='来源计算实现变化'):
        gate.admit('price/QQQM', data)


def test_dropped_identity_field_is_a_broken_contract(policy):
    value = json.loads(policy.read_text())
    value['bindings']['price/QQQM']['expected'].pop('currency')
    policy.write_text(json.dumps(value))
    with pytest.raises(gate.SourceAdmissionError):
        gate.load_contract()


class Prices:
    name = 'yfinance'
    version = 'yfinance-0.2.66;auto_adjust=false;repair=false'
    symbol = 'QQQM'

    def __init__(self):
        self.calls = 0

    def fetch(self, start, end):
        self.calls += 1
        return [{'date': end, 'close': 100., 'adj_close': 99., 'dividend': 0., 'split': 0.}]


def test_price_writer_retains_old_publication_and_rejected_raw_response(tmp_path):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    source = Prices()
    assert collect(db, source, NOW, history_start='2026-10-20', pause=lambda _: None)['status'] == 'complete'
    with connection(db, readonly=True) as conn:
        old = latest(conn)
    source.name = 'unverified-backup'
    result = collect(db, source, NOW, history_start='2026-10-20', pause=lambda _: None)
    assert result['status'] == 'failed' and result['attempts'] == 1
    with connection(db, readonly=True) as conn:
        assert latest(conn) == old
        assert conn.execute('SELECT count(*) FROM raw_batches').fetchone()[0] == 2
        assert conn.execute('SELECT count(*) FROM publications').fetchone()[0] == 1


def test_writer_rejects_policy_changed_between_validation_and_commit(tmp_path, monkeypatch, policy):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    from investment_assistant import pipeline
    real = pipeline.admit

    def mutate(binding, data):
        proof = real(binding, data)
        policy.write_text(policy.read_text() + '\n')
        return proof

    monkeypatch.setattr(pipeline, 'admit', mutate)
    result = collect(db, Prices(), NOW, history_start='2026-10-20', pause=lambda _: None)
    assert result['status'] == 'failed'
    with connection(db, readonly=True) as conn:
        assert latest(conn) is None
        assert conn.execute('SELECT count(*) FROM observations').fetchone()[0] == 0


def test_price_transaction_rolls_back_if_policy_changes_during_row_inserts(tmp_path, monkeypatch, policy):
    from investment_assistant import pipeline

    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    real = pipeline.digest

    def mutate(value):
        if isinstance(value, dict) and set(value) == {'row', 'source', 'version'}:
            policy.write_text(policy.read_text() + '\n')
        return real(value)

    monkeypatch.setattr(pipeline, 'digest', mutate)
    assert collect(db, Prices(), NOW, history_start='2026-10-20', pause=lambda _: None)['status'] == 'failed'
    with connection(db, readonly=True) as conn:
        assert latest(conn) is None
        assert conn.execute('SELECT count(*) FROM observations').fetchone()[0] == 0


def test_display_refresh_cannot_publish_wrong_method_or_discard_last_good(tmp_path):
    from investment_assistant.asset_catalog import DATASETS

    class Source:
        datasets = {'DFII10': DATASETS['DFII10']}
        wrong = False

        def fetch(self, key, target):
            data = {**payload('dashboard/DFII10'), 'history_start': target,
                    'source_url': 'https://fred.stlouisfed.org/series/DFII10',
                    'definition_url': 'https://fred.stlouisfed.org/series/DFII10', 'terms': 'controlled fixture',
                    'collected_at': NOW.isoformat(), 'observations': [{'date': target, 'value': 2.}]}
            if self.wrong:
                data['source_version'] = 'nominal-rate-proxy'
            return data

    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    source = Source()
    assert update_dashboard(db, source, NOW, scheduled=False, pause=lambda _: None)['status'] == 'complete'
    source.wrong = True
    result = update_dashboard(db, source, NOW, scheduled=False, pause=lambda _: None)
    assert result['status'] == 'failed' and result['results']['DFII10']['attempts'] == 1
    with connection(db, readonly=True) as conn:
        assert conn.execute('SELECT count(*) FROM dashboard_publications').fetchone()[0] == 1


def test_cn_model_and_cash_use_separate_precise_contracts():
    data = {**payload('model-price/563020'), 'series': {'dy': payload('model/563020/dy')}}
    assert gate.admit_model(data)
    data['series']['dy']['source_version'] = 'dividend-ttm-equal-weight'
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit_model(data)
    with pytest.raises(gate.SourceAdmissionError):
        gate.recheck_all([])


@pytest.mark.parametrize('fault', ['source', 'cash', 'policy_during_write'])
def test_account_writer_keeps_accounts_and_inputs_when_source_is_rejected(tmp_path, monkeypatch, policy, fault):
    from test_tracking_product import TrackingSource, seed_at

    from investment_assistant import tracking
    from investment_assistant.product import read_records

    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    tracking.initialize_tracking(db, seed_at(), datetime(2026, 1, 31, 12, tzinfo=UTC))
    when = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    before = read_records(db)['tracking']

    class Source(TrackingSource):
        def fetch(self, start, end):
            data = super().fetch(start, end)
            if fault == 'source':
                data['source'] = 'unverified-backup'
            if fault == 'cash':
                data['dff']['object'] = 'DGS1MO'
            return data

    if fault == 'policy_during_write':
        real = tracking._input

        def mutate(*args):
            result = real(*args)
            policy.write_text(policy.read_text() + '\n')
            return result

        monkeypatch.setattr(tracking, '_input', mutate)
    result = tracking.advance_tracking(db, Source(when), when, clock=lambda: when)
    assert result['status'] == 'failed'
    after = read_records(db)['tracking']
    for key in ('accounts', 'inputs', 'executions'):
        assert after[key] == before[key]


@pytest.mark.parametrize('fault', ['source', 'policy_during_write'])
def test_original_score_cannot_bypass_gate_with_supplied_proofs(tmp_path, monkeypatch, policy, fault):
    from investment_assistant import scoring

    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    price = payload('price/QQQM')
    snap = {'kind': 'current_capture', 'symbol': 'QQQM', 'series': {}, 'prices': [],
            'price_identity': price, 'price_source': price['source'], 'price_source_version': price['source_version']}
    proofs = gate.admit_model(snap)
    if fault == 'source':
        snap['price_source'] = 'unverified-backup'
    else:
        import investment_assistant.score_notifications as notifications
        real = notifications.enqueue_score

        def mutate(*args):
            result = real(*args)
            policy.write_text(policy.read_text() + '\n')
            return result

        monkeypatch.setattr(notifications, 'enqueue_score', mutate)
    identity = {'symbol': 'QQQM', 'date': '2026-10-20', 'model_version': 'controlled-test',
                'record_kind': 'original', 'reference_contract': 'controlled-test'}
    factors = [{'id': 'x', 'label': '受控测试', 'subscore': 8., 'coefficient': .5, 'inputs': [], 'mapping': 'test'}]
    with pytest.raises(gate.SourceAdmissionError):
        scoring.save_score(db, identity, factors, snap, NOW, source_proofs=proofs, quality_checked=True)
    with connection(db, readonly=True) as conn:
        assert conn.execute('SELECT count(*) FROM score_records').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM score_snapshots').fetchone()[0] == 0


def test_intraday_open_cannot_hide_behind_admitted_daily_source():
    snap = {**payload('model-price/518850'), 'dff': payload('model/518850/cash'),
            'rows': [{'date': '2026-10-21', 'open': 1., 'close': None}]}
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit_tracking(snap)
    snap['opening_receipt'] = payload('opening/518850/tencent')
    assert gate.admit_tracking(snap)
    snap['opening_receipt']['source'] = 'unverified-quote+Tushare fund_div'
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit_tracking(snap)
