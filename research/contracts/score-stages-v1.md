> 自 2026-12-06 起，阶段划分沿用，新增正式候选的日频算法验收、评分映射与用户批准按[量化评分研究与晋升规范 v3](score-promotion-v3.md)。本页原月末计算保留给旧版本恢复。

> 旧版验收（2026-10-29）：[基本质量v7](score-meaning-v7.md) / quality-v8 优先适用于新增及明确授权重评。质量仅序准、值准、分布；主时钟月末的基本条件决定资格，整年删除和辅助时钟/相位结果完整保存为诊断。策略是独立功能验收，无收益优胜门槛。下文旧版本数值或四项聚合规则仅用于相应冻结恢复，不覆盖本版。

# 评分算法研究阶段与评分映射阶段

版本：score-stages-v1，2026-10-28。阶段职责以本文件及[机器声明](score-stages-v1.json)为准；经济标准继续读取[共同v6](score-review-standard-v6.md)、[四项检查v6](score-meaning-v6.md)和当前支持合同。此次只调整检查发生的阶段及证据交接，不改变数值门槛。

新候选按[因子库规范](../../docs/factor-library.md)在探索期核对上线通路，面向上线的正式候选使用对应资格的 L2。

## 阶段职责

| 阶段 | 研究对象与交付 | 进入下一阶段的条件 |
|---|---|---|
| 评分算法研究阶段 | 因子、组合、状态、训练/更新机制及由此产生的完整日频排序；按有限计划开发，并完成全部序准和必要升级对照 | 同一冻结算法在所有预登记时钟、主月末和原生第5/10/15日完整通过，输出绑定证据的算法验收记录 |
| 评分映射阶段 | 已达标排序到0—10分的固定末端映射；验证值准、分布解释、全期严格顺序/原并列/G保持及最终分数的策略影响 | 值准与必要检查通过，分布调查完成，最终分数完成同窗策略复算 |
| 上线验收 | 研究版本、上线定义、数据、评分及账户的一致性，真实工程验收与回滚 | 按原八门禁完成；本阶段复核研究证据，不开展金融寻优 |

改变因子、权重、因子内变换、状态、缺失回退、更新/校准机制，或改变任意日期的跨期排序，归入**评分算法研究阶段**。固定输出编码的存在不等于正在研究末端映射；决定阶段的是调整是否改变排序与信息，而不是公式名称。

研究完成可以是“没有合格算法”；算法达标才允许进入正式评分映射阶段。G提高、完整样本过关、个别相位过关、绘图漂亮、代码测试通过和验算一致均不能替代完整序准。没有保证每个标的、每份数据都能研究出达标算法。

候选开发可以按事前冻结的规则先做低成本筛查，并记录早停与未检查项；拟交接的算法仍须完成全部出口检查。完全同版的验收结果复用，不因换阶段重复寻优。

## 算法阶段出口

完整序准包含现行G、相邻顺序、收益差、风险、支持量和单例/影响案例/买入年/持有行情年删除。升级已有算法还需按同一冻结队列完成共同v6配对优势、风险非恶化与删除检查。初次算法准入和替换已有算法必须事前明确，已有评分的升级使用upgrade_existing，不能以初次准入省略升级对照。

先检查身份、来源、实际可用时间、成熟训练、现金/币种和完整日历；此处消费既有研究中冻结的输入和日频路径，不拟合、不创造候选、不搜索映射。代理分别作为自身主体评价，不借用为产品原生资格。训练因果性、来源真实性、PIT和独立预测能力仍由对应研究证据负责，算法出口的数值验算不额外认证它们。

先冻结算法定义、既有研究材料、完整时钟/相位、每日路径、持有标签和删除预算，再执行：

```sh
.venv/bin/python scripts/run_score_research.py freeze-algorithm-review --plan algorithm-plan.json --directory algorithm-review
.venv/bin/python scripts/run_score_research.py review-algorithm --experiment algorithm-review
```

schema_version=score-algorithm-review-v1。计划包含asset、purpose=ordinary_return_opportunity、algorithm_definition_id、algorithm_definition与development_evidence的path/sha256、clocks、primary_clock、cases、comparison和budget。cases复用现有meaning输入plan的带哈希CSV，role为primary/auxiliary，原生sample_identity明确kind/subject/product_asset。每个clock必须恰有month_end/day5/day10/day15；不存在某交易日序号按共同行为记录，不挪动样本。算法定义与原始rank_reference身份一致。

comparison.mode为initial_algorithm或upgrade_existing。后者另声明reference_model_definition_id、原研究预登记的G_tolerance，且各case提供同窗prior_rank_reference的path/sha256。budget明确max_cases/max_stress_comparisons，覆盖全部删除，不截断。算法验收是已有冻结路径的技术复核，new_financial_candidates=0；之前真实算法试验与开发台账继续保留。

输出result.json明确status、mapping_eligible、每个clock/phase的完整序准、配对结果、覆盖、版本指纹与失败/不足。passed才能进入正式评分映射阶段；not_passed返回评分算法研究阶段；insufficient保留不足。冻结恢复使用捕获源码，相同输入复用绑定结果，不重新优化。

## 映射交接与复用

正式score-iteration-v1计划必须有algorithm_review={path,sha256}，引用已通过的result.json。freeze-score-iteration在生成映射前核对算法定义、主时钟、全部相位、完整每日排序及持有结果；记录复制进本轮冻结材料。不同算法、经济口径、日期/标签、任意评分日或规则变化均不能继承通过。映射校准表与末端参数属于映射阶段，不能被误算成算法路径变化；其训练可用性、值准及策略仍实际检验。

一年期限与普通收益口径必须一致；收益标签的log_excess、horizon等实际计算字段也进入交接指纹。完整评价不允许排除已成熟起点，不能通过改标记或改收益字段而沿用旧序准记录。

算法阶段的原始排序删除结果在完全同版时复用；映射后的严格顺序/并列/G、固定分档、分布调查和策略仍执行。发布包保留算法验收引用与算法定义，并继续核验最终部署分数。上线前若发现实质变化，应退回相应阶段重新冻结，不在发布环节换算法或移动门槛。

## 例外与旧证据

已批准的[有限研究](limited-score-research-v1.md)允许数量/覆盖不足时进行明确的非准入比较，仍保留全部不通过与不足、有限预算和原生/代理边界；已知且支持充分的序准失败先返回算法研究。它不产生正式映射或发布资格，不把样本不足写成通过。

本版只约束后续新登记/正式交接；旧实验与发布包使用原冻结运行时恢复。BRK、QQQM及其他已部署评分不因本次流程调整而重算、改映射或自动重评。研究阶段、资格、生产切换和独立未来验证分别报告。
