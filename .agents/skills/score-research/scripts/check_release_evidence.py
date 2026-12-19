"""Read-only release coverage and recomputed score objective; no source certification."""
import argparse
import hashlib
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
GATES = ('reproduction', 'current_admission', 'isolated_continuation', 'live_scoring',
         'automatic_monitor', 'simulation', 'presentation', 'preservation_rollback')


def _stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('aware evidence time required')
    return stamp


def validate(manifest_path, *, root=ROOT, historical=False):
    """Require substantive review separately; this guard prevents omitted/mixed evidence."""
    manifest_path = Path(manifest_path).resolve(strict=True)
    root = Path(root).resolve(strict=True)
    if not manifest_path.is_relative_to(root):
        raise ValueError('release manifest must be inside the project')
    value = json.loads(manifest_path.read_text())
    if value.get('schema_version') == 'research-observation-release-v1':
        sys.path.insert(0, str(ROOT / 'src'))
        from investment_assistant.research_observation import check_release_evidence
        return check_release_evidence(manifest_path, root=root)
    revision = {f'score-observation-release-v{i}': i for i in range(1, 9)}.get(value.get('schema_version'))
    if revision is None:
        raise ValueError('unsupported release evidence schema')
    if revision < 8 and not historical:
        raise ValueError('正式晋升须提供 v8 工程清单及已批准的 v3 晋升报告；旧清单请使用 --historical')
    for key in ('asset', 'model_version', 'model_definition_id', 'tracking_id', 'quality_standard', 'target'):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ValueError('release identity missing: '+key)
    date.fromisoformat(value['target'])
    if value.get('market') not in {'US', 'CN'}:
        raise ValueError('explicit supported market required')
    started = _stamp(value['started_at'])
    if started > datetime.now(UTC):
        raise ValueError('future release start')

    def evidence(reference):
        path = (manifest_path.parent/reference['path']).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError('evidence must be a project file')
        if hashlib.sha256(path.read_bytes()).hexdigest() != reference['sha256']:
            raise ValueError('evidence fingerprint mismatch: '+str(path.relative_to(root)))
        return path

    gates = value.get('gates', {})
    for name in GATES:
        gate = gates.get(name, {})
        if gate.get('status') != 'passed' or not gate.get('evidence'):
            raise ValueError('release gate incomplete: '+name)
        for reference in gate['evidence']:
            evidence(reference)
    automatic = gates['automatic_monitor']
    report = json.loads(evidence(automatic['report']).read_text())
    tick = json.loads(evidence(automatic['worker_tick']).read_text())
    if report.get('scheduled') is not True or tick.get('mode') != 'scheduled':
        raise ValueError('manual/page evidence cannot replace scheduled monitoring')
    if not isinstance(tick.get('pid'), int) or tick['pid'] <= 0:
        raise ValueError('actual worker identity required')
    tick_start, tick_end = _stamp(tick['started_at']), _stamp(tick['finished_at'])
    report_end = _stamp(report['finished_at'])
    if not started <= tick_start <= report_end <= tick_end <= datetime.now(UTC):
        raise ValueError('automatic evidence is outside the completed release worker interval')
    if report['targets'][value['market']]['expected_session'] != value['target']:
        raise ValueError('automatic report target differs')
    matches = []
    for check in report.get('checks', []):
        actual = check.get('actual')
        if not isinstance(actual, dict) or value['asset'] not in check.get('assets', []):
            continue
        quality = actual.get('quality') or {}
        definition = actual.get('model_definition_id', report.get('model_definition_id'))
        if (check.get('status') == 'pass' and check.get('evaluated_in_run') is True
                and actual.get('model_version') == value['model_version']
                and actual.get('tracking_id') == value['tracking_id']
                and definition == value['model_definition_id']
                and check.get('target') == value['target'] and actual.get('end') == value['target']
                and quality.get('standard_id') == value['quality_standard'] and quality.get('status') == 'passed'):
            matches.append(check)
    if not matches:
        raise ValueError('no executed same-version current score-quality check in automatic report')
    if revision >= 2:
        handoff = json.loads(evidence(value['handoff']).read_text())
        for key in ('asset', 'model_version', 'model_definition_id', 'tracking_id'):
            if handoff.get(key) != value[key]:
                raise ValueError('handoff identity differs: ' + key)
        required = ('model', 'input_contract', 'training_review', 'score_meaning', 'evaluation', 'effect_archive', 'rollback')
        for key in required:
            evidence(handoff['artifacts'][key])
        if 3 <= revision <= 7:
            sys.path.insert(0, str(ROOT / 'src'))
            if revision == 7:
                from investment_assistant.score_meaning_v7 import QUALITY, verify_artifact
            elif revision == 6:
                from investment_assistant.score_meaning_v6 import QUALITY, verify_artifact
            elif revision == 5:
                from investment_assistant.score_meaning_v5 import QUALITY, verify_artifact
            elif revision == 4:
                from investment_assistant.score_meaning_v4 import QUALITY, verify_artifact
            else:
                from investment_assistant.score_meaning_v2 import QUALITY, verify_artifact
            if value['quality_standard'] != QUALITY:
                raise ValueError('release quality standard differs from the declared acceptance version')
            meaning_path = evidence(handoff['artifacts']['score_meaning'])
            checked = verify_artifact(meaning_path, value['asset'], value['model_definition_id'], root=root)
            if revision >= 4 and checked['definition'].get('sampling_role') != 'primary':
                raise ValueError('an auxiliary acceptance cannot replace primary release qualification')
            if revision >= 5 and checked['usage_scope']['unsupported_regions']:
                raise ValueError('automatic release requires supported score regions')
            if revision >= 4 and checked['definition']['market'] != value['market']:
                raise ValueError('score acceptance market differs from release')
            if revision == 7:
                from investment_assistant.score_meaning_v2 import _inputs
                from investment_assistant.score_phase_coverage import validate as validate_cohort

                _, inputs = _inputs(meaning_path.parent / 'plan.json', ('outcomes',))
                coverage = validate_cohort(checked['definition'], inputs['outcomes'], 'month_end')
        evidence(handoff['daily_signal_review'])
        if not all(key in handoff['claims'] for key in ('historical_research', 'native_evidence', 'historical_pit', 'independent_evidence')):
            raise ValueError('handoff must separate research and evidence claims')
        checks = [c for c in report['checks'] if c.get('dataset') == 'score-effect:' + value['asset']
                  and c.get('rule') == 'effect_evidence' and c.get('evaluated_in_run') is True
                  and all((c.get('actual') or {}).get(key) == value[key]
                          for key in ('model_version', 'model_definition_id', 'tracking_id'))]
        for field in ('archive', 'daily_originals', 'month_end_signals', 'mature_outcomes'):
            if not any(c.get('field') == field and c.get('status') == 'pass' for c in checks):
                raise ValueError('missing same-version effect monitor check: ' + field)
        if not any(c.get('field') == 'forward_performance' and c.get('status') in ('pass', 'limit') for c in checks):
            raise ValueError('forward performance evidence boundary missing')
    payload = tick['payload']
    if not any(r.get('run_id') == report['run_id'] for r in payload.get('quality', [])):
        raise ValueError('worker did not record this automatic report')
    contexts = [payload, payload.get(value['asset'], {})]
    if not any(c.get('tracking', {}).get('tracking_id') == value['tracking_id']
               and c['tracking'].get('status') in {'complete', 'already_recorded'}
               and (c.get('daily_status') == 'complete' or c.get('status') in {'complete', 'already_attempted'})
               for c in contexts):
        raise ValueError('worker scoring/account completion not bound to this release')
    result = {'status': 'passed', 'scope': 'evidence coverage, fingerprints, scheduled binding and recomputed versioned score acceptance',
            'historical_audit': historical, 'new_release_eligible': not historical and revision == 8,
            'asset': value['asset'], 'model_version': value['model_version'], 'target': value['target'],
            'gates': list(GATES), 'automatic_report_id': report['run_id'], 'worker_tick_id': tick['id'],
            'deferred': value.get('deferred', [])}
    if revision == 8:
        sys.path.insert(0, str(ROOT / 'src'))
        from investment_assistant.score_promotion_acceptance import validate_promotion

        result['promotion_report_id'] = validate_promotion(value, handoff, matches, evidence, started)
    if revision == 7:
        from investment_assistant.score_history_standard import concentration_review, economic_ratings, standard

        daily = checked['distribution_review']['full_period']
        result['assessment_standard'] = standard()['standard_id']
        result['ratings'] = economic_ratings(checked['quality_checks'])
        result['mature_month_end_samples'] = coverage['mature_n']
        result['distribution_review'] = dict(
            n=daily['n'], interval=daily['most_crowded_interval'],
            concentration=concentration_review(daily['maximum_sliding_interval_mass']),
            integrity=checked['checks']['integrity'], investigation=checked['checks']['distribution_investigation'])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--historical', action='store_true', help='read-only audit of old releases; never grants new-release eligibility')
    args = parser.parse_args()
    try:
        result = validate(args.manifest, historical=args.historical)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(json.dumps({'status': 'incomplete', 'reason': str(exc)}, ensure_ascii=False))
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
