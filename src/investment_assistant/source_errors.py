"""Structured acquisition failures; never include URLs, credentials or raw messages."""
import re
from datetime import datetime
from typing import Any


class SourceReadError(RuntimeError):
    raw_rows: list[dict]
    def __init__(self, evidence, *, message=None):
        self.evidence = evidence
        # Optional text is an adapter-authored explanation, never a provider body.
        super().__init__(message or '来源读取未完成：' + evidence['classification'])


def provider_rejection(code, message):
    """Extract a known rejection category, not arbitrary provider text."""
    text = str(message)
    quota = re.search(r'每分钟.{0,20}?(\d+)\s*次', text)
    classification = ('rate_limit' if quota or any(w in text for w in ('频率', '频次', '稍后再试'))
                      else 'permission' if any(w in text for w in ('权限', 'token', 'Token', '授权')) else 'provider_rejected')
    result = {'stage': 'provider', 'classification': classification,
              'provider_code': code if type(code) is int else None,
              'retryable': classification == 'rate_limit'}
    if classification == 'rate_limit':
        result['retry_after_seconds'] = 60
    if classification != 'rate_limit':
        lowered = text.lower()
        for reason, words in (('expired', ('过期','到期','expired')), ('revoked',('撤销','revoked')),
                              ('entitlement', ('无权限','没有权限','无权','缺少权限','insufficient scope','not entitled'))):
            if any(word in lowered for word in words):
                result.update(classification='permission',provider_reason=reason,retryable=False)
                break
    if quota:
        result['quota_per_minute'] = int(quota.group(1))
    return result


def failure_detail(exc):
    """Safe structured errors are owned by adapters; generic exceptions lose text."""
    if isinstance(exc, SourceReadError):
        return dict(exc.evidence)
    chain, seen = [], set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        inner = getattr(current, 'reason', None)
        current = current.__cause__ or (inner if isinstance(inner, BaseException) else None) or current.__context__
    names = [type(e).__name__ for e in chain]
    for error in chain:
        if isinstance(error, SourceReadError):
            return {**error.evidence, 'error_chain': names}
    cn_validation = {
        'Tushare price/factor history differs': ('calendar', 'daily_factor_dates', True),
        '仪表盘行情分段回执身份、字段或摘要不符': ('identity', 'receipt_mismatch', False),
        'Tushare fund daily/factor dates do not match full native trading calendar': ('calendar', 'daily_factor_dates', True),
        'Tushare fund identity mismatch': ('records', 'fund_identity_mismatch', False),
        'Tushare duplicate fund date': ('records', 'duplicate_date', False),
        'Tushare duplicate chunk date': ('records', 'duplicate_chunks', False),
        'Tushare response outside requested interval': ('records', 'response_date_range', False),
        'Tushare invalid or possibly truncated response': ('records', 'truncated_or_invalid_rows', False),
        'Tushare nonpositive or nonfinite price/factor': ('values', 'invalid_numeric_value', False),
    }
    credentials = {'configured FRED API credential unavailable', 'configured source credential unavailable', 'required source credential not configured',
                   'configured Tushare reference unavailable',
                   'configured Lixinger credential unavailable; check authorized file',
                   '富途长期授权不可读取，请运行futu-authorize；钥匙串需已解锁'}
    for error in chain:
        if str(error) in credentials:
            return {'stage': 'configuration', 'classification': 'credential_unavailable', 'retryable': False,
                    'error_type': type(error).__name__, 'error_chain': names}
        if isinstance(error, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)):
            return {'stage': 'configuration', 'classification': 'local_file_unavailable', 'retryable': False,
                    'error_type': type(error).__name__, 'error_chain': names}
        if str(error) in cn_validation:
            stage, classification, retryable = cn_validation[str(error)]
            return {'source': 'tushare', 'stage': stage, 'classification': classification,
                    'retryable': retryable, 'error_type': type(error).__name__, 'error_chain': names}
    for error in chain:
        retry_at = getattr(error, 'retry_at', None)
        if retry_at:
            try:
                if datetime.fromisoformat(retry_at).tzinfo:
                    return {'stage': 'cooldown', 'classification': 'source_cooldown',
                            'retry_at': retry_at, 'retryable': True,
                            'network_attempted': bool(getattr(error, 'network_attempted', True)),
                            'error_type': type(error).__name__, 'error_chain': names}
            except (ValueError, TypeError):
                pass  # Never persist arbitrary exception attributes as a timestamp.
    root = chain[-1]
    busy = any(type(e).__name__ == 'OperationalError' and str(e).lower() in {
        'database is locked', 'database table is locked'} for e in chain)
    transport = any(isinstance(e, OSError) for e in chain)
    result: dict[str, Any] = {'stage': 'source_cache' if busy else 'fetch',
              'classification': 'database_locked' if busy else 'transport' if transport else 'unclassified',
              'error_type': type(root).__name__, 'error_chain': names,
              'retryable': busy or transport or (isinstance(exc, RuntimeError) and not isinstance(root, ValueError))}
    for error in chain:
        code = getattr(error, 'code', None)
        if type(code) is int and 100 <= code <= 599:
            result['http_status'] = code
            if code == 429:
                from datetime import UTC

                from .yahoo_cooldown import retry_after_deadline
                now = datetime.now(UTC)
                until = retry_after_deadline(error, now)
                result.update(classification='rate_limit', retry_after_seconds=60, retryable=True)
                if until:
                    result.update(retry_at=until.isoformat(),retry_after_seconds=max(0,int((until-now).total_seconds())))
            elif code >= 400:
                result['retryable'] = code >= 500
            break
    return result
