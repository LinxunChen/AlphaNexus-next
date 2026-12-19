import hashlib
import json
import sys
from pathlib import Path
R=Path(__file__).resolve().parents[3]
O=R/'data/local-artifacts/score-research/563020/retrospective-v21'
sys.path.insert(0,str(R/'src'))
from investment_assistant.quality import protection
from investment_assistant.storage import connection
h=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
files=list((R/'src').rglob('*.py'))+list((R/'research/score-framework/retrospective-v5').glob('*.py'))+list((R/'research/contracts').glob('*'))+list((R/'research/score-framework/common').glob('*.py'))
files += [R/'research/score-framework/structure-v3/run.py',R/'research/score-framework/smoothing-v2/run.py',O/'inventory.json']
reg={'scope':'Historic fixed formula audit; no new candidates, monthly common framework unchanged, proxy warmup capped18months. v17 frozen input extends v13 with4 columns; assert retained92 columns and execution byte-value equality. New qualityv2 unchanged. Current96expression neighbor universe labelled separately from old54/92. D vendor-native21 never includes old69month supplement. No live changes.', 'files':{str(p.relative_to(R)):h(p) for p in files if p.is_file()}}
assert not (O/'preregistration.json').exists()
(O/'preregistration.json').write_text(json.dumps(reg,ensure_ascii=False,indent=2)+'\n')
proof={'src':{str(p.relative_to(R)):h(p) for p in (R/'src').rglob('*.py')},'reports':{str(p.relative_to(R)):h(p) for p in (R/'research/score-framework/reports').glob('*') if p.is_file()},'business':{}}
for name in ('runtime.sqlite','563020-observation.sqlite'):
 with connection(R/'data'/name,readonly=True) as c:proof['business'][name]=protection(c)
(O/'online-before.json').write_text(json.dumps(proof,ensure_ascii=False,indent=2)+'\n')
print('frozen',len(reg['files']))
