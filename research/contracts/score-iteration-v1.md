> 现行口径自 2026-11-24 起见[评分历史与质量](score-history-quality-v1.md)。序准、值准各给评级；分布列三档实数和最密 2 分区间，集中超过 35% 时复核。日历及数值完整性、分布异常调查和策略功能仍各自验收。[基本质量计算规范](score-meaning-v7.md)继续提供经济条件和支持量，旧报告按冻结版本恢复。

# 当前规范（2026-10-28）

新登记采用[基本质量计算规范](score-meaning-v7.md)、distribution-v4与quality-v8，交付使用[两项评级与逐日分布](score-history-quality-v1.md)。先完整检查序准（含必要删除），失败先查数据再优化算法，停止映射寻优。样本不足时可显式采用[有限研究](limited-score-research-v1.md)继续有预算的比较，各项不足和完整验收门槛保留。值准恢复三档完整支持与中档删年偏差约束。分布不强求均匀，但四类异常必须有解释和证据；候选仅缺分布检查时停止搜索，复核已有曲线。策略独立重算。旧冻结运行和BRK/QQQM部署不修改。

# 评分映射阶段：统一校验与有限迭代

本流程用于已有排序信号的固定末端刻度优化；经济数值标准读取[基本质量计算规范](score-meaning-v7.md)，分布触发调查阈值读取[当前合同](score-history-quality-v1.md)。它不自动修改收益模型、不放宽门槛、不切换线上。

正式映射先完成[评分算法研究阶段出口](score-stages-v1.md#算法阶段出口)，并以`algorithm_review={path,sha256}`引用已通过的`result.json`。缺记录、原算法/完整路径/标签/时钟或规则不一致时，在生成映射前拒绝，返回评分算法研究阶段。完全同版的原始排序删除报告直接复用；映射后的严格保序、分档、分布及策略继续实际检查。已明确授权的有限研究保持独立非准入语义，不能生成发布包。

## 先分清可迭代问题

2026-10-28明确授权的[独立研究观察阶段](../../docs/research-observation-stage.md)允许在保留本流程失败/不足后，积累真实原始分数及模拟账户；它不是本流程通过或正式评分晋升，采用独立发布schema与显式路由参数。以下结构筛查、经济阈值、迭代预算及工程条件继续按本版与共同v6执行。

| 检查结果 | 执行动作 |
|---|---|
| 用途为风险状态、原始排序/风险不支持回报机会 | 转原模型的共同v6研究；保序映射不能补预测信息 |
| 原生身份或来源输入缺失 | 先解决身份与输入缺口，保留原始诊断 |
| 经济成熟支持不足 | 完整资格保留不足；获准后可显式采用有限研究比较，不能靠映射凑通过 |
| 数据完整，确认有语义参照、数值完整性或执行用途的实质缺口 | 先冻结修改理由及现版/简单参照，再有限迭代；分布单独越界不启动调参 |
| 全部评分前置通过 | 重算四类策略对照，再准备独立运行版本和完整发布 |

“自动迭代到满足”表示在已授权且冻结的候选空间内找出全通过者；不意味着任何资产、任何数据都存在解。预算用完或结构缺口明确时有可审计停止结果，后续接入者不能无限加密同历史、动态移阈值、删阶段或把代理改名原生。

只有成熟数量或排名支持不足时，可事前声明`research_policy=limited-score-research-v1`与`selection=evaluate_all_research_only`，按上述独立合同继续比较。输出研究完成与评分资格分别表达；研究计划不能打包发布。缺省仍执行本文件原资格流程。

## 统一执行入口

```sh
.venv/bin/python scripts/run_score_research.py freeze-algorithm-review --plan <algorithm-plan.json> --directory <algorithm-review>
.venv/bin/python scripts/run_score_research.py review-algorithm --experiment <algorithm-review>
.venv/bin/python scripts/run_score_research.py freeze-score-iteration --plan <plan.json> --directory <new-experiment>
.venv/bin/python scripts/run_score_research.py iterate-score --experiment <frozen-experiment>
.venv/bin/python scripts/run_score_research.py prepare-score-release --experiment <qualified-experiment> --directory <new-package>
.venv/bin/python scripts/run_score_release.py --package <package/preflight.json>
```

计划schema=`score-iteration-v1`：asset、purpose、reference_model_definition_id、algorithm_review、primary_clock、cases、candidates、selection、budget、ledger及可选strategy。正式映射的algorithm_review为必要算法交接证据；其算法ID与reference_model_definition_id一致。每个case引用现行meaning输入plan（同四份带SHA256的CSV），声明id/clock/role/sample_identity；sample_identity明确kind、subject、product_asset。各时钟/相位共用一次冻结初训，不能借不同日历更换参数。训练数量/截止日取资产实际数据和冻结计划，不统一套BRK的60例或2013年。

candidates逐项声明唯一id和已支持mapping；selection固定`first_fully_passed_in_frozen_order`，budget声明max_candidates/max_evaluations，ledger声明prior_positions及证据。新假设、显示映射与已见历史继续计账，不按最高策略收益挑映射。支持固定均值/IQR、中位/IQR、初训形状混合及固定初训预测离散度；后者复用共同加权生成器的fixed/单状态/正向响应，不更新原收益信号。另支持固定原最终分数的连续尾部变换fixed_score_tail_warp_v1；逐日输入与原参照必须精确一致，无新增拟合。新家族须先补共享实现及行为测试。收益信号模型拟合、末端收益校准拟合、状态数、映射表达与案例评价分别计量，不能把零新收益模型写成零拟合。

strategy引用共同ResearchInputs NPZ和旧版date/score CSV，各有path/sha256。重放原月末定分/下一原生开盘/同币种现金，0/5/10bp；新方案与满仓、固定75%、旧方案、匹配实际平均仓位四对照同区间。匹配均仓为事后归因，不当可部署策略。策略变化必须披露，不用G保持代替账户结果，也不为跑赢再调仓位规则。

冻结包含代码/合同/CSV与登记哈希；一批一份运行时。公共CLI通过子进程执行捕获的源码；完成摘要另有哈希回执，重复读取验证后复用。中断重启验证所有输入和已有判定，代码或规则变化使用原冻结运行时恢复。结构缺口在拟合前停止；原排序的G/顺序/风险必要条件先重算。完整性失败时停止；形态仅诊断，不跳过语义；逐日路径、随后收益、精确顺序、受限ULP判定/并列/G证明仍归档。随后调用共同v6分值计算，固定分档和策略不省略。每个新候选各主时钟产出评分/分布/随后一年收益图并实际审图。

成熟样本按完整原生日历推导：校验范围内每个真实存在的月末/第5/10/15日及其满期终点和下一原生开盘入场，不能漏有利或不利起点。短月不存在某序号时明确登记日历缺位，不挪到邻日、不填零；未满期另列。日历缺位不同于行情缺失，后者仍失败。`score_phase_coverage`是共同实现；发布前重新核对全部成熟起点、入场日和退出日。严格保序固定分档若疑似无解，可做有预算的非因果可行域必要筛查；空交集证明当前样本/参照不能靠映射修复，有解不代表因果模型或发布资格。

评分评价起点须有冻结模型/既有评价范围、来源和暖机依据；完整自然年或账户启动日不能自动替代评分可用首日。核对遗漏的暖机后原生段时另存边界检查，固定参数、保留原结果，不按较好结果选择窗口。月中开始出分时，持有内核的价格数组应保留完整首月原生日历，不能裁掉月初后重新编号第5/10/15日。

状态分别为`structural_blocker`、`finite_budget_complete_no_qualified_mapping`、`score_prerequisite_passed`；最后一种仍不代表发布完成，strategy_review也必须明确完成或未评。原始失败、预算和全部案例保留，未尝试候选不虚增计数。

## 所有新评分的发布入口

正式发布包额外绑定algorithm_review；protocol记录原算法的algorithm_definition_id，包的model_definition_id记录最终映射定义。发布前再次核对算法记录与每个实际评分验收队列，作为同版一致性复核；本环节不搜索算法或映射。

通用固定锚点家族`fixed_score_anchor_map_v1`接受等长、严格递增的`source_anchors`与`target_anchors`，两端均须为0/10，区间内按正斜率直线计算。仅允许显式`parameter_source=predeclared`与空校准、零训练名单；逐日输入绑定原最终分数，仍实际复核全期严格顺序、并列、G、固定分档和策略。锚点不从本次收益或全期分布自动生成；已见历史上设计的参数属于开发证据。新增家族不改变质量门槛或旧尾部映射行为。

发布前package使用`score-release-preflight-v1`，声明资产、市场、实际待部署定义ID、用途、quality-v7、冻结protocol、cases和strategy。protocol明确数据适用的clock列表和主时钟；每个时钟主月末和第5/10/15原生交易日辅助相位全部重算。逐一核对原生主体、市场、角色、完整成熟起点、报告/计划/CSV及模型定义；代理或辅助不能替代主样本。四对照账户报告从冻结NPZ/新旧分数复算，账户候选逐日曲线必须等于主时钟已过评分验收的曲线，不能换另一条路径或手填passed。源价格/现金身份和普通收益标签的实质审计继续按v6及八门禁执行。

正式新评分路由统一使用`run_score_release.py`，默认只读；明确授权后才加`--apply --db <primary>`，独立观察库再提供`--prepared-db`；QQQM分支提供`--tracking-id --bundle --reason`。共同入口先重算评分和策略前置，再核对待部署库/账户的定义；任何失败在路由写入前停止。直接调用历史内部激活函数不作为新评分发布流程；旧版本恢复与回滚沿各自已验收脚本，不能冒称新资格。

切换后的真实出分、scheduled巡检、账户、页面、保护回滚等继续按[八门禁](../../docs/score-observation-release.md)验收，最后运行共同check_release_evidence。新路由前置通过、八门禁通过、独立投资证据是三个不同结论。收益或数据失效进入复核，不在日常worker内自动训练或切模型。

## 执行反馈与规则修订

当前共同 CLI 在 iterate-score 返回中附加 workflow_diagnosis，冻结结果文件本身不改写。输入/检查错误、数据支持缺口、经济前置失败、限定范围不可行与有限预算耗尽分别处理，不能全部归因于映射。每版按[共用工作单](../../docs/score-release-workflow.md)输出六维变更、同队列 G 与扩窗差异，以及绑定规则的分布余量；这些是诊断，不增加数值门槛。规则修订先冻结理由、范围、授权与版本，再在相同数据上并列重评；旧判定和累计预算保留。

> 2026-10-28 历史口径：当时的用户报告统一使用**序准、值准、分布、策略**和**通过、不通过、样本不足、待检查**。完整要求及版本边界以当前四项检查合同为准；序准失败先检查并优化评分算法，值准问题才检查保序映射。

> 2026-10-28后续明确批准：[删年样本修订](score-rank-support-v1.md)采用完整每组12、压力主6/辅助5，收益/风险/方向不变；新登记显式four-checks-v2，旧冻结判定保留。
