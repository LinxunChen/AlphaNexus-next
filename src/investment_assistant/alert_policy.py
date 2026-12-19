"""One business-impact allowlist for stored projections, Web and notifications.

Check verdicts and model/source admission remain authoritative. This policy only
decides which verified consequences warrant a notification or a visible group.
"""
from copy import deepcopy

from .incident_facts import SCOPES, incident_facts
from .pipeline import digest

VERSION = 2
CAUSES = {'source_acquisition': '来源与获取问题', 'local_processing': '本地处理与运行问题',
          'undetermined': '尚未定位'}
DELIVERIES = {'push', 'digest', 'silent'}
SCORE_RULES = {'current_score', 'publication_admission', 'score_quality_v2', 'research_observation_integrity'}


def source_failures(group):
    records = [a.get('source_failure') for a in group.get('attempts', []) if a.get('status') in {'failed', 'interrupted'}]
    grouping = group.get('grouping') or {}
    if grouping.get('basis') == 'bound_missing_inputs':
        # The grouper has already matched this receipt to the current model's
        # blocked admission. Keep that evidence through Web/Push projection.
        records.append(grouping.get('failure'))
    for check in group.get('checks', []):
        evidence = check.get('evidence')
        if isinstance(evidence, dict):
            records.append(evidence.get('failure'))
        actual = check.get('actual')
        if isinstance(actual, dict):
            records.append(actual.get('source_failure'))
    return [r for r in records if isinstance(r, dict)]


def confirmed_failure(group):
    from .issue_grouping import failure_signature
    signatures = [failure_signature({'source_failure': r}) for r in source_failures(group)]
    signatures += [failure_signature(a) for a in group.get('attempts', [])
                   if a.get('status') in {'failed', 'interrupted'} and not a.get('source_failure')]
    return signatures[0] if signatures and signatures[0] and all(s == signatures[0] for s in signatures) else None


def policy_for(group):
    facts = incident_facts(group)
    scopes = facts['scopes']
    delivery = ('silent' if not facts['visible'] else 'push' if facts['action'] else 'digest')
    return {'version': VERSION, 'scopes': scopes, 'scope': scopes[0] if scopes else None, 'delivery': delivery,
            'reason': facts['action_id'] or ('score_unreliable' if 'score' in scopes else
                         'dashboard_data' if 'dashboard' in scopes else 'impact_unverified')}


def root_for(group):
    if notice := group.get('source_notice'):
        return {'category':'source_acquisition' if notice['failure_evidence'] else 'undetermined',
                'source':notice['source'], 'interfaces':[notice['scope']], 'datasets':notice['datasets'],
                'confirmed':bool(notice['failure_evidence'])}
    from .inspection_failure import failure_from_checks
    from .issue_explanations import implementation_files
    local = failure_from_checks(group.get('checks', []))
    files = implementation_files(group.get('checks', []))
    review = any(isinstance(c.get('actual'), dict) and c['actual'].get('display_review_failure')
                 for c in group.get('checks', []))
    if local or files or review or group.get('program_review_pending') or group.get('grouping', {}).get('basis') == 'same_inspection':
        category = 'local_processing'
    else:
        category = 'source_acquisition' if confirmed_failure(group) else 'undetermined'
        if any(r.get('classification') in
               {'credential_unavailable', 'local_file_unavailable', 'database_locked'}
               for r in source_failures(group)):
            category = 'local_processing'
    apis = sorted({r['api'] for r in source_failures(group) if r.get('api')})
    sources = {r['source'] for r in source_failures(group) if r.get('source')}
    return {'category': category, 'source': next(iter(sources)) if len(sources) == 1 else group['source'], 'interfaces': apis,
            'datasets': list(group.get('datasets', [])), 'confirmed': category != 'undetermined'}


def decorate(groups):
    for group in groups:
        group['incident'] = incident_facts(group)
        group['alert'] = policy_for(group)
        group['root_cause'] = root_for(group)
    return groups


def visible_groups(groups, *, exception=False):
    """Merge a shared incident across market packets without merging unknowns."""
    merged = {}
    for original in groups:
        policy = policy_for(original)
        if policy['delivery'] == 'silent' or (exception and policy['delivery'] != 'push'):
            continue
        group = deepcopy(original)
        grouping = group.get('grouping', {})
        if grouping.get('basis') == 'confirmed_failure':
            identity = incident_anchor(group)
        elif grouping.get('basis') == 'implementation_change':
            from .issue_explanations import implementation_files
            identity = digest([group['source'], implementation_files(group['checks'])])
        else:
            identity = group['id']
        if identity not in merged:
            merged[identity] = group
        else:
            prior = merged[identity]
            for key in ('assets', 'datasets', 'blocking', 'episode_ids'):
                prior[key] = sorted(set(prior.get(key, [])) | set(group.get(key, [])))
            for key in ('checks', 'members', 'dependencies', 'attempts', 'thresholds', 'timeline'):
                prior[key] = list({digest(v): v for v in [*prior.get(key, []), *group.get(key, [])]}.values())
            prior['priority'] = min(prior.get('priority', 2), group.get('priority', 2))
            if 'open_dashboard_fields' in group:
                prior['open_dashboard_fields'] = sorted(set(prior.get('open_dashboard_fields', [])) | set(group['open_dashboard_fields']))
            prior.setdefault('verified_scores', {}).update(group.get('verified_scores', {}))
            if group.get('user_action_id'):
                prior.update(user_action_id=group['user_action_id'], action_generation=group.get('action_generation'))
            times = [s for s in (prior.get('observed_since'),group.get('observed_since')) if s]
            if times:
                prior['observed_since'] = min(times)
    # The grouper already binds a score consequence to its evidenced source
    # failure. A second group may block the same asset for an independent reason.
    result = decorate(list(merged.values()))
    return sorted(result, key=lambda g: (not g['incident']['action'], 'score' not in g['incident']['scopes'],
        not g['incident']['pending'], -len(g['incident']['score_assets']), -len(g['incident']['dashboard_fields']), g['id']))


def incident_anchor(group):
    for check in group.get('checks', []):
        actual = check.get('actual')
        gap = actual.get('current_gap') if isinstance(actual, dict) and check.get('rule') == 'ai_input_qualification' else None
        if gap and not gap.get('unverified'):
            identity = ['required-ai-qualification', group['assets'], sorted(gap['fields']), gap.get('last_grant_end')]
            if problem := gap.get('review_problem'):
                identity.extend([problem.get('reason'), problem.get('fields')])
            return 'incident-' + digest(identity)
    if group.get('action_generation'):
        return 'incident-' + digest(['authorization', group['source'], group['action_generation']])
    grouping = group.get('grouping', {})
    if grouping.get('basis') == 'confirmed_failure':
        return 'incident-' + digest(['source-incident', group['source'], grouping.get('signature'), grouping.get('interface'),
                                     grouping.get('receipt') or sorted(group.get('datasets', []))])
    if grouping.get('basis') == 'implementation_change':
        from .issue_explanations import implementation_files
        return 'incident-' + digest(['implementation-incident', group['source'], implementation_files(group['checks'])])
    return 'incident-' + group.get('stable_id', digest(['stable-display', group['source'], group['kind'], sorted(group['datasets'])]))


def concrete_title(group):
    from .asset_catalog import DATASETS
    from .asset_labels import asset_label
    from .issue_explanations import _problem_title, implementation_files, source_name
    from .issue_grouping import failure_label

    title = _problem_title(group)
    if implementation_files(group.get('checks', [])) or group.get('program_review_pending'):
        assets = sorted(set(group.get('blocking') or group.get('assets', [])))
        who = asset_label(assets[0]).split('（', 1)[0] if len(assets) == 1 else str(len(assets)) + '个标的'
        return who + '量化评分暂停，程序更新后的结果尚未核对'
    if title == '估值数据仍是上一期':
        metrics = list(dict.fromkeys(DATASETS.get(k, {}).get('label', k) for k in group['datasets']))
        title = '、'.join(metrics) + '数据日期未推进'
    signature = confirmed_failure(group)
    if signature:
        title = failure_label(signature)
    source = source_name(root_for(group)['source'])
    if group['source'] not in {'程序检查', '公共评分实现'} and not title.startswith(source):
        title = source + ' · ' + title
    if not root_for(group)['confirmed'] and '待' not in title and '未更新' not in title and '上一期' not in title:
        title += '（原因待确认）'
    return title


def headline(groups):
    groups = visible_groups(groups)
    if not groups:
        return None
    group = groups[0]
    title = '【' + SCOPES.get(group['alert']['scope'], '影响待核') + '】' + concrete_title(group)
    blocked = sorted(set(group.get('blocking', [])))
    if blocked and '评分暂停' not in title:
        title += '；' + (str(len(blocked)) + '个标的' if len(blocked) > 2 else '、'.join(blocked)) + '量化评分暂停'
    if len(groups) > 1:
        title += '（另' + str(len(groups) - 1) + '项）'
    return title


def impact_for(group):
    """Only wider scoring harm or a newly evidenced user action merits re-alert."""
    policy = policy_for(group)
    assets = (group.get('blocking') or [d['symbol'] for d in group.get('dependencies', [])]
              or group.get('assets', [])) if policy['scope'] == 'score' else []
    actions = sorted({r['classification'] for r in source_failures(group)
        if r.get('classification') in
        {'permission', 'credential_unavailable', 'local_file_unavailable'}})
    return {'score_assets': sorted(set(assets)), 'actions': actions, 'scope': policy['scope']}


def snapshot_impacts(conn, evidences):
    import json
    episodes = [json.loads(r[0]) for r in conn.execute('SELECT payload FROM quality_episodes')]
    snapshot = {}
    for evidence in evidences:
        from .market_notification_presentation import _groups
        for group in visible_groups(_groups(evidence)):
            keys = {c.get('key') for c in group.get('checks', [])}
            for episode in episodes:
                if episode['market'] == evidence['market'] and episode.get('check_key') in keys and episode['status'] != 'recovered':
                    snapshot[episode['id']] = impact_for(group)
    return snapshot


def escalated(previous, group):
    if previous is None:
        return False  # Legacy notifications/baselines never become fresh alerts.
    current = impact_for(group)
    return bool(set(current['score_assets']) - set(previous.get('score_assets', [])) or
                set(current['actions']) - set(previous.get('actions', [])))


def read_notification_snapshot(primary, anchor):
    """A disappeared active item never becomes a fabricated recovery receipt."""
    import json
    import re

    from .notification_store import state, state_path
    if not re.fullmatch(r'incident-[0-9a-f]{64}', anchor or '') or not state_path(primary).exists():
        return None
    with state(primary, readonly=True) as conn:
        for row in conn.execute("SELECT day,payload FROM messages WHERE status IN ('accepted','ambiguous','sending') ORDER BY rowid DESC"):
            payload = json.loads(row['payload'])
            packets = payload.get('evidences', []) + [b['evidence'] for b in payload.get('batches', [])]
            for packet in packets:
                for group in packet.get('issue_groups') or []:
                    if incident_anchor(group) == anchor:
                        return {'group': group, 'day': row['day']}
    return None
