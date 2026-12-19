# ruff: noqa: E402
"""Verify frozen provenance, numerical evidence and preservation without business writes."""
import json
import gzip
import sys
from pathlib import Path
R=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(R/'src'))
from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.storage import connection
O=R/'data/local-artifacts/score-research/563020/retrospective-v21'
load=lambda p:json.loads(p.read_text())
reg=load(O/'preregistration.json');inv=load(O/'inventory.json');before=load(O/'online-before.json')
for p,h in {**reg['files'],**inv['sources'],**before['src'],**before['reports']}.items():assert sha(R/p)==h,p
checked={}
for name,old in before['business'].items():
 with connection(R/'data'/name,readonly=True) as c:new=protection(c)
 assert all(new.get(t,{}).get(k)==v for t,rows in old.items() for k,v in rows.items())
 checked[name]={'old_rows_retained':sum(map(len,old.values())),'old_rows_changed':0}
s=json.load(gzip.open(O/'screen.json.gz','rt'))
assert len(s)==1188
assert all(len(r['cases'])==3 for r in s.values())
finite=sum(sum(len(c.get('scenarios',{})) for c in r['cases'].values()) for r in s.values())
assert finite==21348
v=load(O/'verification.json');sup=load(O/'supplement-verification.json');par=load(O/'historical-parity.json')
assert max(v['maximum_error'],sup['maximum_error'],par['maximum_error'])<1e-11
assert all(x['maximum_error']<1e-11 for x in sup['original_F_daily_nav_parity'])
for mid in ('F055','F067','O0608'):
 r=load(O/f'{mid}-review.json')
 assert all(c['quality']['status']=='passed' for c in r.values())
 assert all(x is True for x in r['capped_proxy_39m']['checks'].values())
 assert not any(x is False for c in r.values() for scene in c['scenarios'].values() for x in scene['checks'].values())
 assert any(x is None for x in r['strict_native_21m']['checks'].values())
report={'status':'passed','historical_unique':len(inv['models']),'public_linear':len(s),'finite_batch_scenarios':finite,'reference_scenarios':v['matrix_reference_scenarios']+sup['F055_scenarios'],'reference_max_error':max(v['maximum_error'],sup['maximum_error']),'historical_metric_comparisons':len(par['rows']),'historical_metric_max_error':par['maximum_error'],'original_full_F_nav_paths':len(sup['original_F_daily_nav_parity']),'business':checked,'src_unchanged':True,'old_reports_preserved':len(before['reports']),'no_business_test_or_live_deployment':True}
(O/'preservation-verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
manifest={str(p.relative_to(O)):sha(p) for p in O.rglob('*') if p.is_file() and p.name!='evidence-manifest.json'}
(O/'evidence-manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(report,ensure_ascii=False,indent=2))
