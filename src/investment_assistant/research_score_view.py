"""Read-only reference views; never install a model or manufacture observations."""
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
CONTRACTS={'quality':'score-quality-v3.json','meaning':'score-meaning-v1.json','evaluation':'score-review-standard-v6.json'}

def read_reference(directory,symbol,now):
    if not re.fullmatch(r'[A-Z0-9-]{1,16}',symbol):
        return None
    path=Path(directory)/(symbol+'.json')
    manifest=path.with_suffix('.manifest.json')
    if not path.exists() or not manifest.exists():
        return None
    try:
        raw=path.read_bytes()
        meta=json.loads(manifest.read_text())
        view=json.loads(raw)
        if hashlib.sha256(raw).hexdigest()!=meta['sha256']:
            raise ValueError('reference snapshot changed')
        if any(hashlib.sha256((ROOT/'research/contracts'/name).read_bytes()).hexdigest()!=meta['contracts'][kind] for kind,name in CONTRACTS.items()):
            raise ValueError('reference display/evaluation contract changed')
        score=view['score']
        history=view['score_history']
        effects=view['score_effects']
        if (view['schema']!='score-reference-view-v1' or view['symbol']!=symbol or meta['symbol']!=symbol
            or score['qualification']!='research_reference' or score['record_kind']!='historical_rebuild'
            or view['formal_promotion'] is not False or view['model_definition_id']!=meta['model_definition_id']
            or score['model_version']!=history['model_version'] or score['model_version']!=effects['model_version']
            or score['date']!=history['points'][-1]['date'] or score['value']!=history['points'][-1]['score']
            or score['explanation']['model_definition_id']!=view['model_definition_id']
            or not math.isfinite(score['value']) or not 0<=score['value']<=10
            or score['date']>now.astimezone(timezone(timedelta(hours=8))).date().isoformat()
            or datetime.fromisoformat(view['created_at'])>now):
            raise ValueError('reference identity or date differs')
        return view
    except (OSError,ValueError,KeyError,TypeError,IndexError,OverflowError):
        return {'error':'研究展示快照未通过身份或完整性核验，保留未发布状态。'}

def apply_reference(asset,directory,now):
    saved=asset.get('score',{})
    if saved.get('value') is not None or saved.get('model_version') or saved.get('qualification') is not None:
        return asset
    view=read_reference(directory,asset['symbol'],now)
    if not view:
        return asset
    if view.get('error'):
        asset['score']['reason']=view['error']
        return asset
    for key in ['score','score_history','score_effects']:
        asset[key]=view[key]
    asset['score_status']='research_reference'
    asset['score']['records_url']='/api/records?asset='+asset['symbol']+'&reference=1'
    expected=(asset.get('market_timing') or {}).get('expected_session')
    if expected and expected>asset['score']['date']:
        asset['score'].update(status='stale',reason='研究参考快照尚未更新至当前目标交易日；保留重建分数与原日期，尚未启动自动观察。')
    return asset
