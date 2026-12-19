"""Cron payloads use API field names and require an unchanged configuration readback."""
import copy
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / '.agents/skills/alphanexus-next-data-quality/scripts/automation_config.py'


def helper():
    spec = importlib.util.spec_from_file_location('automation_config', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config():
    return {'version': 1, 'id': 'test-cron', 'kind': 'cron', 'name': 'Weekly review',
            'prompt': 'Read-only review', 'status': 'ACTIVE', 'rrule': 'old',
            'model': 'configured-model', 'reasoning_effort': 'high', 'execution_environment': 'local',
            'target': {'type': 'project', 'project_id': 'project-id'}, 'cwds': ['/test/project'],
            'created_at': 1, 'updated_at': 2}


def test_payload_maps_project_and_keeps_directory_for_readback_only():
    module = helper()
    original = config()
    before = copy.deepcopy(original)
    rrule = 'FREQ=HOURLY;INTERVAL=1;BYMINUTE=30;COUNT=2'
    plan = module.prepare(original, rrule)
    args = plan['arguments']
    assert args == {'id': 'test-cron', 'mode': 'update', 'kind': 'cron', 'name': 'Weekly review',
                    'prompt': 'Read-only review', 'status': 'ACTIVE', 'rrule': rrule,
                    'model': 'configured-model', 'reasoningEffort': 'high', 'executionEnvironment': 'local',
                    'projectId': 'project-id', 'notificationPolicy': None}
    assert plan['expected_config']['cwds'] == original['cwds']
    assert original == before
    actual = {**original, 'rrule': rrule, 'updated_at': 3}
    assert module.verify(plan, actual)['state'] == 'verified'


@pytest.mark.parametrize('field,value', [('kind', 'heartbeat'), ('cwds', ['/another/project']),
    ('target', {'type': 'project', 'project_id': 'other'}), ('name', 'other'), ('model', 'other'),
    ('reasoning_effort', 'low'), ('execution_environment', 'remote'), ('rrule', 'old'),
    ('notification_policy', 'failed_runs_only'), ('prompt', 'other'), ('status', 'PAUSED')])
def test_changed_configuration_is_rejected(field, value):
    module = helper()
    plan = module.prepare(config(), 'new')
    actual = {**plan['expected_config'], field: value}
    with pytest.raises(ValueError, match=field):
        module.verify(plan, actual)


def test_notification_preference_survives_and_heartbeat_is_not_converted():
    module = helper()
    original = {**config(), 'notification_policy': 'failed_runs_only'}
    assert module.prepare(original, 'new')['arguments']['notificationPolicy'] == 'failed_runs_only'
    with pytest.raises(ValueError, match='cron'):
        module.prepare({**original, 'kind': 'heartbeat'}, 'new')


def test_authorized_prompt_update_keeps_schedule_project_and_notification_policy():
    module=helper()
    original={**config(), 'notification_policy':'failed_runs_only'}
    plan=module.prepare(original,original['rrule'],prompt='Read the current project effect contract')
    assert plan['arguments']['rrule']==original['rrule']
    assert plan['arguments']['prompt']!=original['prompt']
    assert original['prompt']=='Read-only review'
    assert plan['arguments']['notificationPolicy']=='failed_runs_only'
    assert module.verify(plan,plan['expected_config'])['state']=='verified'
    with pytest.raises(ValueError,match='prompt'):
        module.verify(plan,original)


def test_app_normalizes_requested_prompt_and_records_verified_digest():
    import hashlib

    module = helper()
    plan = module.prepare(config(), 'old', prompt='Current instructions\n')
    saved = {**config(), 'prompt': 'Current instructions',
             'model_prompt_sha256': hashlib.sha256(b'Current instructions').hexdigest()}
    assert module.verify(plan, saved)['state'] == 'verified'
    for key in ('model_prompt_sha256', 'prompt', 'model'):
        with pytest.raises(ValueError, match=key):
            module.verify(plan, {**saved, key: 'different'})
