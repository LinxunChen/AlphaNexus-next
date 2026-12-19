"""Read-only, version-bound problem explanations shared by Web and Push."""

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .asset_catalog import ASSETS, DATASETS
from .pipeline import digest
from .quality_dimensions import (
    inactive_check,
    incorporated_revision,
    unavailable_window,
    window_endpoint_label,
    window_endpoint_roles,
    window_gap_dates,
)
from .runtime_evidence import in_project
from .storage import connection

MARKETS = {a['symbol']: a['market'] for a in ASSETS}
KINDS = {'freshness': '数据更新未追上', 'collection': '采集未完成', 'compatibility': '来源或实现待核验',
         'inspection': '检查尚未完成', 'quality': '数据校验未通过', 'history': '历史数据待核对',
         'protection': '原始记录或账户保护', 'calculation': '量化评分计算未完成'}


def source_name(value):
    return {'yfinance': 'Yahoo行情', 'yahoo': 'Yahoo行情', 'yahoo-chart': 'Yahoo行情', 'lixinger': '理杏仁',
            'fred': 'FRED', 'tiingo-fx': 'Tiingo', 'futu': '富途', 'tushare': 'Tushare',
            '公共评分实现': '公共量化评分实现'}.get(value, value)


def dataset_name(key):
    fred_labels = {'DGS1MO': '1个月期美债利率', 'DGS2': '2年期美债利率', 'DGS5': '5年期美债利率'}
    if key in fred_labels:
        return fred_labels[key]
    if key.startswith('price:'):
        return key.split(':', 1)[1] + '复权行情'
    contract = DATASETS.get(key, {})
    if contract.get('label'):
        return (contract.get('subject_name', '') + ' · ' + contract['label']).strip(' ·')
    return key


def human_reason(value):
    from .notification_evidence import clean
    value = clean(value)
    if re.fullmatch(r'研究观察模型计算实现变化，须重新核验：[A-Za-z_][A-Za-z0-9_]*\.py', value):
        return '程序更新后的量化评分尚未完成核对，本期暂时停用。'
    for stamp in re.findall(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)', value):
        try:
            label = datetime.fromisoformat(stamp).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M（北京时间）')
            value = value.replace(stamp, label)
        except ValueError:
            pass
    if 'CSV source identity does not match declared series' in value:
        return '来源返回内容未通过身份校验；旧记录未留下具体系列或响应证据'
    failure = re.search(r'FRED\[([A-Z0-9]+)\] (non_data_html|csv_identity|invalid_data|network_failure|capture_failed)', value)
    if failure:
        labels = {'non_data_html': '返回了HTML页面，未返回数据', 'csv_identity': '返回数据的系列或列头不符',
                  'invalid_data': '返回数据未通过数值、日期或完整性核验', 'network_failure': '网络读取失败',
                  'capture_failed': '来源读取失败'}
        return dataset_name(failure[1]) + '：' + labels[failure[2]] + ('；故障明细未能写入，失败状态保留' if 'evidence_store_failed' in value else '；故障明细已留证')
    from .issue_grouping import failure_label, failure_signature
    signature = failure_signature({'reason': value})
    if signature and signature[0] in {'http', 'exception'}:
        return failure_label(signature)
    if 'current price batch unavailable' in value:
        return '本期必需行情未取得，量化评分尚未执行'
    if 'source returned a nonfinite or invalid number' in value:
        return '来源返回无效数值；该旧记录没有留下具体字段，不能进一步确定'
    return value


def _json(raw, default=None):
    return json.loads(raw) if raw else default


def _has(conn, table):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


@lru_cache(maxsize=256)
def _file_hash(path, mtime, size):
    return sha256(Path(path).read_bytes()).hexdigest()


def policy_version():
    """File contents, not mtimes, invalidate explanations and diagnosis caches."""
    root = Path(__file__).resolve().parents[2]
    files = {'config/source-admission.json', 'config/fred-interface-fallback.json',
             'src/investment_assistant/issue_explanations.py',
             'src/investment_assistant/issue_grouping.py', 'src/investment_assistant/quality_dimensions.py',
             'src/investment_assistant/incident_facts.py','src/investment_assistant/incident_history.py',
             'config/history-dispositions.json', 'src/investment_assistant/history_dispositions.py',
             'src/investment_assistant/a500_forward_review.py',
             'src/investment_assistant/source_notices.py', 'src/investment_assistant/source_notice_releases.py',
             'src/investment_assistant/alert_policy.py', 'src/investment_assistant/source_errors.py',
             'src/investment_assistant/asset_catalog.py', 'src/investment_assistant/source_release.py',
             'src/investment_assistant/source_admission.py', 'src/investment_assistant/fred_api.py'}
    try:
        policy = json.loads((root / 'config/source-admission.json').read_text())
        files.update('src/investment_assistant/' + ref.split(':', 1)[0]
                     for rule in policy['bindings'].values() for ref in rule['implementation'])
    except (OSError, ValueError, KeyError, TypeError):
        pass  # Missing/invalid contract contents still enter the version below.
    try:
        policy = json.loads((root / 'config/fred-interface-fallback.json').read_text())
        files.update(p for series in policy['series'].values() for p in series['evidence'])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    values = []
    for name in sorted(files):
        path = (root / name).resolve()
        if not in_project(path, root) or not path.is_file():
            values.append((name, 'missing'))
        else:
            stat = path.stat()
            values.append((name, _file_hash(str(path), stat.st_mtime_ns, stat.st_size)))
    return digest(values)


def read_models(primary, now):
    from .notification_store import model_routes

    models = {}
    try:
        bindings = json.loads((Path(__file__).resolve().parents[2] / 'config/source-admission.json').read_text())['bindings']
    except (OSError, ValueError, KeyError, TypeError):
        bindings = {}
    for symbol, path in model_routes(primary).items():
        try:
            with connection(path, readonly=True) as conn:
                table = 'qqqm_model_activation' if symbol == 'QQQM' else 'model_activation'
                active = conn.execute(f'SELECT payload FROM {table} WHERE activated_at<=? ORDER BY rowid DESC LIMIT 1',
                                      (now.isoformat(),)).fetchone() if _has(conn, table) else None
                activation = _json(active[0], {}) if active else {}
                version = activation.get('model_version')
                record = conn.execute("""SELECT model_version,json_extract(payload,'$.factors') factors,
                    json_extract(payload,'$.record_id') record_id,json_extract(payload,'$.model_definition_id') definition,date FROM score_records
                    WHERE symbol=? AND observed_at<=? AND record_kind='original' AND (? IS NULL OR model_version=?)
                    ORDER BY date DESC,rowid DESC LIMIT 1""",
                                      (symbol, now.isoformat(), version, version)).fetchone() if _has(conn, 'score_records') else None
                version = version or (record['model_version'] if record else None)
                if not version:
                    continue
                if symbol == 'QQQM':
                    from .qqqm_models import for_version
                    model = for_version(version, strict=True)
                    mapping = model.MAPPING
                    carry = mapping['lag']['carry_sessions']
                    lag = mapping.get('valuation_macro_lag', mapping['lag'].get('valuation_and_rates'))
                else:
                    from .observation_models import model_for_version
                    model = model_for_version(version)
                    definition = model.definition()
                    mapping = definition['mapping']
                    if isinstance(mapping, str):
                        lag, carry = definition['lag_sessions'], definition['carry_sessions']
                    else:
                        lag = mapping.get('valuation_macro_lag', mapping.get('lag', {}).get('valuation_and_rates'))
                        carry = mapping.get('carry', mapping.get('cash_carry', 5))
                dependencies: dict[str, Any] = {}
                for factor in _json(record['factors'], []) if record else []:
                    for item in factor.get('inputs', []):
                        key = item.get('series_id', '')
                        if key in {'adj_close', 'close', 'price'}:
                            key = 'price:' + symbol
                        if key == 'T10YIE_change20':
                            key = 'T10YIE'
                        dep = dependencies.setdefault(key, {'features': [], 'dimension': factor.get('presentation_group') or
                                                           ('价格信号' if key.startswith('price:') else '估值与宏观'),
                                                           'lag': item.get('lag_sessions', 0 if key.startswith('price:') else None),
                                                           'carry_limit': 0 if key.startswith('price:') else carry})
                        dep['features'] = list(dict.fromkeys([*dep['features'], factor['label']]))
                        dep.setdefault('feature_ids', []).append(factor['id'])
                        dep.setdefault('usage', []).append({k: item.get(k) for k in
                                                           ('observation_date', 'adopted_session', 'lag_sessions', 'carry_sessions')})
                # A newly activated model may have no score yet. Its registered
                # dependencies remain authoritative; no old-version factors leak in.
                keys = ({'price:' + symbol} | set(getattr(model, 'REQUIRED_SERIES', set())) - {'adj_close'}
                        if symbol == 'QQQM' else
                        {'price:' + symbol} | set(getattr(model, 'SCORING_DEPENDENCIES', set(model.DEPENDENCIES) - {'cash'})) - {'price'})
                for key in keys:
                    dependencies.setdefault(key, {'features': ['模型必需输入（当期拆解尚未形成）'],
                                                  'dimension': '价格信号' if key.startswith('price:') else '估值与宏观',
                                                  'lag': 0 if key.startswith('price:') else lag,
                                                  'carry_limit': 0 if key.startswith('price:') else carry})
                for key, dep in dependencies.items():
                    binding = (('price/' if symbol == 'QQQM' else 'model-price/') + symbol
                               if key.startswith('price:') else 'model/' + symbol + '/' + key)
                    dep['source'] = bindings.get(binding, {}).get('expected', {}).get('source')
                decision = conn.execute("""SELECT payload FROM score_admissions WHERE target<=? AND checked_at<=?
                    AND (model_version=? OR model_version IS NULL)
                    ORDER BY target DESC,checked_at DESC,rowid DESC LIMIT 1""", (now.date().isoformat(), now.isoformat(),version)).fetchone() if _has(conn, 'score_admissions') else None
                from .tracking import execution_contract
                cash_key = 'DFF' if symbol == 'QQQM' else symbol + ':cash'
                models[symbol] = {'version': version, 'dependencies': dependencies, 'record_date':record['date'] if record else None,
                                  'model_definition_id': activation.get('model_definition_id') or (record['definition'] if record else None),
                                  'activation_id': activation.get('id'), 'record_id': record['record_id'] if record else None,
                                  'account_dependencies': {cash_key: execution_contract({'symbol': symbol})['cash']},
                                  'admission': _json(decision[0], {}) if decision else {}}
                admission = models[symbol]['admission']
                if admission.get('status') == 'blocked' and models[symbol].get('session_status',{}).get('target') != admission.get('target'):
                    models[symbol]['session_status'] = {'target':admission.get('target'), 'status':'blocked'}
                if admission.get('status') == 'blocked' and _has(conn,'score_attempts'):
                    missing = next((r.get('source_failure') for r in admission.get('reasons', [])
                                    if (r.get('source_failure') or {}).get('classification') == 'missing_required_values'), None)
                    if missing:
                        # The first receipt of this gap for the same trading period,
                        # rather than the time the most recent report was rendered.
                        recovery = conn.execute("""SELECT max(checked_at) FROM score_admissions
                            WHERE target=? AND model_version=? AND checked_at<=?
                            AND json_extract(payload,'$.status')='passed'""",
                            (admission['target'],version,now.isoformat())).fetchone()[0] or ''
                        for row in conn.execute("""SELECT attempted_at,json_extract(payload,'$.source_failure') failure
                            FROM score_attempts WHERE target=? AND attempted_at<=?
                            AND attempted_at>? AND json_extract(payload,'$.model_version')=? ORDER BY attempted_at""",
                                (admission['target'],now.isoformat(),recovery,version)):
                            proof = _json(row['failure'], {})
                            if all(proof.get(k) == missing.get(k) for k in ('source','symbol','target','classification','missing')):
                                models[symbol]['gap_first_seen'] = row['attempted_at']
                                break
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            models[symbol] = {'version': None, 'dependencies': {}, 'uncertainty': '当前模型依赖读取未完成'}
    return models


def _same_dataset(key, dependency, symbol):
    aliases = {'dy': 'h30269_dy', 'pe_ratio': 'ndx_pe', 'pb_ratio': 'ndx_pb',
               'pe_percentile_5y': 'ndx_pe'}
    return key in {dependency, symbol + ':' + dependency, aliases.get(dependency)}


def threshold_for(key, *, models, checks=()):
    contract = DATASETS.get(key, {})
    fallback_market = MARKETS.get(key.split(':', 1)[1], '按来源合同') if key.startswith('price:') else (
        'US_FED' if key in {'DGS1MO', 'DGS2', 'DGS5'} else
        'CN' if key.endswith(':cash') else '按来源合同')
    calendar = contract.get('calendar', contract.get('market', fallback_market))
    calendar_label = {'US': '美股交易日', 'CN': 'A股交易日', 'US_FED': '美国来源工作日',
                      'TIINGO_FX_DAILY': 'Tiingo 外汇报价日', 'ICE_DXY_WEEKDAYS': '美元指数完成日'}.get(calendar, calendar)
    allowance = contract.get('publication_lag_sessions', 0)
    source_rule = (f'展示允许落后最多{allowance}个{calendar_label}，超过后报警；保留真实日期，数值核验不放宽' if allowance else
                   '到项目采集目标后核对目标期；未追上需核验发布依据，不能据此断言供应商迟到')
    if calendar == 'TIINGO_FX_DAILY':
        source_rule = '按 Tiingo 的 UTC 报价日核验。网页显示最近收到的参考价，晚报只采用生成前已收到并核实的版本。'
    if calendar == 'ICE_DXY_WEEKDAYS':
        source_rule = '按 ICE 现货美元指数的完成日核对 Yahoo 收盘。感恩节仍应有点位，缺值期间保留上一期的日期。'
    if checks and all(c.get('rule') == 'score_quality_v2' for c in checks):
        source_rule = '按量化评分历史完整性、变化和映射规则核验；未完成即待核验，不按数据过期天数判断'
    release, release_state = None, None
    for check in checks:
        evidence = check.get('evidence')
        if not isinstance(evidence, dict):
            continue
        candidate = evidence.get('release_evidence') or evidence.get('evidence') or evidence
        if isinstance(candidate, dict) and candidate.get('status') == 'verified' and candidate.get('series_id'):
            release, release_state = candidate, check.get('status')
            break
    if release:
        from .source_release import release_deadline
        try:
            source_rule = (('正常发布等待' if release_state == 'wait' else '发布依据待复核') + '；下次发布日期 ' + release['next_release_date'] +
                           '；发布依据最晚复核 ' + release_deadline(release).astimezone(
                               ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M') +
                           '（北京时间）；到期先待复核，不能直接确认迟到')
        except (KeyError, ValueError, TypeError):
            source_rule = '发布时限依据待核实；保留实际日期'
    adopted = []
    for symbol, model in models.items():
        for dep, info in model['dependencies'].items():
            if _same_dataset(key, dep, symbol):
                usage = info.get('usage', [])
                carry = max((u['carry_sessions'] for u in usage if isinstance(u.get('carry_sessions'), int)), default=None)
                text = (symbol + '：当期完整行情必需，不沿用旧期出新分' if dep.startswith('price:') else
                        symbol + '：固定延迟' + str(info.get('lag') if info.get('lag') is not None else '按模型') +
                        '个交易日，额外沿用最多' + str(info['carry_limit']) + '个交易日，超过暂停采用')
                if dep == 'T10YIE':
                    text += '；水平延迟后计算20期变化，再按模型二阶段延迟采用'
                if carry is not None and not dep.startswith('price:'):
                    text += '；当前采用值额外沿用' + str(carry) + '个交易日'
                adopted.append(text)
        if key in model.get('account_dependencies', {}):
            rule = model['account_dependencies'][key]
            ages = re.search(r'lag(\d+).*carry<=(\d+)', rule)
            adopted.append(symbol + '仅模拟账户现金计息：' + (
                '固定延迟' + ages[1] + '个交易日，额外沿用最多' + ages[2] + '个交易日；缺失时暂停相关账户步骤'
                if ages else '采用条件按既定账户合同核验'))
    actual = next((c.get('actual') for c in checks if c.get('field') == 'observation_date'), None)
    expected = next((c.get('expected') or c.get('target') for c in checks if c.get('field') == 'observation_date'), None)
    label = dataset_name(key)
    return {'dataset': key, 'label': label, 'calendar': calendar_label,
            'source_rule': source_rule, 'model_rules': list(dict.fromkeys(adopted)),
            'actual': actual, 'expected': expected, 'allowance': allowance,
            'basis': '现有来源合同、有效发布依据与当前模型版本；项目目标不构成供应商发布时间承诺'}


def _history_gap_dates(check):
    if check.get('rule') == 'observation_window' and check.get('status') in {'limit', 'unknown'}:
        return window_gap_dates(check)
    actual = check.get('actual')
    rule = check.get('rule', '')
    if (isinstance(actual, dict) and actual.get('missing_dates') and not actual.get('changed_dates')
            and (rule.startswith('history:') or rule in {'source_revision', 'source_reread'})):
        return actual['missing_dates']
    # A confirmed null at exactly the missing dates is the same gap. A NaN,
    # nonfinite non-null or independent value mismatch remains a numeric issue.
    evidence = check.get('evidence') or {}
    if (rule.startswith('finite_values:') and isinstance(actual, list) and actual
            and set(actual) <= set(evidence.get('unverified_null_dates', []))):
        return actual
    return []


def _missing_history(check):
    return bool(_history_gap_dates(check))


def _kind(check, category):
    rule = check.get('rule', '')
    if _missing_history(check):
        return 'history'
    if category in {'compatibility', 'protection', 'history'}:
        return category
    if rule == 'collection':
        return 'collection'
    if rule in {'freshness', 'raw_catchup', 'display_eligibility', 'technical_window', 'current_score', 'publication_admission'}:
        return 'freshness' if rule not in {'current_score', 'publication_admission'} else 'calculation'
    return 'inspection' if category == 'inspection' else 'quality'


def _qualification_failure(dataset, attempts):
    words = ('来源未准入', '来源计算实现变化', '来源实现证据无效', '来源语义不符',
             '来源准入合同不可用', '来源合同或输入在核验后变化', 'FRED接口证据失效')
    return any(a['dataset'] == dataset and a.get('status') in {'failed', 'interrupted'}
               and any(word in (a.get('reason') or '') for word in words) for a in attempts)


def _failure_category(reason):
    if 'CSV source identity does not match declared series' in reason or re.search(r'FRED\[[A-Z0-9]+\] csv_identity', reason):
        return 'csv-identity'
    if re.search(r'FRED\[[A-Z0-9]+\] non_data_html', reason):
        return 'non-data-html'
    return None


def implementation_files(checks):
    """Only the exact version-check failure can establish a changed code file."""
    files = set()
    for check in checks:
        actual = check.get('actual')
        if check.get('rule') != 'current_score' or check.get('status') != 'action' or not isinstance(actual, dict):
            continue
        match = re.fullmatch(r'研究观察模型计算实现变化，须重新核验：([A-Za-z_][A-Za-z0-9_]*\.py)',
                             str(actual.get('reason') or ''))
        if match:
            files.add(match[1])
    return sorted(files)


def _problem_partition(key, kind, attempts, *, check=None, models=None):
    files = implementation_files([check or {}])
    if files:
        return 'implementation-' + digest(files), {'basis': 'implementation_change', 'files': files, 'version': 1}
    from .issue_grouping import partition
    dependencies = [(symbol, m.get('version'), d.get('dimension'), sorted(d.get('features', [])),
                     d.get('lag'), d.get('carry_limit'))
                    for symbol, m in (models or {}).items() for dep, d in m['dependencies'].items()
                    if _same_dataset(key, dep, symbol)]
    contract = DATASETS.get(key, {})
    return partition(key, kind, attempts, check=check or {}, dependencies=dependencies,
                     subject=contract.get('subject') if contract.get('group') == 'valuation' else None)


def _problem_assets(key, fallback):
    if key.startswith(('price:', 'technical:')):
        return [key.split(':', 1)[1]]
    if key.split(':', 1)[0] in MARKETS:
        return [key.split(':', 1)[0]]
    known = DATASETS.get(key, {}).get('assets', [])
    return [s for s in known if not fallback or s in fallback] or fallback


def _problem_title(group):
    kind = group['kind']
    from .inspection_failure import failure_from_checks, failure_title
    failure = failure_from_checks(group['checks'])
    if failure and group['status'] != 'recovered':
        return failure_title(failure)
    files = implementation_files(group['checks'])
    if files and group['status'] != 'recovered':
        return '公共量化评分文件已变更（' + '、'.join(files) + '）'
    if group['status'] != 'recovered':
        if group.get('grouping', {}).get('basis') == 'bound_missing_inputs':
            return '必需输入缺失 · 当期量化评分暂停'
        if group['checks'] and all(c.get('rule') == 'effect_evidence' and c.get('field') in {'daily_originals','month_end_signals'} for c in group['checks']):
            return '历史原始量化评分或月末信号缺失'
        if any(c.get('rule') == 'research_observation_integrity' for c in group['checks']):
            return '观察记录完整性核验未通过'
        if any(isinstance(c.get('actual'), dict) and c['actual'].get('display_review_failure') for c in group['checks']):
            return '量化评分核验资料缺失'
        if group['checks'] and all(c.get('rule', '').startswith('score_quality_v') and c.get('status') == 'unknown'
                and isinstance(c.get('actual'), dict)
                and (c['actual'].get('quality') or {}).get('original_acceptance_status') == 'passed'
                and ((c['actual'].get('quality') or {}).get('current_distribution') or {}).get('missing_dates')
                for c in group['checks']):
            return '历史原始量化评分缺失 · 分布核验受限'
        if any(c.get('rule') == 'resume_verification' for c in group['checks']):
            return '运行恢复结果待复核'
    if group.get('role') == 'score_context':
        return '当期量化评分暂停'
    if group['status'] == 'recovered':
        return '数据核对已恢复' if kind == 'quality' else '数据采集已恢复'
    if kind in {'freshness', 'collection'} and group.get('grouping', {}).get('basis') == 'confirmed_failure':
        from .issue_grouping import failure_label
        return failure_label(group['grouping']['signature'])
    if kind == 'freshness':
        if group['source'] == 'fred':
            failed = [a for a in group['attempts'] if a.get('status') in {'failed', 'interrupted'}]
            categories = {_failure_category(a.get('reason', '')) for a in failed}
            if categories and None not in categories:
                return 'FRED返回内容未通过身份校验' if categories == {'csv-identity'} else 'FRED未返回数据内容'
            if all(c.get('status') == 'unknown' for c in group['checks']) and group.get('dependencies'):
                return '量化评分输入的发布依据待核验'
        if all(k.startswith('price:') for k in group['datasets']):
            failures = [a for a in group['attempts'] if a.get('status') in {'failed', 'interrupted'}]
            if failures and all('429' in (a.get('reason') or '') or 'YFRateLimitError' in (a.get('reason') or '') for a in failures):
                return '日行情请求被限流'
            if group['attempts'] and all(a.get('status') == 'complete' for a in group['attempts']):
                return '日行情仍是上一期'
            return '日行情未更新'
        if all(DATASETS.get(k, {}).get('group') == 'valuation' for k in group['datasets']):
            return '估值数据仍是上一期'
        return '数据未更新到应有日期'
    if group['checks'] and all(window_endpoint_roles(c) for c in group['checks']):
        return dataset_name(group['datasets'][0]) + '变化缺少' + window_endpoint_label(group['checks']) + '点位'
    if group['checks'] and all(window_gap_dates(c) for c in group['checks']):
        return dataset_name(group['datasets'][0]) + '变化缺少观察值'
    if kind == 'history' and any(_missing_history(c) for c in group['checks']):
        return '行情历史缺少交易日'
    if kind == 'inspection':
        progress = next((c.get('actual') for c in group['checks'] if c.get('rule') == 'inspection_status'), None)
        if progress:
            return '数据检查失败' if progress['status'] == 'failed' else '数据检查超时或持续缺失'
        return '量化评分核验尚未完成' if any(c.get('rule') == 'score_quality_v2' for c in group['checks']) else '本期数据检查尚未完成'
    if kind == 'quality' and group.get('grouping', {}).get('basis') == 'member_recovery_state':
        return '来源数值修订需要核对'
    if kind == 'quality' and any(c.get('rule') == 'source_reread' and isinstance(c.get('actual'), dict)
                                 and c['actual'].get('changed_dates') for c in group['checks']):
        return '历史数值变化待复核'
    if kind == 'quality' and not any(c.get('rule') for c in group['checks']):
        return '数据问题需要复核'
    return {'collection': '数据采集尚未完成', 'compatibility': '数据来源资格待核验',
            'quality': '数据数值核验未通过', 'history': '历史数据需要核对',
            'protection': '原始记录保护需要核对', 'calculation': '当期量化评分尚未完成'}[kind]


def _active_member(check):
    if check.get('adoption_receipt') or incorporated_revision(check) or ('actual' not in check and check.get('incorporated_revision') is True):
        return False
    return (not inactive_check(check) and check.get('status') not in {'pass', 'wait'}
            and (check.get('status') != 'limit' or unavailable_window(check)))


def _research_coverage_consequence(check, symbol, model):
    """Match a coverage-only integrity check to the exact blocked model admission."""
    from .incident_facts import coverage_only

    admission = model.get('admission') or {}
    actual = check.get('actual') or {}
    version = model.get('version')
    return (coverage_only(check) and check.get('status') == 'action' and check.get('dataset') == symbol
            and type(actual['preconditions'].get('current_history')) is bool
            and bool(version) and actual.get('model_version') == version == admission.get('model_version')
            and bool(model.get('model_definition_id')) and actual.get('model_definition_id') == model['model_definition_id']
            and bool(check.get('target')) and admission.get('target') == check['target']
            and admission.get('status') == 'blocked'
            and any(r.get('rule') == 'required_inputs' for r in admission.get('reasons', [])))


def _build_groups(incidents, *, checks=(), models=None, attempts=(), recent=(), now=None, cooldown=None, include_timeline=True):
    """Pure projection; every member keeps its own identity for safe actions."""
    from .input_failure import bound_failure
    from .notification_evidence import clean
    models = models or {}
    lookup = {c['key']: c for c in checks}
    groups: dict[str, Any] = {}
    for issue in incidents:
        for member in issue.get('checks') or [{'dataset': key, 'key': issue['id']} for key in issue.get('datasets') or ['']]:
            check = {**member, **lookup.get(member['key'], {})}
            if not _active_member(check):
                continue
            key = check.get('dataset', '')
            source = check.get('source') or issue.get('source') or '程序检查'
            kind = _kind(check, issue.get('category'))
            model_symbol = 'QQQM' if key == 'model' else key.split(':', 1)[0] if key.endswith(':model') else None
            model_dependency = models.get(model_symbol, {}).get('dependencies', {}).get(check.get('field'))
            if model_symbol and model_dependency and check.get('rule') in {'raw_catchup', 'freshness', 'source_reread'}:
                key = check['field']
                key = key if model_symbol == 'QQQM' else model_symbol + ':' + key
                source = model_dependency.get('source') or source
                check = {**check, 'original_dataset': check['dataset'], 'dataset': key}
                if check.get('rule') == 'raw_catchup':
                    check['field'] = 'observation_date'
            # Technical values are downstream of their own quote, never an
            # independent physical source. Fold them into that quote's issue.
            if key.startswith('technical:') and kind == 'freshness':
                underlying = 'price:' + key.split(':', 1)[1]
                price_issue = next((i for i in incidents if underlying in i.get('datasets', [])), None)
                if price_issue:
                    source = price_issue['source']
                    price_checks = [{**c, **lookup.get(c['key'], {})} for c in price_issue.get('checks', [])]
                    kind = 'history' if any(_missing_history(c) for c in price_checks) else 'freshness'
                    key = underlying
            # Publication and missing-score checks are consequences only when
            # the admission explicitly binds them to a missing physical input.
            actual = check.get('actual')
            coverage_gap = (kind not in {'compatibility', 'protection', 'history'}
                             and check.get('rule') == 'score_quality_v2' and isinstance(actual, dict)
                             and (actual.get('quality') or {}).get('status') == 'passed'
                             and actual.get('version_binding') is True and actual.get('current_coverage') is False
                             and actual.get('history_status') == 'available')
            context_symbol = None
            if kind == 'quality' and _research_coverage_consequence(check, key, models.get(key, {})):
                context_symbol, source, kind = key, key + '计算与账户', 'calculation'
            elif kind == 'calculation' or coverage_gap:
                assets = issue.get('assets', [])
                for symbol in assets:
                    reasons = models.get(symbol, {}).get('admission', {}).get('reasons', [])
                    price_dataset = next((r.get('dataset') for r in reasons if r.get('dataset', '').startswith('price:')), None)
                    origin = next((i for i in incidents if price_dataset and price_dataset in i.get('datasets', [])), None)
                    if origin:
                        source, kind, key = origin['source'], 'freshness', price_dataset
                        break
                    admission = models.get(symbol, {}).get('admission', {})
                    if (admission.get('status') == 'blocked' and admission.get('target') == check.get('target')
                            and any(r.get('rule') == 'required_inputs' for r in reasons)):
                        context_symbol, source, kind = symbol, symbol + '计算与账户', 'calculation'
                        break
            if _qualification_failure(key, attempts):
                kind = 'compatibility'
            implementation_origin = check
            if (check.get('rule') == 'research_observation_integrity' and check.get('status') == 'action'
                    and isinstance(actual, dict) and (actual.get('quality') or {}).get('standard_id') == 'research-observation-integrity-v1'):
                # This integrity rule requires a current score. Retain its failed
                # verdict beneath the exact same-version failed precondition.
                upstream = next((c for c in lookup.values() if implementation_files([c])
                    and c.get('source') == str(actual.get('model_version')) + '必需输入与计算'
                    and c.get('target') == check.get('target')
                    and any(c.get('dataset') == s + ':model' for s in issue.get('assets', []))), None)
                if upstream:
                    implementation_origin = upstream
                    check = {**check, 'upstream_check_key': upstream['key']}
            if implementation_files([implementation_origin]):
                source, kind = '公共评分实现', 'compatibility'
            partition, grouping = (('score-context:' + context_symbol, {'basis': 'score_consequence', 'version': 1})
                                   if context_symbol else
                                   _problem_partition(key, kind, attempts, check=implementation_origin, models=models))
            input_block = bound_failure({**check, 'source': check.get('source') or issue.get('source')}, models, issue.get('assets', []))
            if input_block and kind not in {'compatibility', 'protection', 'history'}:
                context_symbol, failure = input_block
                source, kind = failure.get('source') or source, 'calculation'
                # A fresh capture is new evidence for the same gap, not a new
                # problem. Keep the complete receipt below, outside identity.
                identity_fields = {k: failure.get(k) for k in ('source', 'classification', 'api', 'stage', 'target')}
                identity_fields['missing'] = sorted([
                    {**item, 'dates': sorted(set(item.get('dates', [])))} for item in failure['missing']
                ], key=lambda item: digest(item))
                partition = 'required-inputs:' + digest([context_symbol, models[context_symbol]['version'], identity_fields])
                grouping = {'basis': 'bound_missing_inputs', 'version': 1, 'failure': failure}
            period = check.get('target')
            if check.get('field') == 'inspection' and (key == 'product' or check.get('rule') == 'inspection_status'):
                from .inspection_failure import failure_from_checks
                failure = failure_from_checks([check])
                source, kind, partition = '程序检查', 'inspection', 'inspection-execution'
                grouping = {'basis': 'same_inspection', 'version': 1}
                period = (failure or {}).get('run_id') or period
            identity = digest([source, kind, partition or issue['id'], period])
            group = groups.setdefault(identity, {'id': identity, 'source': source, 'kind': kind,
                'title': source_name(source) + ' · ' + KINDS[kind], 'assets': [], 'datasets': [], 'members': [], 'checks': [],
                'dependencies': [], 'blocking': [], 'attempts': [], 'timeline': [], 'priority': 2,
                'status': 'active', 'cause': '', 'uncertainty': '', 'grouping': grouping})
            if context_symbol:
                group.update(role='score_context', score_symbol=context_symbol,
                             admission=models[context_symbol]['admission'], priority=0)
                if input_block and models[context_symbol].get('gap_first_seen'):
                    group['observed_since'] = models[context_symbol]['gap_first_seen']
            group['members'].append({'incident_id': issue['id'], 'repair_keys': issue.get('repair_keys', []),
                                     'report_id': issue.get('report_id'), 'check_key': member['key']})
            group['checks'].append(check)
            group['datasets'] = sorted(set(group['datasets']) | {key})
            group['assets'] = sorted(set(group['assets']) | set(_problem_assets(key, issue.get('assets', []))))
            if kind in {'compatibility', 'protection'}:
                group['priority'] = 0
                group['cause'] = issue.get('summary') or KINDS[kind]
    # Merge source collection errors and freshness only for the same dataset.
    for identity, group in list(groups.items()):
        if group['kind'] != 'collection':
            continue
        target = next((g for g in groups.values() if g['source'] == group['source'] and g['kind'] == 'freshness'
                       and (set(group['datasets']) <= set(g['datasets']) or
                       (group['grouping'].get('receipt') and group['grouping'] == g['grouping']))
                       and {c.get('target') for c in g['checks']} == {c.get('target') for c in group['checks']}), None)
        if target:
            for field in ('members', 'checks'):
                target[field] += group[field]
            target['assets'] = sorted(set(target['assets']) | set(group['assets']))
            target['datasets'] = sorted(set(target['datasets']) | set(group['datasets']))
            del groups[identity]
    for group in groups.values():
        if any(c.get('rule') == 'current_score' and isinstance(c.get('evidence'), dict)
               and c['evidence'].get('score_reason') in {
                   'research admission unavailable: calibrated QQQM implementation requires re-admission',
                   'research admission unavailable: RD implementation requires re-admission'} for c in group['checks']):
            group['program_review_pending'] = True
            group['blocking'] = sorted(set(group['assets']))
            group['priority'] = 0
            group['cause'] = '量化评分程序更新后还未完成兼容核验，本期量化评分暂时停用。'
        if group['grouping'].get('basis') == 'implementation_change':
            group['blocking'] = sorted(set(group['assets']))
            group['priority'] = 0
        for symbol, model in models.items():
            for dep, info in model['dependencies'].items():
                if (any(_same_dataset(key, dep, symbol) or key == symbol + ':model' for key in group['datasets'])
                        or any(c.get('field') in info.get('feature_ids', []) for c in group['checks'])):
                    group['dependencies'].append({'symbol': symbol, 'version': model['version'],
                                                   'dimension': info['dimension'], 'features': info['features'],
                                                   'feature_ids': info.get('feature_ids', []), 'usage': info.get('usage', []),
                                                   'datasets': [key for key in group['datasets'] if _same_dataset(key, dep, symbol)]})
                    group['priority'] = min(group['priority'], 1)
                    reasons = model.get('admission', {}).get('reasons', [])
                    current_targets = {c.get('target') for c in group['checks']}
                    if (model.get('admission', {}).get('target') in current_targets
                            and any(r.get('dataset') in group['datasets'] for r in reasons)):
                        group['blocking'].append(symbol)
                        group['priority'] = 0
                    if symbol + ':model' in group['datasets'] and any(c.get('rule') == 'current_score' and c.get('status') == 'action' for c in group['checks']):
                        group['blocking'].append(symbol)
                        group['priority'] = 0
        dependencies: dict = {}
        for dependency in group['dependencies']:
            identity = digest({k: v for k, v in dependency.items() if k != 'datasets'})
            previous = dependencies.setdefault(identity, {**dependency, 'datasets': []})
            previous['datasets'] = sorted(set(previous['datasets']) | set(dependency.get('datasets', [])))
        group['dependencies'] = list(dependencies.values())
        score_check = any(c.get('rule') in {'score_quality_v2', 'current_score', 'publication_admission'}
                          for c in group['checks'])
        if score_check:
            group['priority'] = min(group['priority'], 1)
        account_blocked = any(c.get('rule') == 'current_accounts' and c.get('status') == 'action' for c in group['checks'])
        if account_blocked:
            group['priority'] = 0
        group['label'] = ('量化评分受阻' if group['blocking'] else '账户步骤受阻' if account_blocked else
                          '保护性阻断' if group['kind'] in {'compatibility', 'protection'}
                          else '监控检查异常' if group['grouping'].get('basis') == 'same_inspection'
                          else '量化评分检查待完成' if score_check else '量化评分依赖需关注' if group['dependencies'] else '展示或检查问题')
        group['impact'] = ('、'.join(sorted(set(group['blocking']))) + ' 当期量化评分暂停生成。' if group['blocking'] else '')
        if group['dependencies']:
            group['impact'] += '；'.join(d['symbol'] + ' · ' + d['dimension'] + '：' + '、'.join(d['features'])
                                        for d in group['dependencies'])
        elif score_check:
            group['impact'] += '涉及' + '、'.join(group['assets']) + '的量化评分核验；未完成不等于已确认算法错误。'
        elif any(m.get('uncertainty') for m in models.values()):
            group['impact'] += '涉及' + '、'.join(group['assets']) + '；部分模型依赖尚未读全，量化评分影响待核验。'
            group['priority'] = min(group['priority'], 1)
        else:
            group['impact'] += '涉及' + '、'.join(group['assets']) + '的展示或检查；未发现当前量化评分输入依赖。'
        group['thresholds'] = [threshold_for(key, models=models, checks=[c for c in group['checks'] if c.get('dataset') == key])
                               for key in group['datasets'] if key]
        from .issue_grouping import current_attempts
        related = current_attempts(attempts, set(group['datasets']), {c.get('target') for c in group['checks']} - {None})
        failures = []
        for attempt in related:
            group['attempts'].append({**attempt, 'reason': clean(attempt.get('reason'))})
            reason = attempt.get('reason') or ''
            if attempt.get('status') in {'failed', 'interrupted'}:
                failures.append(dataset_name(attempt['dataset']) + '：' + (human_reason(reason) or '采集失败，未取得更具体原因'))
        if failures:
            group['cause'] = '；'.join(failures)
            unconfirmed = [a['dataset'] for a in related if a.get('status') not in {'failed', 'interrupted'}]
            if unconfirmed:
                group['uncertainty'] = '、'.join(dataset_name(k) for k in unconfirmed) + '的日期未追上，具体原因尚未确认。'
        if group.get('role') == 'score_context':
            group['cause'] = '；'.join(human_reason(r.get('reason')) for r in group['admission']['reasons'])
            group['label'] = '影响量化评分'
        missing = sorted({day for c in group['checks'] if _missing_history(c) for day in _history_gap_dates(c)})
        revisions = sorted({day for c in group['checks'] if c.get('rule') == 'source_reread'
                            and isinstance(c.get('actual'), dict) for day in c['actual'].get('changed_dates', [])})
        if revisions and group['kind'] == 'quality':
            group['cause'] = ('同源重读发现' + str(len(revisions)) + '个日期的历史数值与原保存值不同（' +
                              revisions[0] + ('至' + revisions[-1] if len(revisions) > 1 else '') +
                              '）；尚未确认是来源修订还是其他原因，不直接认定原值错误。')
            group['next_step'] = '核对新旧数值及受影响的展示或计算；保留原始记录，等待程序复核。'
        if group['kind'] == 'history' and missing:
            group['cause'] = ('本次数据缺少' + '、'.join(missing) + '；受影响的历史窗口计算暂停。'
                              '缺口来自来源响应还是解析过程，需用原始响应进一步核对。')
        if not group['cause']:
            if group['kind'] == 'inspection':
                progress = next((c.get('actual') for c in group['checks'] if c.get('rule') == 'inspection_status'), None)
                group['cause'] = progress.get('summary', '数据检查未完成。') if progress else '本期检查尚未形成完整结论；具体缺口需结合绑定报告复核。'
            elif related and all(a.get('status') == 'complete' for a in related):
                group['cause'] = '请求已完成，但返回数据仍未追上目标期；具体原因尚未确认。'
            else:
                group['cause'] = KINDS[group['kind']] + '；目前没有更具体的可核验原因。'
        from .inspection_failure import failure_cause, failure_from_checks
        failure = failure_from_checks(group['checks'])
        if failure:
            group['cause'] = failure_cause(failure)
        changed_files = implementation_files(group['checks'])
        if changed_files:
            group['cause'] = ('公共量化评分文件' + '、'.join(changed_files) +
                              '已修改，与已启用模型绑定的代码指纹不一致；兼容性尚未重新核验。')
        review_failure = next((c['actual'] for c in group['checks'] if isinstance(c.get('actual'), dict)
                               and c['actual'].get('display_review_failure')), None)
        resume = next((c['actual'] for c in group['checks'] if c.get('rule') == 'resume_verification'
                       and isinstance(c.get('actual'), dict)), None)
        if review_failure:
            group['cause'] = human_reason(review_failure.get('reason'))
        if resume:
            gap = resume.get('gap', {})
            gaps = '至'.join(human_reason(gap.get(k)) for k in ('since', 'until'))
            pending = []
            if not resume.get('completion') or resume['completion'] < gap.get('until', ''):
                pending.append('恢复后的完整运行回执')
            for key, label in [('model_ready', '当期量化评分'), ('accounts_ready', '当期账户'), ('originals_preserved', '原始记录保护')]:
                if not resume.get(key):
                    pending.append(label)
            group['cause'] = gaps + '存在运行记录间隔；本次检查尚缺' + '、'.join(pending) + '。'
        if revisions and group['kind'] == 'quality':
            pass  # Revisions require comparison, not an invented date/catch-up retry.
        elif review_failure:
            group['next_step'] = '恢复与原审核报告及文件哈希一致的资料关联，重新核验；保留原始量化评分和曲线，不重算或放宽审核标准。'
        elif resume:
            group['impact'] = '运行恢复的确认尚未完成；是否影响量化评分和账户，分别按缺失项判断。'
            group['next_step'] = '待本轮运行结束后复核完整回执、当期量化评分和账户，再确认恢复。'
        elif group['grouping'].get('basis') == 'same_inspection':
            group['impact'] = '当前数据检查结论不可用；已显示的量化评分不因此被认定为错误，数据状态尚待复核。'
            group['next_step'] = ('空间不足时暂停创建大快照；空间满足要求后由既有流程重新检查。未修改量化评分或历史数据。'
                                  if failure and failure.get('classification') == 'disk_space' else
                                  '根据具体错误定位失败步骤，完成复核前保留原量化评分和数据日期。')
        elif cooldown and cooldown.get('status') in {'cooling', 'ready_to_retry'} and group['source'] in {'yfinance', 'yahoo'}:
            retry = cooldown.get('retry_at')
            retry_label = datetime.fromisoformat(retry).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M（北京时间）') if retry else '待核实'
            group['next_step'] = ('来源冷却中，最早可重试 ' + retry_label if cooldown['status'] == 'cooling'
                                  else '冷却已结束，等待既有计划和预算允许的实际重试；尚未确认恢复')
        elif changed_files:
            group['next_step'] = '待当前代码改动完成后，用原模型定义和冻结输入重新核验逐日结果及旧记录保护，再形成版本核验凭据。'
        elif group['kind'] in {'compatibility', 'protection'}:
            group['next_step'] = '需要核对资格或实现证据；重复补取不能解除此保护。'
        elif group['kind'] == 'history' and missing:
            group['next_step'] = '补取完整同源历史，核对缺日和原版本后恢复相关计算；保留原始记录。'
        elif not any(m.get('repair_keys') for m in group['members']):
            group['next_step'] = '保留待核验项，等待后续复核。'
        else:
            group['next_step'] = '由既有流程在剩余预算内恢复并复核；尚未核实的数据保留原日期。'
        classifications = {a.get('source_failure', {}).get('classification') for a in related}
        if classifications & {'permission', 'credential_unavailable', 'local_file_unavailable'}:
            group['next_step'] = ('检查' + source_name(group['source']) +
                '的接口权限及本地凭据读取状态；恢复后重新采集并按原规则校验，合格后再采用。')
    cutoff = now - timedelta(hours=48) if now else None
    auth_runs = {e['run_id'] for issue in recent if issue.get('type') == 'authorization' for e in issue['events']}
    for issue in recent:
        if issue.get('type') == 'authorization':
            from .incident_facts import authorization_refused
            evidence = issue['events']
            linked = next((g for g in groups.values() if any(
                a.get('id') in {e['run_id'] for e in evidence} and authorization_refused(a.get('source_failure'))
                for a in g['attempts'])), None)
            if linked is None:
                linked = {'id':issue['id'], 'kind':'collection', 'status':'active', 'source':issue['source'],
                          'assets':issue['assets'], 'datasets':issue['datasets'], 'members':[], 'checks':[],
                          'dependencies':[], 'blocking':[], 'thresholds':[], 'priority':1, 'label':'行情更新',
                          'cause':'富途拒绝刷新行情授权。','impact':'','uncertainty':'','next_step':'核验后续同源数据。',
                          'grouping':{'basis':'authorization','version':1}, 'timeline':[], 'attempts':[]}
                groups[issue['id']] = linked
            # An open verified action exists even when the latest inspection did
            # not read this source. Keep its exact receipt in compact projections.
            last = evidence[-1]
            if not any(a.get('id') == last['run_id'] for a in linked['attempts']):
                linked['attempts'].append({'id':last['run_id'], 'dataset':last['dataset'],'target':last['target'],
                    'finished_at':last['at'], 'status':'failed','attempts':1, 'source_failure':last['source_failure']})
            linked.update({k:issue[k] for k in ('open_dashboard_fields','user_action_id','action_generation')})
            linked['retained_dashboard_fields'] = issue.get('retained_dashboard_fields', {})
            linked['observed_since'] = issue['first_seen']
            if include_timeline:
                linked['timeline'].extend(evidence)
            continue
        matching = [g for g in groups.values() if str(issue['source']) == g['source']
                    and set(issue.get('datasets', [])) & set(g['datasets'])]
        events = sorted((e for e in issue.get('events', []) if e.get('run_id') not in auth_runs), key=lambda e:e['at'])
        for group in matching:
            targets = {c.get('target') for c in group['checks'] if c.get('target')}
            registered = {a.get('id') for a in group['attempts'] if a.get('id')}
            since: dict = {}
            for event in events:
                if event.get('dataset') not in group['datasets'] or (targets and event.get('target') not in targets):
                    continue
                member = (event.get('dataset'),event.get('field'))
                if event.get('state') == 'recovered':
                    since.pop(member, None)
                elif event.get('state') == 'active':
                    since.setdefault(member,event['at'])
            if since and any(event.get('run_id') in registered for event in events):
                group['observed_since'] = min(since.values())
            group['timeline'] += [{**e, 'message': human_reason(e.get('message'))}
                                  for e in events if include_timeline and e.get('dataset') in group['datasets']
                                  and (not targets or not e.get('target') or e['target'] in targets)]
        matched = {key for g in matching for key in g['datasets']}
        # Track each dataset/field independently. A recovered sibling must not
        # disappear just because the same provider still has an active member.
        remaining: dict[tuple, list] = {}
        for key in sorted(set(issue.get('datasets', [])) - matched):
            own = sorted((e for e in events if e.get('dataset') == key), key=lambda e: e['at'])
            if not own and issue.get('events'):
                continue
            fields = {e.get('field'): e.get('state', issue['status']) for e in own}
            recovered = all(v == 'recovered' for v in fields.values()) if fields else issue['status'] == 'recovered'
            state = 'recovered' if recovered else 'active'
            last = own[-1]['at'] if own else issue['last_seen']
            if cutoff and recovered and datetime.fromisoformat(last) < cutoff:
                continue
            remaining.setdefault((state, '' if recovered else key), []).append(key)
        for (status, _), keys in remaining.items():
            own = [e for e in events if e.get('dataset') in keys]
            open_since: dict = {}
            for event in own:
                key = (event.get('dataset'),event.get('field'))
                if event.get('state') == 'recovered':
                    open_since.pop(key, None)
                else:
                    open_since.setdefault(key,event['at'])
            identity = digest([issue['id'], status, keys])
            own_assets = sorted({a for key in keys for a in _problem_assets(key, issue['assets'])})
            outstanding = [e for e in own if e.get('state') == 'active'
                           and (e.get('dataset'), e.get('field')) in open_since
                           and e['at'] >= open_since[e.get('dataset'), e.get('field')]]
            latest_fields = {e.get('field'): e.get('actual') or {} for e in outstanding}
            groups[identity] = {'id': identity, 'source': str(issue['source']),
                'kind': 'quality' if issue.get('type') == 'revision' else 'collection',
                'title': issue['title'].replace(str(issue['source']), source_name(str(issue['source'])), 1),
                'assets': own_assets, 'datasets': keys,
                'members': [], 'checks': [], 'dependencies': [], 'blocking': [], 'attempts': [],
                'timeline': [{**e, 'message': human_reason(e.get('message'))} for e in own] if include_timeline else [],
                'priority': 3 if status == 'recovered' else 2,
                'status': status, 'label': '该问题已恢复' if status == 'recovered' else
                    '数值修订待核对' if issue.get('type') == 'revision' else '采集问题待核对',
                'impact': '涉及' + '、'.join(own_assets) + '；来源追平和量化评分可用性分别判断。',
                'cause': human_reason(own[-1]['message']) if own else '未取得详细原因',
                'uncertainty': '', 'next_step': '当前数据及量化评分状态以上方当期核验为准。',
                'grouping': {'basis': 'member_recovery_state', 'version': 1},
                'observed_since': min(open_since.values(), default=None),
                'history_open_revision': bool(open_since and issue.get('type') == 'revision'),
                'revision_dates': sorted({day for a in latest_fields.values() if issue.get('type') == 'revision'
                                          for day in a.get('open_changed_dates', a.get('changed_dates', []))}),
                'collection_failed': any(field == 'collection' for _,field in open_since),
                'pending_targets': sorted({e['target'] for e in outstanding if e.get('target')}),
                'retry_runs': sorted({e['run_id'] for e in outstanding}) if outstanding and all(
                    e.get('field') == 'collection' and e.get('run_id') and e.get('target') for e in outstanding) else [],
                'history_pending': bool(open_since and any(k in DATASETS or k == 'price:QQQM' for k in keys)),
                'thresholds': [threshold_for(k, models=models) for k in keys]}
    for group in groups.values():
        group['blocking'] = sorted(set(group['blocking']))
        group['verified_scores'] = {s: m['verified_score'] for s,m in models.items()
                                    if m.get('verified_score') and s in group['assets']}
        targets = {c.get('target') for c in group['checks']}
        statuses = {s:m['session_status']['status'] for s,m in models.items()
                    if (m.get('session_status') or {}).get('target') in targets and m.get('session_status')}
        if group['grouping'].get('basis') == 'same_inspection':
            group['inspection_pending_assets'] = [s for s in group['assets'] if statuses.get(s) == 'unverified']
        markets = {MARKETS[s] for s in group['assets'] if s in MARKETS}
        if len(markets) == 1:
            market = next(iter(markets))
            universe = {s for s in MARKETS if MARKETS[s] == market}
            if universe <= statuses.keys():
                group['market_status'] = {'market':market, 'total':len(universe),
                                          'current':sum(statuses[s] == 'current' for s in universe)}
        from .incident_facts import coverage_only
        single_gap = (len(targets) == 1 and not any(group.get(key) for key in
                      ('history_open_revision','new_evidence','current_impact','user_action_id'))
                      and not (group.get('admission') or {}).get('record_id')
                      and all(not (c.get('new_evidence') or c.get('current_impact')) and (
                          c.get('rule') == 'current_score' or coverage_only(c) or
                          c.get('rule') == 'publication_admission' and isinstance(c.get('actual'),dict)
                          and not c['actual'].get('record_id')) for c in group['checks']))
        if single_gap:
            valid = {s for s,item in group['verified_scores'].items() if item['date'] in targets and
                     item.get('model_version') == (group.get('admission') or {}).get('model_version',
                                                                                    item.get('model_version'))}
            group['blocking'] = [s for s in group['blocking'] if s not in valid]
            if valid and valid.issuperset(group['assets']) and group['checks']:
                group['status'] = 'recovered'
        group['title'] = _problem_title(group)
    return sorted(groups.values(), key=lambda g: (g['priority'], g['source'], g['kind'],
                  not any(a.get('status') in {'failed', 'interrupted'} for a in g['attempts']), g['id']))


def build_groups(incidents, *, checks=(), models=None, attempts=(), recent=(), now=None, cooldown=None, include_timeline=True,
                 archived=False, primary=None, ai_reader=None):
    """Validate coverage before publishing either view; fall back per exact check."""
    from .quality_group_projection import valid_groups
    lookup = {c['key']: c for c in checks}
    expected = set()
    for issue in incidents:
        for member in issue.get('checks') or [{'dataset': k, 'key': issue['id']} for k in issue.get('datasets') or ['']]:
            check = {**member, **lookup.get(member['key'], {})}
            if _active_member(check):
                expected.add((issue['id'], member['key']))
    result = _build_groups(incidents, checks=checks, models=models, attempts=attempts, recent=recent, now=now, cooldown=cooldown, include_timeline=include_timeline)
    from .alert_policy import decorate
    if valid_groups(result, expected):
        if now is not None and not archived:
            from .incident_history import attach_reviewed_score_blocks
            attach_reviewed_score_blocks(result, now, primary=primary, ai_reader=ai_reader)
            from .notification_evidence import mark_index_close_wait
            mark_index_close_wait(result, primary, now)
            from .calendar_reviews import account_gap, account_gap_origin
            for group in result:
                if '159361' in group['assets'] and (gap := account_gap(primary,group['checks'],now)):
                    gap['origin'] = account_gap_origin(primary,group['checks'],gap,now)
                    group['simulation_close'] = gap
        return decorate(result)
    safe = []
    for issue in incidents:
        for member in issue.get('checks') or [{'dataset': k, 'key': issue['id']} for k in issue.get('datasets') or ['']]:
            if (issue['id'], member['key']) not in expected:
                continue
            rows = _build_groups([{**issue, 'checks': [member]}], checks=checks, models=models, now=now, cooldown=cooldown, include_timeline=include_timeline)
            for row in rows:
                row['id'] = digest(['fallback', issue['id'], member['key']])
                row['grouping_validation'] = 'fallback_individual_evidence'
                safe.append(row)
    safe += [g for g in result if not g['members']]
    return decorate(sorted(safe, key=lambda g: (g['priority'], g['source'], g['kind'], g['id'])))


def read_context(primary, now, report_id=None, *, check_keys=()):
    """Small SQL projections only: no price histories, raw bodies or requests."""
    now = now.astimezone(UTC)
    models = read_models(primary, now)
    checks, attempts = [], []
    with connection(primary, readonly=True) as conn:
        if check_keys and _has(conn, 'quality_reports'):
            report_id = report_id or (conn.execute('SELECT run_id FROM quality_reports WHERE finished_at<=? ORDER BY finished_at DESC,rowid DESC LIMIT 1',
                                                     (now.isoformat(),)).fetchone() or [None])[0]
            placeholders = ','.join('?' for _ in check_keys)
            for row in conn.execute(f"""SELECT json_extract(j.value,'$.key','$.dataset','$.field','$.rule','$.status',
                '$.source','$.target','$.actual','$.expected','$.evidence','$.impact','$.dimension','$.applicability','$.comparison_basis') fields,
                r.finished_at checked_at
                FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j WHERE r.run_id=?
                AND json_extract(j.value,'$.key') IN ({placeholders})""", (report_id, *check_keys)):
                names = ('key', 'dataset', 'field', 'rule', 'status', 'source', 'target', 'actual', 'expected',
                         'evidence', 'impact', 'dimension', 'applicability','comparison_basis')
                checks.append(dict(zip(names, json.loads(row[0]), strict=True), checked_at=row['checked_at']))
        # Most recent collection per exact data key; deferred is distinct from a
        # network request and never described as an executed retry.
        if _has(conn, 'runs'):
            row = conn.execute("""SELECT id,target,finished_at,status,attempts,reason FROM runs
                WHERE mode IN ('scheduled','manual') AND coalesce(finished_at,started_at)<=? ORDER BY rowid DESC LIMIT 1""", (now.isoformat(),)).fetchone()
            if row:
                attempts.append({'dataset': 'price:QQQM', **dict(row)})
        if _has(conn, 'dashboard_runs'):
            for row in conn.execute("""SELECT d.key dataset,r.id,r.target,r.finished_at,r.status,r.attempts,r.reason,
                json_extract(d.attempt_log,'$[#-1].source_failure') source_failure
                FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
                WHERE coalesce(r.finished_at,r.started_at)<=? AND d.rowid=(SELECT max(d2.rowid) FROM dashboard_runs d2
                JOIN runs r2 ON r2.id=d2.run_id WHERE d2.key=d.key AND coalesce(r2.finished_at,r2.started_at)<=?)""", (now.isoformat(), now.isoformat())):
                item = dict(row)
                if item['source_failure']:
                    item['source_failure'] = json.loads(item['source_failure'])
                else:
                    item.pop('source_failure')
                attempts.append(item)
        if _has(conn, 'dashboard_publications'):
            for row in conn.execute("""SELECT p.key,p.run_id,
                coalesce(json_extract(p.payload,'$.source_capture.transport.interface'),
                         json_extract(p.payload,'$.source_receipt.transport.interface'),
                         json_extract(p.payload,'$.receipt.transport.interface')) interface
                FROM dashboard_publications p WHERE p.published_at<=? AND p.id=(
                    SELECT max(p2.id) FROM dashboard_publications p2 WHERE p2.key=p.key AND p2.published_at<=?)
                """, (now.isoformat(), now.isoformat())):
                for attempt in attempts:
                    if attempt['dataset'] == row['key'] and attempt['id'] == row['run_id'] and row['interface']:
                        attempt['interface'] = row['interface']
        from .notification_evidence import clean
        for attempt in attempts:
            attempt['reason'] = clean(attempt.get('reason'))
            identity = re.search(r'evidence=([0-9a-f]{64})', attempt['reason'])
            if identity:
                for directory in ('dashboard-inputs', 'quality-inputs', 'tracking-inputs'):
                    path = Path(primary).parent / directory / 'failures' / (identity[1] + '.json')
                    try:
                        if path.stat().st_size > 16384:
                            continue
                        raw = path.read_bytes()
                        record = json.loads(raw)
                        canonical = json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                               separators=(',', ':')).encode()
                        if sha256(canonical).hexdigest() == identity[1] and record.get('series_id') == attempt['dataset']:
                            attempt['source_failure'] = record
                            break
                    except (OSError, ValueError, TypeError):
                        continue
    from .yahoo_cooldown import YahooCooldown
    return {'models': models, 'checks': checks, 'attempts': attempts,
            'cooldown': YahooCooldown(Path(primary).parent / 'provider-state').status(now),
            'policy_version': policy_version()}


def read_groups(primary, now, daily, recent, *, include_timeline=True, archived=False, clocks=None):
    from .incident_history import overview_sources
    now = now.astimezone(UTC)
    with connection(primary, readonly=True) as conn:
        recent = overview_sources(conn,now,recent,include_timeline=include_timeline)
        if daily.get('checked_at') and datetime.fromisoformat(daily['checked_at']) > now and _has(conn,'quality_reports'):
            row = conn.execute("""SELECT run_id,finished_at,json_extract(payload,'$.daily_health') health
                FROM quality_reports WHERE finished_at<=? ORDER BY finished_at DESC,rowid DESC LIMIT 1""",
                (now.isoformat(),)).fetchone()
            daily = {**(_json(row['health'],{}) if row else {}),'run_id':row['run_id'] if row else None}
    incidents = list(daily.get('incidents', []))
    keys = sorted({c['key'] for i in incidents for c in i.get('checks', [])})
    context = read_context(primary, now, daily.get('run_id'), check_keys=keys)
    from .source_revision_receipts import apply_adoptions
    apply_adoptions(context['checks'],recent)
    from .incident_history import (
        ai_history_reader,
        attach_published_quotes,
        current_score_issues,
        merge_brk_input_issue,
    )
    ai_reader = ai_history_reader(primary, now)
    current_score_issues(primary, now, context['models'], incidents, recent, daily.get('run_id'),
                         calendar_rows=daily.get('calendar', []), clocks=clocks, ai_reader=ai_reader)
    groups = build_groups(incidents, recent=recent, now=now, include_timeline=include_timeline, archived=archived, primary=primary, ai_reader=ai_reader,
                          **{k: context[k] for k in ('checks', 'models', 'attempts', 'cooldown')})
    with connection(primary,readonly=True) as conn:
        merge_brk_input_issue(conn, daily.get('run_id'), groups)
        attach_published_quotes(conn,now,groups)
        from .source_notices import verify_repeated_index_reads
        verify_repeated_index_reads(conn, groups, now)
    from .incident_history import apply_source_notices
    from .source_notices import read_source_notices
    groups = apply_source_notices(groups, read_source_notices(primary,now))
    for group in groups:
        group['evidence_report_id'] = daily.get('run_id')
    from .incident_history import attach_score_review_details
    if archived:
        # Diagnostic batches and episode state are mutable. The selected report
        # can establish its own findings, but not a later handling outcome.
        attach_score_review_details(primary, groups, now, expanded=include_timeline)
        return groups
    from .notification_store import state, state_path
    if state_path(primary).exists():
        try:
            with state(primary, readonly=True) as conn:
                batches = [json.loads(r[0]) for r in conn.execute(
                    'SELECT payload FROM batches WHERE day>=? ORDER BY rowid', ((now-timedelta(days=2)).date().isoformat(),))]
            attach_handling(groups, batches)
        except (OSError, ValueError, sqlite3.Error):
            for group in groups:
                group['handling_gap'] = '诊断与修复记录暂不可读取'
    from .quality_episodes import annotate, read_episodes
    episodes = read_episodes(primary)
    groups = annotate(groups, episodes)
    attach_score_review_details(primary, groups, now, expanded=include_timeline, episodes=episodes)
    from .calendar_reviews import attach_dividend_wait
    attach_dividend_wait(daily,groups,now,primary=primary)
    return groups


def diagnosis_state(batch):
    """One batch status; outcome and executed repair are separate facts."""
    from .notification_diagnosis import stage_label
    if batch.get('agent_state'):
        agent = batch['agent_state']
        return {'id': batch['id'], 'summary': agent['summary'], 'details': []}
    diagnosis = batch.get('diagnosis') or {}
    history = batch.get('diagnosis_history') or []
    runtime = batch.get('llm_runtime') or (history[-1] if history else {})
    failures = [h for h in history if h.get('status') in {'failed', 'interrupted'}]
    details = []
    if '自动LLM诊断已关闭' in diagnosis.get('summary', ''):
        summary = '自动诊断已关闭，本批使用程序证据。'
    elif runtime.get('status') in {'failed', 'interrupted'} or failures:
        # Only the latest runtime decides the current outcome; earlier failed
        # rounds remain details after a successful second diagnosis.
        failed = runtime if runtime.get('status') in {'failed', 'interrupted'} else failures[-1]
        reason = failed.get('error') or failed.get('reason') or '具体失败原因未留存'
        if failed.get('status') == 'interrupted':
            reason = '上次诊断中断；' + reason
        if failed.get('failure_code') == 'tool_activity' or '禁止的工具' in reason:
            reason = '结果包含不允许的工具事件，程序已拒收'
        else:
            reason = stage_label(failed.get('stage')) + '未完成：' + human_reason(reason)
        summary = '自动诊断未完成：' + reason + '；本轮没有执行修复建议。'
    elif batch.get('phase') == 'diagnosing' or runtime.get('status') in {'submitted', 'started'}:
        summary = '自动诊断进行中，尚未形成修复结论。'
    elif batch.get('rounds', 0) and diagnosis.get('category') != 'unknown':
        summary = '自动诊断已完成；' + ('实际处理结果见下方记录。' if batch.get('actions') else '本批没有执行修复动作。')
    elif batch.get('rounds', 0):
        summary = '自动诊断未完成：旧记录未保留具体失败原因；本批使用程序证据。'
    else:
        summary = '本批尚未调用自动诊断。'
    if runtime.get('status') == 'completed' and runtime.get('stage') == 'validated':
        summary = '自动诊断已完成；' + ('实际处理结果见下方记录。' if batch.get('actions') else '本批没有执行修复动作。')
    for entry in history:
        detail = '第' + str(entry.get('round', '?')) + '轮 · ' + stage_label(entry.get('stage'))
        if entry.get('finished_at'):
            detail += ' · ' + datetime.fromisoformat(entry['finished_at']).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M（北京时间）')
        if entry.get('error') or entry.get('reason'):
            detail += '：' + human_reason(entry.get('error') or entry.get('reason'))
        types = entry.get('event_counts', {})
        if types:
            detail += '；事件类型 ' + '、'.join(k + '×' + str(v) for k, v in types.items())
        details.append(detail)
    if batch.get('diagnosis_retry_at'):
        details.append('仅在原两轮/30分钟预算内等待一次重试，不增加数据补取额度。')
    return {'id': batch.get('id') or digest([batch.get('market'), batch.get('session')]),
            'summary': summary, 'details': details}


def attach_handling(groups, batches):
    """One shared batch status, with actions still bound to exact incidents."""
    from .notification_evidence import clean
    seen = set()
    for group in groups:
        ids = {m['incident_id'] for m in group['members']}
        handling = list(group.get('handling', []))
        group['processing_note'], group['processing_details'], group['batch_notes'] = '', [], []
        for batch in batches:
            targets = {c.get('target') for c in group.get('checks', [])} - {None}
            targets |= set(group.get('targets', []))
            if targets and batch.get('session') not in targets:
                continue
            diagnosis = batch.get('diagnosis') or {}
            reported = {i['id'] for field in ('evidence', 'diagnosis_evidence')
                        for i in (batch.get(field) or {}).get('incidents', [])}
            note = diagnosis_state(batch)
            if ids & reported and note['id'] not in seen:
                group['batch_notes'].append(note)
                seen.add(note['id'])
            if diagnosis.get('incident_id') in ids:
                if diagnosis.get('category') == 'rate_limit' and '429' in group['cause']:
                    handling.append('LLM复核：确认请求限流，等待冷却后由既有流程重试。')
                else:
                    handling.append('LLM诊断：' + human_reason(diagnosis['summary']))
                if diagnosis.get('uncertainty'):
                    handling.append('尚未确认：' + human_reason(diagnosis['uncertainty']))
                if diagnosis.get('human_action'):
                    handling.append('后续建议：' + human_reason(diagnosis['human_action']))
            for action in batch.get('actions', []):
                if action.get('incident_id') in ids:
                    handling.append('修复结果：' + clean(action.get('message') or action.get('outcome') or '尚未确认'))
        group['handling'] = list(dict.fromkeys(handling))
    return groups
