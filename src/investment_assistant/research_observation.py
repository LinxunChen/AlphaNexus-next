"""Explicit unqualified stage; shares execution, never grants score qualification."""
from datetime import UTC, datetime
from pathlib import Path

from .market_clock import timing
from .pipeline import digest
from .runtime_evidence import in_project
from .score_iteration import read, sha

ROOT = Path(__file__).resolve().parents[2]
STAGE = 'research_observation_unqualified'
INTEGRITY = 'research-observation-integrity-v1'
CONTRACT = ROOT/'research/contracts/research-observation-stage-v1.json'
LABEL = '研究观察 · 未通过正式准入'


def referenced(parent, ref):
    path = (parent/ref['path']).resolve(strict=True)
    if not in_project(path, ROOT) or sha(path) != ref['sha256']:
        raise ValueError('研究观察证据越界或指纹变化')
    return path


def validate_preflight(path, *, now):
    from .observation_models import model_for_version
    from .source_admission import admit_model

    path = Path(path).resolve(strict=True)
    p = read(path)
    if (p.get('schema_version') != 'research-observation-preflight-v1' or p.get('stage') != STAGE
            or p.get('score_qualification') != 'not_granted' or p.get('formal_promotion') is not False):
        raise ValueError('研究观察不能授予正式评分资格')
    if referenced(path.parent, p['contract']) != CONTRACT or p['contract']['sha256'] != sha(CONTRACT):
        raise ValueError('必须采用当前独立研究观察合同')
    model = model_for_version(p['model_version'])
    if model.SYMBOL != p['asset'] or digest(model.definition()) != p['model_definition_id'] or getattr(model,'STAGE',None) != STAGE:
        raise ValueError('研究观察候选/运行定义不匹配')
    artifacts = {key: read(referenced(path.parent, p[key])) for key in [
        'authorization', 'prerequisite', 'reproduction', 'isolated_continuation', 'strategy_review', 'current_snapshot']}
    auth = artifacts['authorization']
    if (auth.get('authorized') is not True or auth.get('stage') != STAGE
            or auth.get('asset') != p['asset'] or auth.get('model_version') != p['model_version']):
        raise ValueError('缺少明确且同范围的用户研究观察授权')
    prerequisite = artifacts['prerequisite']
    if prerequisite.get('asset') != p['asset'] or prerequisite.get('status') not in {
        'structural_blocker', 'finite_budget_complete_no_qualified_mapping', 'limited_research_complete'}:
        raise ValueError('保留共同前置的实际失败/不足，不能手填通过')
    if prerequisite['status'] == 'limited_research_complete' and (
            prerequisite.get('research_only') is not True or prerequisite.get('release_eligible') is not False
            or prerequisite.get('selected') is not None):
        raise ValueError('有限研究原始不足和未授予发布资格必须保留')
    for key in ['reproduction', 'isolated_continuation', 'strategy_review']:
        proof = artifacts[key]
        if proof.get('status') != 'passed' or proof.get('model_definition_id') != p['model_definition_id']:
            raise ValueError('研究观察工程证据不足：' + key)
    controls = artifacts['strategy_review'].get('controls', [])
    if set(controls) != {'hold100', 'fixed75', 'old_score', 'matched_exposure'}:
        raise ValueError('研究观察也须保留四类策略对照')
    from .score_strategy_review import review as strategy_review
    strategy = artifacts['strategy_review']
    paths = [referenced(path.parent, strategy[k]) for k in ['inputs','candidate','old_scores']]
    calculated = strategy_review(*paths, model_definition_id=p['model_definition_id'])
    if calculated != read(referenced(path.parent, strategy['calculation'])):
        raise ValueError('四类策略对照与共同内核重算不符')
    snapshot = artifacts['current_snapshot']
    target = timing(now, getattr(model,'MARKET','CN'))['expected_session']
    model.validate_snapshot(snapshot, target, now)
    admit_model(snapshot, retained_preflight=True)
    return dict(status='research_observation_preflight_passed', asset=p['asset'], stage=STAGE,
                model_version=p['model_version'], model_definition_id=p['model_definition_id'],
                score_qualification='not_granted', formal_promotion=False, target=target,
                preflight_sha256=sha(path), changes_live_state=False, release_completed=False)


def activation_fields(proof, model, now):
    if getattr(model, 'STAGE', None) != STAGE:
        return {}
    path = Path(proof['research_package']).resolve(strict=True)
    checked = validate_preflight(path, now=now)
    if checked['model_definition_id'] != proof['model_definition_id']:
        raise ValueError('研究观察授权包与复现定义不符')
    return dict(stage=STAGE, score_qualification='not_granted', research_package=str(path),
                research_package_sha256=sha(path), stage_contract_sha256=sha(CONTRACT))


def verify_active(admission):
    if admission.get('stage') != STAGE:
        return
    if (admission.get('score_qualification') != 'not_granted'
            or sha(Path(admission['research_package'])) != admission['research_package_sha256']
            or admission['stage_contract_sha256'] != sha(CONTRACT)):
        raise ValueError('研究观察阶段/资格/授权依据变化，暂停采用')


def route(primary, prepared_path, package_path, *, now):
    from .score_release_gate import _quiescent
    from .storage import connection
    from .x0599_runtime import activation_valid, register_observation

    checked = validate_preflight(package_path, now=now)
    _quiescent(primary)
    with connection(Path(prepared_path), readonly=True) as conn:
        activation = activation_valid(conn)
        if (activation['symbol'] != checked['asset'] or activation['model_definition_id'] != checked['model_definition_id']
                or activation.get('stage') != STAGE
                or activation['research_package_sha256'] != checked['preflight_sha256']):
            raise ValueError('准备库与独立研究观察包不匹配')
    register_observation(Path(primary), Path(prepared_path), now=now)
    return dict(checked, changes_live_state=True, route=str(Path(prepared_path).resolve()))


def enrich_asset(asset):
    score = asset.get('score', {})
    if (score.get('explanation') or {}).get('stage') != STAGE:
        return
    score['qualification'] = STAGE
    score['display_interpretation'] = dict(midpoint='5分为算术中心，未验证普通收益含义。',
        description='年线位置25%＋A500历史再投资贡献25%＋中证800市场估值50%；固定排序表达，未通过正式准入。',
        lower_label='模型内吸引力较低', upper_label='模型内吸引力较高')
    from .observation_models import model_for_version
    model = model_for_version(score['model_version'])
    if hasattr(model, 'OBSERVATION_INTERPRETATION'):
        score['display_interpretation'] = dict(model.OBSERVATION_INTERPRETATION)
    asset['research_qualification'] = 'unverified'
    history = asset.get('score_history') or {}
    history['score_qualification'] = 'not_granted'
    if history.get('diagnostics'):
        history['diagnostics'].update(status='unverified', stage=STAGE)
    asset['tracking'].update(stage=STAGE, score_qualification='not_granted')


def inspect(audit, asset):
    score, history, tracking = asset['score'], asset.get('score_history', {}), asset.get('tracking', {})
    target = asset['market_timing']['expected_session']
    points = history.get('points') or []
    identity = (score.get('model_version') == history.get('model_version') == tracking.get('model_version')
                and (score.get('explanation') or {}).get('model_definition_id') == tracking.get('model_definition_id')
                and bool(history.get('archive_id')) and bool(tracking.get('tracking_id')))
    preconditions = dict(identity=identity, current_score=score['status'] == 'current',
        current_history=bool(points and points[-1]['date'] == target and points[-1].get('record_kind') != 'missing'),
        valid_history=bool(points) and all(
            (p.get('record_kind') == 'missing' and p.get('score') is None and p['date'] < target)
            or (isinstance(p.get('score'), (float, int)) and 0 <= p['score'] <= 10) for p in points))
    complete = all(preconditions.values())
    actual = dict(model_version=score.get('model_version'), model_definition_id=tracking.get('model_definition_id'),
                  tracking_id=tracking.get('tracking_id'), archive_id=history.get('archive_id'),
                  end=points[-1]['date'] if points else None, stage=STAGE, score_qualification='not_granted',
                  preconditions=preconditions,
                  historical_missing_dates=[p['date'] for p in points if p.get('record_kind') == 'missing'],
                  quality=dict(standard_id=INTEGRITY, status='passed' if complete else 'failed',
                               scope='record/identity/current computation integrity only; ordinary-score qualification NOT granted'))
    audit.add(asset['symbol'], 'research_observation', 'research_observation_integrity', 'pass' if complete else 'action',
              actual, dict(integrity_standard=INTEGRITY, score_qualification='not_granted'),
              assets=[asset['symbol']], source=LABEL, period=target,
              impact='研究观察运行完整性；不授予普通机会评分资格')


def check_release_evidence(path, *, root=ROOT):
    """Eight engineering gates, with a deliberately distinct unqualified identity."""
    path, root = Path(path).resolve(strict=True), Path(root).resolve(strict=True)
    value = read(path)
    if (not in_project(path, root) or value.get('schema_version') != 'research-observation-release-v1'
            or value.get('stage') != STAGE or value.get('quality_standard') != INTEGRITY
            or value.get('score_qualification') != 'not_granted' or value.get('formal_promotion') is not False):
        raise ValueError('研究观察工程验收不能授予普通评分资格')
    def evidence(ref):
        return referenced(path.parent, ref)
    gates = ('reproduction','current_admission','isolated_continuation','live_scoring',
             'automatic_monitor','simulation','presentation','preservation_rollback')
    for name in gates:
        gate = value['gates'][name]
        if gate.get('status') != 'passed' or not gate.get('evidence'):
            raise ValueError('研究观察工程门禁未完成：'+name)
        for ref in gate['evidence']:
            evidence(ref)
    checked = validate_preflight(evidence(value['preflight']), now=datetime.fromisoformat(value['completed_at']))
    for key in ['asset','model_version','model_definition_id','stage','score_qualification']:
        if checked[key] != value[key]:
            raise ValueError('验收与预检身份不符：'+key)
    automatic = value['gates']['automatic_monitor']
    report, tick = [read(evidence(automatic[k])) for k in ['report','worker_tick']]
    if report.get('scheduled') is not True or tick.get('mode') != 'scheduled' or not isinstance(tick.get('pid'),int):
        raise ValueError('须由真实scheduled worker完成巡检')
    start, end, report_end = [datetime.fromisoformat(s) for s in [tick['started_at'],tick['finished_at'],report['finished_at']]]
    if not datetime.fromisoformat(value['started_at']) <= start <= report_end <= end <= datetime.now(UTC):
        raise ValueError('巡检/worker不在本次完成时段')
    if report.get('execution_status') != 'complete' or report['targets'][value['market']]['expected_session'] != value['target']:
        raise ValueError('巡检执行/目标期未完成')
    identity = dict(model_version=value['model_version'],model_definition_id=value['model_definition_id'],tracking_id=value['tracking_id'])
    matches = []
    for c in report['checks']:
        a = c.get('actual') or {}
        if not isinstance(a,dict):
            continue
        if (c.get('evaluated_in_run') is True and c.get('status') == 'pass'
                and c.get('rule') == 'research_observation_integrity'
                and all(a.get(k)==v for k,v in identity.items()) and a.get('end')==value['target']
                and a.get('stage')==STAGE and a.get('score_qualification')=='not_granted'
                and (a.get('quality') or {}).get('standard_id')==INTEGRITY):
            matches.append(c)
    if not matches:
        raise ValueError('缺少同版本研究观察运行完整性检查')
    for field in ['archive','daily_originals','month_end_signals','mature_outcomes']:
        if not any(c.get('dataset')=='score-effect:'+value['asset'] and c.get('field')==field
                   and c.get('status')=='pass' and c.get('evaluated_in_run') is True
                   and isinstance(c.get('actual'),dict) and all(c['actual'].get(k)==v for k,v in identity.items())
                   for c in report['checks']):
            raise ValueError('缺少本版本自动效果检查：'+field)
    result = tick.get('payload',{}).get(value['asset'],{})
    if result.get('status') not in {'complete','already_attempted'} or result.get('tracking',{}).get('status') not in {'complete','already_recorded'}:
        raise ValueError('真实worker评分/账户链路未完成')
    return dict(status='passed',stage=STAGE,asset=value['asset'],gates=list(gates),
                score_qualification='not_granted',formal_promotion=False,
                meaning='engineering observation release only; not financial qualification')
