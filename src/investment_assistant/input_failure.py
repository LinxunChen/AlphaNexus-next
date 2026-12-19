"""Bind missing-input consequences only to the same target/model admission."""


def missing_failure(failure, symbol, target):
    return (isinstance(failure, dict) and failure.get('classification') == 'missing_required_values'
            and failure.get('symbol') == symbol and failure.get('target') == target
            and bool(failure.get('missing')))


def bound_failure(check, models, assets):
    actual = check.get('actual')
    actual = actual if isinstance(actual, dict) else {}
    marker = actual.get('blocked_by')
    for symbol in assets:
        model = models.get(symbol, {})
        admission = model.get('admission') or {}
        target = check.get('target')
        if admission.get('status') != 'blocked' or admission.get('target') != target:
            continue
        for reason in admission.get('reasons', []):
            failure = reason.get('source_failure')
            if reason.get('rule') != 'required_inputs' or not missing_failure(failure, symbol, target):
                continue
            version = model.get('version')
            if admission.get('model_version', version) != version:
                continue
            if marker:
                if marker == dict(symbol=symbol, model_version=version, target=target, source_failure=failure):
                    return symbol, failure
                continue
            # Legacy monitors never retained partial snapshots when fetching
            # failed. Empty checks are consequences, not independently bad values.
            legacy = (check.get('rule') == 'freshness' and check.get('source') == str(version)+'必需输入与计算'
                      and actual.get('source_date') is None and actual.get('latest_date') is None
                      and actual.get('value') is None and bool(actual))
            current = (check.get('rule') == 'current_score' and check.get('dataset') == symbol+':model'
                       and check.get('source') == str(version)+'必需输入与计算')
            conditions = actual.get('preconditions') or {}
            research = (check.get('rule') == 'research_observation_integrity'
                        and check.get('status') == 'action' and check.get('dataset') == symbol
                        and actual.get('model_version') == version
                        and bool(model.get('model_definition_id'))
                        and actual.get('model_definition_id') == model['model_definition_id']
                        and (actual.get('quality') or {}).get('standard_id') == 'research-observation-integrity-v1'
                        and set(conditions) == {'identity', 'current_score', 'current_history', 'valid_history'}
                        and conditions['identity'] is True and conditions['valid_history'] is True
                        and conditions['current_score'] is False
                        and type(conditions['current_history']) is bool)
            if current or legacy or research:
                return symbol, failure
    return None
