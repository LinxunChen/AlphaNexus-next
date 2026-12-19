"""Prepare API arguments and verify cron configuration; never update the app itself."""
import argparse
import copy
import hashlib
import json
import os
import tomllib
from pathlib import Path


def prepare(config: dict, rrule: str, *, prompt: str | None = None) -> dict:
    if config['kind'] != 'cron' or config['execution_environment'] != 'local':
        raise ValueError('expected an existing local project cron')
    if config['target']['type'] != 'project' or not config.get('cwds'):
        raise ValueError('expected a project and saved execution directory')
    expected = copy.deepcopy(config)
    expected['rrule'] = rrule
    if prompt is not None:
        if not prompt.strip():
            raise ValueError('nonempty automation prompt required')
        expected['prompt'] = prompt
    arguments = {key: config[key] for key in ('id', 'kind', 'name', 'prompt', 'status', 'model')}
    arguments.update(mode='update', rrule=rrule, projectId=config['target']['project_id'],
                     reasoningEffort=config['reasoning_effort'], executionEnvironment=config['execution_environment'],
                     notificationPolicy=config.get('notification_policy'))
    arguments['prompt'] = expected['prompt']
    # cwds and target are persisted fields, not automation_update API arguments.
    return {'arguments': arguments, 'expected_config': expected,
            'requested_fields': ['rrule'] + (['prompt'] if prompt is not None else [])}


def verify(plan: dict, actual: dict) -> dict:
    expected = dict(plan['expected_config'])
    derived = []
    if 'prompt' in plan.get('requested_fields', []):
        # The app trims the submitted prompt and may persist its derived hash.
        submitted = expected['prompt']
        if actual.get('prompt') == submitted.strip():
            expected['prompt'] = submitted.strip()
        if 'model_prompt_sha256' in actual:
            derived.append('model_prompt_sha256')
            expected['model_prompt_sha256'] = hashlib.sha256(expected['prompt'].encode()).hexdigest()
    changed = sorted(key for key in set(expected) | set(actual)
                     if key != 'updated_at' and (key not in expected or key not in actual or expected[key] != actual[key]))
    if changed:
        raise ValueError('automation configuration mismatch: ' + ', '.join(changed))
    return {'state': 'verified', 'id': actual['id'], 'rrule': actual['rrule'],
            'verified_derived_fields': derived,
            'preserved_fields': sorted(key for key in expected if key not in ['updated_at', *derived, *plan.get('requested_fields', ['rrule'])])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'verify'))
    home = Path(os.environ.get('CODEX_HOME', Path.home() / '.codex'))
    parser.add_argument('--config', type=Path, default=home / 'automations/alphanexus-next/automation.toml')
    parser.add_argument('--rrule', help='exact schedule decision rrule, or original weekly rule on decision failure')
    parser.add_argument('--plan', type=Path, help='previously saved prepare output')
    parser.add_argument('--prompt-file', type=Path, help='explicitly authorized prompt update; schedule-only calls preserve prompt')
    args = parser.parse_args()
    config = tomllib.loads(args.config.read_text())
    if args.command == 'prepare':
        if not args.rrule:
            parser.error('prepare requires --rrule')
        result = prepare(config, args.rrule, prompt=args.prompt_file.read_text() if args.prompt_file else None)
    else:
        if not args.plan:
            parser.error('verify requires --plan')
        result = verify(json.loads(args.plan.read_text()), config)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
