"""Validate grouping coverage and evidence-backed LLM merge suggestions."""
from copy import deepcopy

from .pipeline import digest


def atom_ids(groups):
    return [(m['incident_id'], m.get('check_key')) for g in groups for m in g['members']]


def valid_groups(groups, expected):
    atoms = atom_ids(groups)
    return (len(atoms) == len(set(atoms)) and set(atoms) == expected
            and len({g['id'] for g in groups}) == len(groups)
            and all(len({c.get('target') for c in g['checks']} - {None}) <= 1 or _same_inspection(g)
                    for g in groups))


def _same_inspection(group):
    """One global run can cover different CN/US sessions, without merging runs."""
    from .inspection_failure import failure_from_checks
    if group.get('kind') != 'inspection' or group.get('grouping', {}).get('basis') != 'same_inspection':
        return False
    runs = []
    for check in group['checks']:
        if check.get('dataset') != 'product' and check.get('rule') != 'inspection_status':
            return False
        failure = failure_from_checks([check]) or {}
        if not failure.get('run_id'):
            return False
        runs.append(failure['run_id'])
    return bool(runs) and len(set(runs)) == 1


def merge_suggestions(groups, suggestions):
    """A merge needs bound evidence and compatible verified failure signatures."""
    result = deepcopy(groups)
    expected = set(atom_ids(groups))
    for proposal in suggestions:
        selected = [g for g in result if g['id'] in set(proposal.get('groups', []))]
        if len(selected) < 2 or len(selected) != len(set(proposal.get('groups', []))):
            continue
        if not set(proposal.get('evidence_ids', [])) >= {i for g in selected for i, _ in atom_ids([g])}:
            continue
        bindings = [g.get('grouping', {}) for g in selected]
        if any(not b.get('receipt') for b in bindings) or len({digest(b['receipt']) for b in bindings}) != 1:
            continue
        signatures = {digest(g.get('grouping', {}).get('signature')) for g in selected}
        targets = {c.get('target') for g in selected for c in g['checks']} - {None}
        if (len(signatures) != 1 or len(targets) > 1 or len({g['source'] for g in selected}) != 1
                or any(g['kind'] in {'protection', 'compatibility', 'quality', 'history'} for g in selected)
                or any(g.get('grouping', {}).get('basis') != 'confirmed_failure' for g in selected)):
            continue
        combined = deepcopy(selected[0])
        combined['id'] = digest(['validated-merge', sorted(g['id'] for g in selected)])
        for field in ('members', 'checks', 'dependencies', 'attempts', 'thresholds', 'timeline'):
            combined[field] = list({digest(v): v for g in selected for v in g.get(field, [])}.values())
        for field in ('datasets', 'assets', 'blocking'):
            combined[field] = sorted({v for g in selected for v in g[field]})
        combined['priority'] = min(g['priority'] for g in selected)
        combined['label'] = '量化评分受阻' if combined['blocking'] else selected[0]['label']
        trial = [g for g in result if g not in selected] + [combined]
        if valid_groups(trial, expected):
            result = trial
    return sorted(result, key=lambda g: (g['priority'], g['source'], g['kind'], g['id']))
