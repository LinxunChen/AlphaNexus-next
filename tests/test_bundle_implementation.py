import json

import pytest

from investment_assistant.bundle_implementation import attest, sha, verify


@pytest.mark.parametrize('fault', [None, 'code', 'proof', 'manifest', 'admission', 'checker'])
def test_exact_receipt_restores_compatibility_and_any_unreviewed_change_blocks(tmp_path, fault):
    root=tmp_path
    bundle=root/'bundles/model'
    bundle.mkdir(parents=True)
    code=root/'code.py'
    code.write_text('old')
    checker=root/'src/investment_assistant/bundle_implementation.py'
    checker.parent.mkdir(parents=True)
    checker.write_text('trusted checker')
    manifest={'implementation_files':{'code.py':sha(code)}}
    (bundle/'manifest.json').write_text(json.dumps(manifest))
    (bundle/'admission.json').write_text('{}')
    original=(bundle/'manifest.json').read_bytes()
    code.write_text('reviewed')
    with pytest.raises(ValueError,match='re-admission'):
        verify(bundle,manifest,'definition',root=root)
    proof=root/'proof.json'
    proof.write_text(json.dumps(dict(status='passed',daily_path_parity=True,original_records_preserved=True,
        model_definition_id='definition',code_sha256={'code.py':sha(code),
          'src/investment_assistant/bundle_implementation.py':sha(checker)})))
    attest(bundle,proof,'definition',root=root)
    assert (bundle/'manifest.json').read_bytes()==original
    verify(bundle,manifest,'definition',root=root)
    target={'code':code,'proof':proof,'manifest':bundle/'manifest.json','admission':bundle/'admission.json','checker':checker}.get(fault)
    if target:
        target.write_text(target.read_text()+' ')
        with pytest.raises(ValueError,match='re-admission'):
            verify(bundle,manifest,'definition',root=root)


def test_score_inspection_retains_actual_failure_and_both_views_use_plain_language(monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from investment_assistant import qqqm_models, quality
    from investment_assistant.issue_explanations import build_groups
    from investment_assistant.issue_group_presentation import push_groups, render_groups

    model=SimpleNamespace(REQUIRED_SERIES=set(),algorithm_definition=lambda:{'coefficients':{},'mapping':{'lag':{}}})
    monkeypatch.setattr(qqqm_models,'for_version',lambda *_:model)
    monkeypatch.setattr(quality,'_score_history_check',lambda *_:None)
    reason='research admission unavailable: calibrated QQQM implementation requires re-admission'
    score=dict(status='current',reason=reason,date='2026-10-27',model_version='QQQM-RD-CAL-v2',input_usage={'unknown':False})
    audit=quality.Audit('2026-10-27')
    quality._model_checks(audit,{'assets':[{'score':score,'market_timing':{'expected_session':'2026-10-27'},
        'symbol':'QQQM','technical':[],'tracking':{'scenarios':[]}}]},
                          {'records':[],'snapshots':[],'attempts':[]},datetime(2026,10,28,tzinfo=UTC))
    check=next(c for c in audit.checks if c['rule']=='current_score')
    assert check['evidence']['score_reason']==reason
    incident=dict(id='q',source='QQQM计算与账户',category='data',assets=['QQQM'],datasets=['QQQM'],checks=[check],repair_keys=[])
    group=build_groups([incident])[0]
    assert group['blocking']==['QQQM'] and group['root_cause']['category']=='local_processing'
    for html, headline in [(push_groups([group]), '量化评分暂停，程序更新后的结果尚未核对'),
                           (render_groups([group]), '程序更新后的量化评分尚未核对')]:
        assert headline in html and '评分计算未完成' not in html


@pytest.mark.parametrize('change,allowed', [('research_body',True),('mapping',False),('global',False),('signature',False),('decorator',False)])
def test_research_function_edits_do_not_pause_scores_but_live_code_stays_bound(tmp_path,change,allowed):
    from investment_assistant.bundle_implementation import calculation_sha

    name='src/investment_assistant/fixed_score_warp.py'
    code=tmp_path/name
    code.parent.mkdir(parents=True)
    code.write_text('X=1\ndef parameters(a,b):\n return a+b\ndef map_scores(x,p):\n return x+X\n')
    original=sha(code)
    bundle=tmp_path/'bundles/model'
    bundle.mkdir(parents=True)
    manifest={'implementation_files':{name:original}}
    (bundle/'manifest.json').write_text(json.dumps(manifest))
    (bundle/'admission.json').write_text('{}')
    checker=code.with_name('bundle_implementation.py')
    checker.write_text('checker')
    code.write_text(code.read_text().replace('return a+b','return a-b'))
    proof=tmp_path/'proof.json'
    proof.write_text(json.dumps(dict(status='passed',daily_path_parity=True,original_records_preserved=True,
        model_definition_id='definition',code_sha256={name:sha(code),'src/investment_assistant/bundle_implementation.py':sha(checker)},
        code_scope_sha256={name:calculation_sha(code,name)})))
    attest(bundle,proof,'definition',root=tmp_path)
    text=code.read_text()
    text={'research_body':text.replace('return a-b','return a*b'),
          'mapping':text.replace('return x+X','return x-X'),
          'global':text.replace('X=1','X=2'),
          'signature':text.replace('parameters(a,b)','parameters(a,b=0)'),
          'decorator':text.replace('def parameters','@decorator\ndef parameters')}[change]
    code.write_text(text)
    if allowed:
        verify(bundle,manifest,'definition',root=tmp_path)
    else:
        with pytest.raises(ValueError,match='re-admission'):
            verify(bundle,manifest,'definition',root=tmp_path)
