# 分值目标与准入 v2

新增或修改投资机会评分，先冻结本文件与[机器合同](score-meaning-v2.json)，通过共同CLI `meaning-audit-v2`审核；新发布绑定[质量v4](score-quality-v4.json)。旧v1/v3只证明其原审核范围，保留历史判定，不继承新资格。

## 产品目标

5分表示该资产普通的一年回报机会，低于/高于5分分别表达较弱/较强机会。普通参照、同币种现金、可见且已成熟的校准期、评价期必须事前声明。它不是任意公式中点，不要求涨跌概率50%，不授予跨资产回报可比性。

分布尽量展开、避免长期整体偏高/偏低、常数化和端点饱和；不强制每年均匀。分位数只能直接定义历史位置，须另核对固定分档的实际回报机会。收益预测偏差与信号排序分开处理，不以G通过代替刻度通过。

## 可执行验收

定义文件声明 `objective=ordinary_return_opportunity`、asset/model_definition_id、market、horizon_months=12、普通超现金收益、evaluation_cutoff、reference、mapping、neutral_bounds、support、rules。

- reference指定校准cutoff、minimum_n/minimum_years，普通比较为`unselected_same_cohort`。校准输入含signal/entry/exit日期、原始信号及普通超现金收益。所有校准标签在cutoff已到期，新刻度只用于cutoff之后，不倒填早期评分。
- 当前固定映射支持`median_iqr_tanh`与`mean_iqr_tanh`：中心为校准原始信号中位/均值，尺度为IQR/(2×atanh(0.6))×width_multiplier。这个实现只是有限可恢复家族，不是所有资产必须采用的最优算法。新增家族应扩展共同实现与测试，不能把未核验的公式声明当作实现证明。
- 用事前固定的neutral_bounds分成互斥且完整的低/中/高档。support指定每档最少成熟数、买入年份及删年后中档最少数；不足阻断分值目标准入。
- rules指定中档相对全部同期案例的回报差容忍、删买入年/持有行情年后的差值容忍、高低最低收益差、全期P95−P05、两分宽固定档最大占比、精确端点占比和中位数范围。数值由任务用途与证据支持事前确定，不能复制某资产参数或看结果放宽。
- 固定档收益依次提高，最高档风险沿共同v6与全部同期案例比较；中档风险单列，不将普通回报机会误称风险中性。逐年分布、缺日与最大日变完整披露，不强制年度分布通过。
- CLI从冻结校准值重算映射，核对逐日完整原生日历、月末与日分同源、有限值、真实顺序和并列结构。反向、饱和造成的新并列不能继承保序资格。

结果分别记录`audit_completed`、`objective_status`、`engineering_status`。新版CLI退出码0表示目标通过，2表示审核已完成但目标失败／不足，1表示输入或执行错误；不能把“命令运行完”当通过。只有全部必要检查passed才获得分值目标通过；insufficient、not_passed均不能作为新的机会评分发布。“限定解释”不豁免目标。历史观察和未来独立验证继续分开。

## 证据与效率

`meaning-audit-v2 --plan <json> --directory <new>`消费带SHA-256的calibration/outcomes/daily CSV。outcomes含signal_date、entry_date、exit_date、raw_signal、score、simple_excess、log_return、drawdown（负值）；daily含date、raw_signal、score。计划与结果、输入、实现指纹及可恢复运行时一起保留。校准规则与有限名单在新结果之前冻结；CLI本身不证明研究者此前从未看过历史。

每批研究开始固定一次源码、合同和输入；批内共用该运行时，活动工作区变更另行处理。计划的frozen_runtime可引用同批已核验副本，减少重复拷贝。新运行时须独立技术核验，旧实验按旧运行时恢复。

仅改变最终严格递增映射时，使用`rank_reuse`核对同日期、同进出时点、同标签、同并列与排序，绑定双方内容摘要。只可复用这个精确样本的排序评价；分档、分值含义与策略重新验。裁样本、改内部因子映射、clip、平滑、改并列或时钟时，重新运行共同经济评价。不能把新的校准后短样本冒充原全历史结果。

新发布使用release-v3，检查器重读输入并复算目标结论；旧release-v1/v2只允许`--historical`只读审计。收益选型、分值目标、工程发布、独立证据分别报告。未通过时关闭有限批次并保存失败；新方向需要有明确新信息，不能通过调窗口/中心/容忍无限追过线。
