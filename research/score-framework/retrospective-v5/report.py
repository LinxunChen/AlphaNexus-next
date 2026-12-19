"""Read-only aggregation of completed retrospective evidence."""
import gzip
import itertools
import json
from pathlib import Path

R=Path(__file__).resolve().parents[3];B=R/'data/local-artifacts/score-research/563020';O=B/'retrospective-v21'
load=lambda p:json.loads(p.read_text())
screen=json.load(gzip.open(O/'screen.json.gz','rt')); cases=['capped_proxy_39m','native_returns_33m','strict_native_21m']
ids=load(O/'selection.json')['ids']+['F055']; reviews={m:load(O/f'{m}-review.json') for m in ids}
name=lambda m:'X0599' if m=='AA0965' else m
p=lambda v:f'{v*100:.2f}%'
quality=lambda q:{'passed':'通过','failed':'失败','unverified':'未验证'}[q['status']]
checks=lambda r:'失败' if any(v is False for v in r['checks'].values()) else '已知项通过，长期不足' if any(v is None for v in r['checks'].values()) else '通过'
qall=lambda r:'失败' if any(c['quality']['status']=='failed' for c in r.values()) else '通过' if all(c['quality']['status']=='passed' for c in r.values()) else '未验证'
rows=[]
for n in range(1,8):
 a=[v for v in screen.values() if v['leaves']==n and v['cases'][cases[0]].get('scenarios',{}).get('lag0_cost0',{}).get('dual_improvement')]
 rows.append({'leaves':n,'main_dual_improvement':len(a),'quality_all3_pass':sum(all(c['quality']['status']=='passed' for c in v['cases'].values()) for v in a)})
# Existing formulas only: single/joint deletions are lookups, never newly synthesized candidates.
full=next(v for v in screen.values() if v['id']=='F067')['coefficients'];deletions=[]
for size in (1,2):
 for remove in itertools.combinations(full,size):
  c={k:v for k,v in full.items() if k not in remove};a=next((v for v in screen.values() if v['coefficients']==c),None)
  deletions.append({'removed':list(remove),'existing_id':a['id'] if a else None,'result':a if a else 'not present; no new formula created'})
(O/'complexity-and-existing-deletions.json').write_text(json.dumps({'complexity':rows,'F067_existing_single_joint_deletions':deletions},ensure_ascii=False,indent=2)+'\n')
texts=['# 563020 历史简单候选复审 v21','',
'结论：早期F055与F067值得重新纳入候选。F055仅年线反向＋绝对股息率；F067再加入股债利差。两者三样本新质量通过，主样本共同经济约束通过，六种延迟/成本场景均较各自75%基线收益更高、回撤更浅。但严格原生收益、防守和延迟成本收益都未全面保住X0599；不作为自动替换或正式晋升。',
'', '## 范围与真实性', '',
'本轮没有生成新公式或调系数。69个F固定池、1065个O历史池、已保存完整线性复核合并去重后，共1188个公共口径配方（1186个信号完整，2个输入不足）。另审计44个早期D供应商分位配方，仅原生21个月，未使用早期69个月中证红利旁证。所有1186个完整配方均复算三样本六经济场景（21348个），包括失败者；44个D仅原生基础经济及质量复审，固定D017/D042完整复核。',
'三样本为主39个月2023-07—2026-09、原生收益33个月2024-01—2026-09、严格原生21个月2025-01—2026-09；代理含全部预热最多18个月。39月只有前112个交易日为代理收益，其余为563020；33月仅预热用代理；严格21月不使用代理。当前431日曲线至2026-10-16，额外10月数据不进入经济回测。',
'经济沿用共同v1（月末决策、次日开盘，0/5/10映射50/75/100%）；质量沿用共同v2，不改门槛。原生36个月、严格原生24/36个月和完整年度等不足保留未知；PIT可见性、独立验证与多轮同历史搜索局限仍在。',
'9个固定代表加既定简单合格选择规则产生10个代表；看到结果后明确补充F055，因为它正是用户要求的早期股息率＋乖离两项结构（后验补充已登记，不能冒充事前选中）。共11个公共口径完整复核。X0599与历史AA0965公式精确相同，存储以首次去重别名AA0965命名，展示仍称X0599。',
'输入采用已冻结v17的96表达；保留的92表达及全部价格、日期、现金逐元素与v13一致。当前96表达邻域单列，不将其与早期54/92表达邻域混称。旧证据保持原样。',
'', '## 经济与交易质量对比','',
'压力列为额外延迟一个月且单边成本0.1%，不是延迟一个交易日。回撤列用正数表示最大损失；换手为年化单边成交额/净值，不含首次建仓；反向配对为20个交易日内FIFO反向金额占比，不是交易次数比。月频固定决定了大多候选仍是严格原生20次调仓，平滑主要减少金额和反复折返，不能理解为每天交易。','',
'| 策略 | 因子数 | 主年化 | 主最大回撤 | 严格年化 | 严格最大回撤 | 严格压力年化 | 严格换手 | 反向配对 | 主经济约束 | 三样本新质量 |',
'|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|']
base=reviews['F067'];m=base[cases[0]]['scenarios']['lag0_cost0']['baseline'];n=base[cases[2]]['scenarios']['lag0_cost0']['baseline']
texts.append(f'| 固定75%基线 | — | {p(m["cagr"])} | {p(-m["max_drawdown"])} | {p(n["cagr"])} | {p(-n["max_drawdown"])} | {p(base[cases[2]]["scenarios"]["lag1_cost0.001"]["baseline"]["cagr"])} | {p(n["turnover"])} | — | 比较基准 | 不适用 |')
for mid in ['F055','F067','F058','F061','F069','F034','F038','O0608','O0987','T0619','AA0965']:
 r=reviews[mid];m=r[cases[0]];n=r[cases[2]]
 texts.append(f'| {name(mid)} | {len(m["coefficients"])} | {p(m["metrics"]["cagr"])} | {p(-m["metrics"]["max_drawdown"])} | {p(n["metrics"]["cagr"])} | {p(-n["metrics"]["max_drawdown"])} | {p(n["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"])} | {p(n["trade"]["annual_one_way_turnover"])} | {p(n["trade"]["opposite_matched_20session_fraction"])} | {checks(m)} | {qall(r)} |')
for mid,dirname in [('SR008','structure-v19'),('SQ060','structure-v19')]:
 f=B/dirname/f'{mid}-review.json'
 if f.exists():
  r=load(f);m=r[cases[0]];n=r[cases[2]]
  texts.append(f'| {mid}（既有证据） | 7＋映射 | {p(m["metrics"]["cagr"])} | {p(-m["metrics"]["max_drawdown"])} | {p(n["metrics"]["cagr"])} | {p(-n["metrics"]["max_drawdown"])} | {p(n["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"])} | {p(n["trade"]["annual_one_way_turnover"])} | {p(n["trade"]["opposite_matched_20session_fraction"])} | {checks(m)} | {qall(r)} |')
texts+=['','所有公共复核的原生33/21月均不能写成全部经济约束完整通过，详情JSON保留None；主表的“通过”只指主39月已列共同6项。F055/F067/F058/O0608等在三样本六压力场景的已知经济检查未出现失败。','', '## 分数质量','',
'下表为严格原生注册信号区间（含2024-12-31首次信号至2026-09-30），不是只挑近期平稳的一段；完整审计同时检查每个完整年度及另两个样本。','',
'| 策略 | 日变化≤1分比例 | 最大单日变化 | 恰为0或10 | 接近两端比例 | 最长近端点天数 | P95−P05 | 严格原生质量 |', '|---|---:|---:|---:|---:|---:|---:|---|']
for mid in ['F055','F067','F058','O0608','F034','O0987','T0619','AA0965']:
 q=reviews[mid][cases[2]]['quality'];v=q['full']
 texts.append(f'| {name(mid)} | {p(v["fraction_le1_lower_bound"])} | {v["max_move"]:.3f} | {p(v["endpoint_fraction"])} | {p(v["near_endpoint_fraction"])} | {v["longest_near_endpoint_run"]} | {v["central_range"]:.3f} | {quality(q)} |')
texts += ['','F058主样本有6个未知相邻日对，不能完整通过，原生两段通过。F061最大2.020、F069最大2.058，均略过2分硬门槛，不四舍五入为通过。F034本身很顺，但主P95−P05=3.879、严格=3.977，未达到4分区分度；不是所有失败都代表剧烈波动。D017最大2.337、D042最大5.714且贴边不合格，说明更早的供应商分位组合也并非天然平滑；供应商5年分位与F058的10年自主计算分位不可互换。',
'', '## 简单公式及行业解释','',
'所有公式均先把各因子映射到0—10，再相对5分加权，最后裁剪0—10。系数不是归一化权重。令A为年线反向子分、D为绝对股息率子分、E为股债利差子分：',
'- A = 5 − 5×tanh((价格/MA250−1)/0.15)。相对年线跌得多加分，涨得多减分。',
'- D = 5 + 5×tanh((股息率−5%)/2%)。股息率高于5%加分。',
'- E = 5 + 5×tanh((股息率−10年国债收益率−2%)/2%)。股票相对债券的现金收益补偿更高加分。',
'- F055 = clip(A + 0.5×(D−5), 0,10)。只有两项，没有EMA、状态机或多层门控。',
'- F067 = clip(A + 0.5×(D−5) + 0.5×(E−5), 0,10)。比F055多利率比较视角。',
'- F058 = clip(A + 0.5×(10年股息率百分位×10−5),0,10)。可解释性好，但历史缺口要如实保留。',
'- O0608 = clip(M120反向 +0.5×(D−5)+0.5×(E−5),0,10)，M120反向=5−5×tanh(120日收益/0.15)。这是中期反向收益率，不是另一条年线。',
'它们符合“便宜/回落时提高吸引力”的研究假设，但反向技术信号并非任何市场都有效的行业定律。股息率使用对应指数口径，技术价格使用563020及限期代理；因子按原已登记滞后对齐，未回填缺口。股息率与股债利差共享股息率信息，并非两项完全独立的估值信息；不能把新增一项等同于新增独立证据。',
'', '## 已有单项和联合删除证据','',
'只查找历史已存在公式，不新造候选。F067删利差恰为F055，删股息率恰为F060，删年线恰为O0524；联合删股息率和利差恰为F034。完整查找清单存JSON，不存在的删项组合明确记缺，不新搜索。','',
'| 已有公式/删除 | 主年化 | 主回撤 | 严格年化 | 严格回撤 | 严格压力年化 | 三样本质量 |', '|---|---:|---:|---:|---:|---:|---|']
for mid,label in [('F067','F067完整'),('F055','删利差'),('F060','删股息率'),('O0524','删年线'),('F034','联合删股息率与利差')]:
 v=next(v for v in screen.values() if v['id']==mid);m=v['cases'][cases[0]]['scenarios']['lag0_cost0'];n=v['cases'][cases[2]]['scenarios']['lag0_cost0'];st=v['cases'][cases[2]]['scenarios']['lag1_cost0.001']
 texts.append(f'| {mid} {label} | {p(m["cagr"])} | {p(-m["daily_drawdown"])} | {p(n["cagr"])} | {p(-n["daily_drawdown"])} | {p(st["cagr"])} | {qall(v["cases"])} |')
texts+=['','加入利差从F055到F067：主年化增加0.380个百分点、严格年化增加0.236、严格压力增加0.368；严格回撤加深0.478个百分点、换手增加10.18个百分点。因此F067不是无代价优于F055。删除股息率F060回撤反而比基线深；联合删除后F034区分度不足。该删项证据支持组合存在历史增量，但不证明未来因果或唯一贡献分解。',
'', '## 对复杂度的判断','',
'用户担心有实际依据，但“因子越多必然越差”不成立。F067三项、系数绝对值之和2，温和；O0987同样三项但总系数3.25，跳变与贴边已经明显；T0619四项总系数6.75仍差；X0599七项总系数7，重复的反向技术信号易同向累加后裁剪。另一方面SR008同样七项，在受限映射后质量可通过。更直接的风险是输入变化、同向叠加、系数放大和硬裁剪，不能只看项数。',
'历史主样本同时收益/回撤优于基线者按叶数分组如下。高叶数仅有后期已保存完整复核而不是全部搜索池，且年代、因子、权重混杂；这张统计仅用于描述当前归档，不用于因果或公平胜率比较。','',
'| 叶数 | 主经济双改善配方数 | 三样本质量通过数 |','|---|---:|---:|']
texts += [f'| {r["leaves"]} | {r["main_dual_improvement"]} | {r["quality_all3_pass"]} |' for r in rows]
texts += ['','我建议后续把F055作为最简单可解释基准、F067作为三项收益增强基准，并与SR008等已平滑候选平行比较；F058保留为十年分位对照，先解决证据缺口。O0608主收益和压力略强但严格基础收益较低，不必为了它继续扩张结构。没有证据支持本轮直接替换线上X0599。',
'', '## 验证与文件','',
'1232个历史公式去重后复审；1186×3×6=21348个公共经济场景。公共11个代表加D017/D042，共210个场景批量/逐日参考对账；历史可比较指标误差≤1.45e-15，早期F代表21条完整每日净值复现。11个公共口径完整代表已追加月度3/30、零现金利息、同平均仓位、不同起点、分数后续收益和末5日敏感度诊断；它们是诊断，失败或未知没有作为硬门槛隐去。',
'报告附件 [完整三样本六场景与约束](563020-retrospective-v21-full-evaluation.md)。数据、源代码、协议补充及保护核验在 `data/local-artifacts/score-research/563020/retrospective-v21/`。当前曲线另存，经济截止日未变。没有业务源码、线上模型、观察记录或模拟账户变更。']
(R/'research/score-framework/reports/563020-retrospective-v21.md').write_text('\n'.join(texts)+'\n')
full=['# v21 完整复核指标与约束','', '每个数值沿用共同回放，回撤用正数；成本为单边，lag1为额外一个月。未知项保留，不宣称完整通过。','']
for mid,r in reviews.items():
 full += [f'## {name(mid)}','',str(r[cases[0]]['coefficients']),'','| 样本/场景 | 年化 | 总收益 | 最大回撤 | 波动率 | Sharpe | 换手 | 平均仓位 | 约束 |','|---|---:|---:|---:|---:|---:|---:|---:|---|']
 for case,z in r.items():
  for scene,x in z['scenarios'].items():
   m=x['metrics'];status='失败' if any(v is False for v in x['checks'].values()) else '已知通过/有未知' if any(v is None for v in x['checks'].values()) else '通过'
   full.append(f'| {case}/{scene} | {p(m["cagr"])} | {p(m["total_return"])} | {p(-m["max_drawdown"])} | {p(m["volatility"])} | {m["sharpe"]:.3f} | {p(m["turnover"])} | {p(m["average_weight"])} | {status} |')
  full += ['',f'{case}: 共同约束 `{z["checks"]}`；96表达邻域 `{z["neighbors"]}`；质量 {quality(z["quality"])}。','']
(R/'research/score-framework/reports/563020-retrospective-v21-full-evaluation.md').write_text('\n'.join(full)+'\n')
print('reports saved')
