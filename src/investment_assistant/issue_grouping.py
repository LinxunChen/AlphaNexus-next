"""Provider-independent grouping evidence. This module never changes check status.

Equal signatures mean the same observed failure class, not a proven shared
physical root cause. Unknown causes and numeric/protection failures stay local.
"""

import re

from .pipeline import digest

VERSION = 4
_GENERIC = {'', 'unknown', 'unclassified', 'transport', 'capture_failed', 'network_failure', 'http_error'}
_LOCAL = {'invalid_data', 'numeric_mismatch', 'qualification_failed', 'backup_rejected'}


def failure_signature(attempt):
    record = attempt.get('source_failure')
    record = record if isinstance(record, dict) else {}
    # A failed backup does not prove that all series failed in the same way.
    code = record.get('classification') or record.get('code')
    if code in _LOCAL:
        return None
    status = record.get('http_status')
    error = record.get('error_type')
    stage = record.get('stage')
    if type(status) is int and 400 <= status <= 599:
        return ('http', status, stage)
    if error in {'TimeoutError', 'ReadTimeout', 'ConnectTimeout', 'ConnectionError',
                 'ConnectionResetError', 'ConnectionRefusedError', 'YFRateLimitError', 'SSLError', 'gaierror'}:
        return ('exception', error, stage)
    if isinstance(code, str) and code not in _GENERIC and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,79}', code):
        return ('reported_code', code, error, stage)
    # Conservative compatibility adapters for old records with no typed data.
    reason = attempt.get('reason') or ''
    status_match = re.search(r'\bHTTP(?:\s+Error)?\s*[:=]?\s*([45]\d{2})\b', reason, re.I)
    if status_match:
        return ('http', int(status_match[1]), None)
    for error_type in ('YFRateLimitError', 'TimeoutError', 'ReadTimeout', 'ConnectTimeout',
                       'ConnectionResetError', 'ConnectionRefusedError', 'ConnectionError'):
        if re.search(r'\b' + error_type + r'\b', reason):
            return ('exception', error_type, None)
    if 'CSV source identity does not match declared series' in reason:
        return ('reported_code', 'csv_identity', None, None)
    legacy = re.search(r'FRED\[[A-Z0-9]+\] (csv_identity|non_data_html)\b', reason)
    return ('reported_code', legacy[1], None, None) if legacy else None


def current_attempts(attempts, datasets, targets):
    return [a for a in attempts if a['dataset'] in datasets and
            (not a.get('target') or not targets or a['target'] in targets)]


def shared_receipt(attempt):
    """An equal error code is not evidence that two requests failed together."""
    record = attempt.get('source_failure') or {}
    if (record.get('source') == 'futu' and record.get('stage') == 'oauth_refresh'
            and record.get('provider_code') == 'invalid_grant'):
        # This collector uses one quote-only grant. A new generation starts only
        # after publication through the re-authorized source was verified.
        return ('futu_quote_grant',)
    for key in ('request_id', 'publication_id', 'run_id'):
        if record.get(key):
            return key, record[key]
    return ('run_id', attempt['id']) if attempt.get('id') else None


def partition(dataset, kind, attempts, *, check, dependencies=(), subject=None):
    """Produce a stable key plus an auditable basis for automatic grouping."""
    related = current_attempts(attempts, {dataset}, {check.get('target')} - {None})
    failures = [a for a in related if a.get('status') in {'failed', 'interrupted'}]
    if kind in {'freshness', 'collection'} and failures:
        signatures = [failure_signature(a) for a in failures]
        if signatures[0] is not None and all(s == signatures[0] for s in signatures):
            interfaces = {a.get('source_failure', {}).get('api') for a in failures}
            interface = next(iter(interfaces)) if len(interfaces) == 1 else dataset
            receipts = {shared_receipt(a) for a in failures}
            receipt = next(iter(receipts)) if len(receipts) == 1 else None
            return 'failure-' + digest([signatures[0], interface, receipt or dataset]), {
                'basis': 'confirmed_failure', 'signature': signatures[0], 'interface': interface,
                'receipt': receipt, 'version': VERSION}
    return dataset, {'basis': 'individual_evidence', 'version': VERSION}


def failure_label(signature):
    if not signature:
        return None
    family, value, *_ = signature
    if family == 'http':
        return '数据请求被限流（HTTP 429）' if value == 429 else '数据请求失败（HTTP ' + str(value) + '）'
    if family == 'exception':
        return ('数据请求被限流' if value == 'YFRateLimitError' else
                '数据读取超时' if 'Timeout' in value else 'TLS连接失败' if value == 'SSLError' else
                '域名解析失败' if value == 'gaierror' else '连接被拒绝' if value == 'ConnectionRefusedError' else '数据连接失败')
    return {'rate_limit': '接口调用被限流', 'permission': '接口访问权限不足',
            'missing_required_values': '必需输入缺失',
            'provider_rejected': '接口拒绝请求（拒绝原因待确认）',
            'credential_unavailable': '来源凭据不可读取', 'local_file_unavailable': '来源配置文件不可读取',
            'database_locked': '来源缓存数据库被占用', 'source_cooldown': '来源请求处于冷却期',
            'invalid_json': '接口响应不是有效JSON',
            'csv_identity': '返回内容未通过身份校验', 'non_data_html': '来源返回了网页，未返回数据'}.get(value,
            '来源返回内容未通过检查')
