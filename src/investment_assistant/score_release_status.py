"""Read an existing release's evidence without regrading it under new standards."""

import hashlib
import json
import sqlite3
from pathlib import Path

from .runtime_evidence import in_project, project_relative

GATES = ('reproduction', 'current_admission', 'isolated_continuation', 'live_scoring',
         'automatic_monitor', 'simulation', 'presentation', 'preservation_rollback')
SCHEMAS = {f'score-observation-release-v{i}' for i in range(1, 9)} | {'research-observation-release-v1'}


def read_acceptance(asset, *, root):
    """Evidence coverage only; the original substantive acceptance remains frozen."""
    if (asset.get('score') or {}).get('qualification') == 'research_reference':
        return None
    symbol = asset['symbol']
    root = Path(root).resolve()
    directory = 'QQQ' if symbol == 'QQQM' else symbol
    path = root / 'research/assets' / directory / 'deployment.json'
    if not path.exists():
        return None
    identity = dict(asset=symbol, **{k: (asset.get('tracking') or {}).get(k)
                                   for k in ('model_version', 'model_definition_id', 'tracking_id')})
    try:
        deployment = json.loads(path.read_text())
        # Older deployment notes may predate full manifests. Their verified
        # display review is still shown separately, without inventing eight gates.
        if not all(deployment.get(k) for k in identity):
            return None
        if any(deployment[k] != v or not v for k, v in identity.items()):
            raise ValueError('deployment differs from current model/account')
        if (asset.get('score') or {}).get('model_version') != identity['model_version']:
            raise ValueError('displayed score differs from release')
        history_version = (asset.get('score_history') or {}).get('model_version')
        if history_version and history_version != identity['model_version']:
            raise ValueError('displayed history differs from release')

        def evidence(reference, parent):
            item = (parent / reference['path']).resolve(strict=True)
            if not in_project(item, root) or not item.is_file():
                raise ValueError('release evidence outside project')
            if reference.get('sha256'):
                with item.open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != reference['sha256']:
                        raise ValueError('release evidence fingerprint changed')
            return item

        reference = deployment.get('release_evidence') or deployment['evidence']
        if isinstance(reference, str):
            reference = dict(path=reference)
        manifest_path = evidence(reference, root)
        manifest = json.loads(manifest_path.read_text())
        if manifest.get('schema_version') not in SCHEMAS or any(manifest.get(k) != v for k, v in identity.items()):
            raise ValueError('release manifest identity differs')
        if manifest['schema_version'] == 'score-observation-release-v8':
            from .score_promotion_report import get_report
            handoff = json.loads(evidence(manifest['handoff'], manifest_path.parent).read_text())
            ledger = evidence(handoff['promotion']['ledger'], manifest_path.parent)
            report = get_report(ledger, manifest['promotion_report_id'])
            if (not report or manifest['quality_standard'] != report['standard_id'] or not report['approval']
                    or report['report_kind'] != 'formal_candidate' or report['decision'] not in {'eligible','timing_eligible'}
                    or (report['decision'] == 'timing_eligible' and manifest.get('stage') != report['timing_policy']['stage'])
                    or any(report[key] != identity[key] for key in ('asset','model_version','model_definition_id'))):
                raise ValueError('release lacks bound approved report')
        verified = set()
        for name in GATES:
            gate = manifest['gates'][name]
            if gate.get('status') != 'passed' or not gate.get('evidence'):
                raise ValueError('release gate incomplete')
            for item in gate['evidence']:
                key = (item['path'], item['sha256'])
                if key not in verified:
                    evidence(item, manifest_path.parent)
                    verified.add(key)
        unqualified = manifest.get('stage') == 'research_observation_unqualified'
        actual_stage = (asset.get('tracking') or {}).get('stage')
        if unqualified != (actual_stage == 'research_observation_unqualified'):
            raise ValueError('release stage differs')
        return dict(status='passed', label='观察上线验收通过' if unqualified else '上线验收通过',
                    quality_standard=manifest['quality_standard'], stage=manifest.get('stage'),
                    evidence=str(project_relative(manifest_path, root)),
                    scope='按该版本上线时的冻结标准验收；不授予新版研究或独立前瞻资格')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return dict(status='unverified', label='上线资料待核验',
                    reason='上线验收资料的版本、覆盖或完整性待核验；不表示该版本从未检查。')
