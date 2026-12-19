# 共同投资吸引力评分研究框架 v1

本文件保留历史**执行策略**框架及其恢复入口。新增长期吸引力研究使用[评分研究共同合同v4](score-review-standard-v4.md)：一年预测改善为主、三年辅助及同一评分长期持有诊断独立于交易策略，不以本文的75%仓位对照、CAGR或双改善决定评分资格。仅在明确开展执行用途研究或恢复旧实验时使用下文规则；旧版本判定不回写。

权威机器标准：[score-evaluation-v1.json](score-evaluation-v1.json)。继承QQQ评价V1与首期严格双改善约定，流程沿用[process.md](process.md)。入口：`.venv/bin/python scripts/run_score_research.py --help`。标准适用于所有资产；每资产文件只声明输入、因子、样本和搜索参数，不复制标准或另设排名。

## 共同目标与实现

固定75%标的＋25%同币种现金；分数0/5/10映射50/75/100%。月末收盘决策、下一本地交易日自身前复权开盘成交。每月必调为主实验；3/30是固定并列诊断，使用月末已知持仓判定，再于次日开盘成交。首次买入计费，现金ACT/365由资产输入提供；主摩擦0%、0.05%硬约束压力、0.10%诊断，不冒称真实全部费用。

六项经济检查：全期年化收益严格更高；日净值最大回撤严格更浅；完整24/36月和预登记阶段额外回撤≤2个百分点；不连续两个完整年度各落后>2个百分点；0.05%摩擦后仍满足全期双改善；至少80%合法邻域保留全期双改善。邻域按非负加法系数总量的5%转移，正反表达不并存，失败与未知不剔除分母。非加法模型必须在共同框架中扩展相应邻域定义后才可评价。

合格经济候选按CAGR以0.1个百分点分档，各档以最高者为锚，不链式合并；档内依次比较24/36月最差25%持有期超额年化均值中的较差值、最大回撤、换手、表达项数和稳定ID。夏普/波动展示，不引入新综合目标。

候选与对照共用输入、时段、成本、现金与执行规则。`replay.py`是同一批量/逐日执行内核；`score_evaluation.py`是共同指标、六项检查、排名和诊断；`research.py`保留原冻结QQQ复现入口，转用共同基础函数。

## 诊断与证据资格

必做全部月度起点、逐表达中性化且不重分配系数、3/30、0.10%摩擦、现金零息、额外一月延迟和同平均实际仓位对照。不足一年起点只报累计差，不报年化。新增因子增量声明须与同条件父模型比较；当前首轮没有增量收益声明。

平稳度继承V3：无人工公式跳点，全期与每完整年度≥90%相邻变化≤2分。缺分形成的未知相邻对留分母，最保守数值下界通过也不等于完整通过。最大变化和>1/>2次数继续展示。经济排名与完整模型资格分别报告。

分档诊断默认0—2、2—4、4—6、6—8、8—10，左闭右开且10纳入末档；按月末信号取样，比较未来12/24/36月标的含分红年化收益、相对同币种现金的差、亏损比例和持有期回撤。只采用完整未来窗口；保存信号年度集中度；重叠窗口不当独立样本。诊断本身不产生“吸引力已证实”或新的硬门槛；解释资格继续独立验证。

短历史、不完整窗口、缺少预登记阶段、不能判断连续完整年度时返回null/未验证，不隐式通过。真实来源可见性、长期日更、独立证据与正式晋升各自留状态。新因子不继承旧QQQ历史PIT豁免。

2026-10-17按用户确认，完整的当前版本历史可以用于**条件性历史研究**：先冻结数据、延迟假设、样本和有限候选，再执行上述完全相同的评价；历史知识版本未证实须保持unverified，不能据此晋升或写入真实观察。这一证据层级适用于全部资产，不是563020的经济门槛例外；经济机器标准与内核未变，既有纳斯达克评价无需重跑。缺失成交价格、因子或现金时仍不得伪造、补默认值或回填未来信息。

## 版本与实验记录

每个实验先写preregistration，绑定共同标准SHA-256、资产配置、完整输入manifest、代码哈希、候选集合和停止条件，再做计算。输出只在`data/local-artifacts/score-research/`新目录独占创建，不覆写原报告/运行库。完整材料留本地；紧凑报告和哈希索引可入Git。

QQQ冻结原合同、模型、分数、逐日净值和原通过结论保留；共同v1重新评价另存。主回放及旧报告复现必须一致。3/30诊断修正旧内核的次日开盘触发判定，QQQ共同报告同步重算；该修正不修改主回放、旧冻结材料或真实账户。

框架目标、指标、门槛、排序、诊断或平稳性有语义变化时，新建共同版本并同步重评所有已接入资产。`score-framework/registry.json`只登记研究资格，`status`将标准或代码指纹不匹配的旧评价标为待重评；原始观察、产品准入文件和模拟账户不追溯覆盖。资产数据/公式/区间变化建立新实验，不能悄悄沿用旧通过标记。

## 当前资产

- QQQ/QQQM：[QQQ适配](assets/QQQ.json)、[QQQM适配](assets/QQQM.json)。QQQ R006在原冻结长样本复算并作共同v1重评；QQQM以自身九个完整月度块重评，短历史及完整邻域表达不足保持未验证，不将QQQ合格写成QQQM长期验证通过。原冻结复现使用独立的legacy-qqq-v1.json，当前资产配置演进不改变旧样本。
- 563020：[因子适配](assets/563020.json)、[原生实验适配](assets/563020-native-v1.json)。原生价格配合跟踪指数的股息率五年分位、股息率减CN10Y、MA250乖离。2026-10-17已完成44项原生共同期、8项原生估值长窗、44项独立515180/000922补充对照；详见首轮报告（需本机材料）。连续映射尺度与系数均为首轮冻结假设，不是推荐权重；未产生563020正式合格模型。后续按用户确认新增[18个月封顶代理与27特征适配](assets/563020-extension-v2.json)及扩展研究结果（需本机材料）；代理仅补上市前段且含技术预热上限，39月代理扩展经济结果不替代原生长期资格，评价标准不变。

运行示例：

```sh
.venv/bin/python scripts/run_score_research.py qqq-review --directory data/local-artifacts/score-research/qqq-review-NEW
.venv/bin/python scripts/run_score_research.py qqqm-review --directory data/local-artifacts/score-research/qqqm-review-NEW
.venv/bin/python scripts/run_score_research.py dividend-capture --as-of 2026-10-16 --refresh --directory data/local-artifacts/score-research/563020/capture-NEW
.venv/bin/python scripts/run_score_research.py dividend-audit --snapshot data/local-artifacts/score-research/563020/capture-NEW
.venv/bin/python scripts/run_score_research.py dividend-run --snapshot data/local-artifacts/score-research/563020/capture-NEW --directory data/local-artifacts/score-research/563020/experiment-NEW
.venv/bin/python scripts/run_score_research.py dividend-native --snapshot data/local-artifacts/score-research/563020/capture-v3 --supplement data/local-artifacts/score-research/563020/supplement-capture-v1 --directory data/local-artifacts/score-research/563020/native-NEW
```

`dividend-run`保留原严格准入/仅预登记行为，旧实验数0不改写。`dividend-native`是新增的条件性历史研究入口；只新增数据适配，直接调用共同评价、合法邻域、排序与诊断。原生均线预热不拼入代理；补充中证红利结果不换名为563020结果，不能填补563020尚缺的长期验证。


限定代理及扩展因子入口（使用新输出目录，保留旧运行）：

```sh
.venv/bin/python scripts/run_score_research.py dividend-extension --snapshot data/local-artifacts/score-research/563020/capture-v3 --supplement data/local-artifacts/score-research/563020/supplement-capture-v1 --macro-snapshot data/local-artifacts/score-research/563020/extension-macro-capture-v1 --directory data/local-artifacts/score-research/563020/extension-NEW
```

资产代理的范围、转换和成本属于明确记录的输入适配；任何代理经济通过保留代理身份。技术窗口超过授权补数上限时保留未知，不自动延长。原生阶段单独评价；月度宏观没有可核验发布日期时不纳入本次评分研究。


## 组合继续研究与完整评估（2026-10-17）

563020在同一框架下以[有限组合配置](assets/563020-combination-v3.json)完成1065种公式、3195次样本评价、10个候选/参考的三样本全量稳健性复核。结果见本轮报告（需本机材料）及完整目标与约束附件（需本机材料）。粗搜索、按共同全体排名筛种子、局部细化与少量附加因子均预登记，没有新评价门槛或综合目标。

后续每次评估按process.md完整报告目标、约束、实际值、基线和未知，不能只报收益/回撤。含代理39月、原生收益33月、严格原生21月分开，原生长窗不足不放行。相同收益分档规则在不同候选子集可能形成不同锚点；应明确是全体排名筛选，还是子集重新排序，不混称“第一”。

```sh
.venv/bin/python scripts/run_score_research.py dividend-optimize --snapshot data/local-artifacts/score-research/563020/extension-v2-verified --directory data/local-artifacts/score-research/563020/combination-NEW
.venv/bin/python scripts/run_score_research.py optimization-status --directory data/local-artifacts/score-research/563020/combination-NEW
```

## 有限扩展及诊断覆盖审计（2026-10-17）

563020按[扩展边界配置](assets/563020-boundary-v4.json)复用相同输入和内核，完成1224种公式、3672次评价；先深入复核11项，再对全部已冻结公式统一补做延迟诊断，按独立预登记补充复核2项，不新增公式或改变经济排序。全部13项的三组目标、约束及诊断见结果（需本机材料）和完整附件（需本机材料）。补充诊断筛选使用相同历史，不是独立验证或新的晋升门槛；原始排名与旧参考证据保留。

```sh
.venv/bin/python scripts/run_score_research.py dividend-boundary --directory data/local-artifacts/score-research/563020/boundary-NEW
```

## 因子替换继续研究（2026-10-17）

[563020因子替换配置](assets/563020-rotation-v5.json)只替换/组合已有合法表达，复用冻结输入、经济指标、排序与邻域；固定725种公式、2175次评价，全体统一计算一月延迟。完整复核11个模型，并在看过时点余量后另行预登记，对这11个模型统一叠加既有延迟和两档成本场景，无新增公式、重新排序或晋升门槛。结果及完整指标见报告（需本机材料）和附件（需本机材料）。聊天按策略为行、约束汇总，未验证不得写成通过。

```sh
.venv/bin/python scripts/run_score_research.py dividend-rotate --directory data/local-artifacts/score-research/563020/rotation-NEW
```

## C0471风险收益精化（2026-10-17）

[v6配置](assets/563020-refinement-v6.json)复用同一资产调度适配，通过显式配置选取751个固定公式；共同目标、内核、合法邻域及排名不变。全体三样本执行主经济、延迟、两档延迟叠加成本和单独0.10%成本；在原共同排名中筛选相对C0471回撤更浅、严格原生收益更高且指定压力通过的比较视图。平稳度仍是既有共同要求，不能用经济通过覆盖其失败。补充资格复核只补齐已冻结公式的诊断，无新公式；结果见报告（需本机材料）及完整附件（需本机材料）。

```sh
.venv/bin/python scripts/run_score_research.py dividend-rotate --profile research/contracts/assets/563020-refinement-v6.json --directory data/local-artifacts/score-research/563020/refinement-NEW
```

## 新因子与结构组合（2026-10-17）

[v7配置](assets/563020-structural-v7.json)定义12个新基础因子、24正反表达及635个固定结构。仅从已冻结价格/估值/利率生成资产输入，保持18个月代理含预热上限，旧54表达及执行数组逐值不变；同一合法邻域规则使用扩展后的78表达，旧参考邻域必须重算。新增因子属于资产适配，不修改共同模型、指标、80%门槛或排名。

顺势/逆向、风险/趋势/估值、多周期共识均展开为真实加法表达，计数不隐藏复杂性。完整平稳、单独成本/延迟、联合压力在初次比较选择中同时要求；严格原生收益和回撤均改善0.5个百分点是预登记幅度视图，不是新晋升门槛。结果见报告（需本机材料）及完整附件（需本机材料）。

```sh
.venv/bin/python scripts/run_score_research.py dividend-structural-inputs --snapshot data/local-artifacts/score-research/563020/extension-v2-verified --profile research/contracts/assets/563020-structural-v7.json --directory data/local-artifacts/score-research/563020/structural-inputs-NEW
```

搜索配置的frozen_source必须明确绑定上述新快照（更改路径时新建配置版本并保留旧配置），再使用同一dividend-rotate入口运行到新输出目录；不能覆写已冻结输入/报告。

## 融合与压力收益（2026-10-17）

[v8配置](assets/563020-consensus-v8.json)只使用v7冻结78表达，固定485种融合/替换/多周期/辅助结构；至多5个真实加法表达按同一复杂度与邻域计算。T0619/T0532固定融合在截断前池化，不改变共同模型或仓位映射。所有公式统一执行三样本、原始/延迟/成本/联合压力；预登记比较视图区分执行收益改善、主收益收复和常规回撤保留，维持原共同排序与全部平稳要求，不新设晋升门槛。结果见报告（需本机材料）及完整附件（需本机材料）。

```sh
.venv/bin/python scripts/run_score_research.py dividend-rotate --profile research/contracts/assets/563020-consensus-v8.json --directory data/local-artifacts/score-research/563020/consensus-NEW
```

必须使用独占新目录；v7原适配源按原SHA-256保留，旧实验和报告不覆写。共同内核及标准语义未变。

## U0422降低回撤（2026-10-17）

[v9配置](assets/563020-defense-v9.json)固定466个风险/利率辅助、技术周期与估值替换、多周期共识结构，输入仍为v7冻结78表达。最多6个真实加法项按共同复杂度与邻域规则评价，没有增加衍生合成因子或改变共同映射。预登记完整收益保留、严格执行保留、接近T0619、少量损失诊断与回撤极值，各名单仍用共同经济排序；“少量损失”仅描述取舍，不能写成完全保留或放宽共同门槛。结果与完整目标/约束见报告（需本机材料）及附件（需本机材料）。

```sh
.venv/bin/python scripts/run_score_research.py dividend-rotate --profile research/contracts/assets/563020-defense-v9.json --directory data/local-artifacts/score-research/563020/defense-NEW
```

输出需独占新目录；v8原调度源和原报告保留，所有场景采用共同标准、平稳与执行，未修改共同内核。

## 利率与风险结构组合（2026-10-17）

[v10配置](assets/563020-rate-risk-v10.json)固定475种利率配合技术/估值/股息变化替换、风险替代、双宏观、多周期共识与风险辅助结构。仅使用既有78表达，最多7真实项按同一复杂度/邻域规则计算。资产比较配置用V0013作为三段常规回撤参照、U0422作为主收益和严格原生延迟/成本收益参照；原有未指定风险参照的配置行为不变。共同目标、经济排名、平稳、执行与证据资格没有变化；比较视图不新增共同晋升门槛。

```sh
.venv/bin/python scripts/run_score_research.py dividend-rotate --profile research/contracts/assets/563020-rate-risk-v10.json --directory data/local-artifacts/score-research/563020/rate-risk-NEW
```

输出须独占新目录；v9原调度源和所有旧证据保留。结果见报告（需本机材料）及完整附件（需本机材料）。

## 双宏观与主收益收复（2026-10-17）

[v11配置](assets/563020-dual-macro-v11.json)固定612个双宏观配合技术/估值/股息变化、风险替代、多周期与父模型融合对照结构，同一78表达和最多7真实项。资产比较分别绑定W0406回撤、W0409严格延迟收益、U0422主收益；父模型“不差于”仅描述比较，不改变共同基线的严格双改善。额外取舍代表在评价前登记，保持原共同经济排名，原配置缺省行为保持不变。

```sh
.venv/bin/python scripts/run_score_research.py dividend-rotate --profile research/contracts/assets/563020-dual-macro-v11.json --directory data/local-artifacts/score-research/563020/dual-macro-NEW
```

必须使用新目录，v10原调度源及所有旧证据保留。结果见报告（需本机材料）和完整附件（需本机材料）。共同目标、指标、门槛、排序、平稳和执行未变。

## X0599保回撤与收益收复（2026-10-17）

[v12配置](assets/563020-x0599-recovery-v12.json)固定578个结构与对照，保留双宏观原敏感度并替换技术/股息动态/估值、风险角色、多周期与信号删项；同一78表达、最多7真实项和18个月含预热上限。回撤与严格原生延迟收益参照X0599，主收益收复参照U0422，实际常规严格收益变化单独展示。共同目标/约束/平稳/排序/执行和现有适配选择代码未改，所有取舍代表在评价前登记。

```sh
.venv/bin/python scripts/run_score_research.py dividend-rotate --profile research/contracts/assets/563020-x0599-recovery-v12.json --directory data/local-artifacts/score-research/563020/x0599-recovery-NEW
```

必须使用新目录，原输入和v11报告保持不变。结果见报告（需本机材料）及完整附件（需本机材料）。

## 2026-10-18分数质量v2研究附加合同

所有后续研究在原经济目标、硬检查与排序上加用[score-quality-v2](score-quality-v2.json)及说明（需本机材料）。旧90%／2分仍是原v1语义；新研究要求95%／1分、最大单次≤2分，另审精确/接近贴边、连续贴边与有效跨度，并分开报告交易换手、月末日期敏感性及平滑收益代价。它作为共同附加资格适用于全部资产，原始出分/账户/激活/旧研究不改。当前线上仍运行原版本；研究重评不自动迁移模型。未执行新审计的v1结果不能声称v2通过。
