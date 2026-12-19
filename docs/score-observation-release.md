> 自 2026-12-06 起，正式晋升须先归档[五项研究报告](../research/contracts/score-promotion-v4.md)，取得用户对该报告及版本的明确批准，再执行本文八项工程验收。原验收记录按各自时点保留。

> 2026-11-24 历史版本见[评分历史与质量](../research/contracts/score-history-quality-v1.md)。序准、值准各给评级；分布列三档实数和最密 2 分区间，集中超过 35% 时复核。日历及数值完整性、分布异常调查和策略功能仍各自验收。[基本质量计算规范](../research/contracts/score-meaning-v7.md)继续提供经济条件和支持量，旧报告按冻结版本恢复。

> 2026-10-28起，新评分前置使用[四项检查v6](../research/contracts/score-meaning-v6.md)/quality-v7与当前统一CLI。旧发布按自身冻结版本复核；八门禁不变。

# 评分观察模型完整发布

适用于用户已要求将明确候选上线、更新观察版本或核验发布完整性。研究登记/收尾不能代替发布；本合同引用当前共同经济、质量和执行标准；规范修订须先记录授权和版本后另行重评。

新正式评分依[阶段合同](../research/contracts/score-stages-v1.md)交接：**评分算法研究阶段**完成完整序准和必要升级对照，**评分映射阶段**完成值准、分布调查、严格保序及最终分数策略，发布只复核同版证据和实际工程执行。算法未达标时返回研究，不在上线环节再寻优。旧冻结发布及独立未准入观察按原边界保留。

切换因子取数入口时同时核对[因子库承接条件](factor-library.md#承接与统一切换)。

## 用户批准覆盖的范围

先向用户展示该标的、定义、版本和指纹对应的完整晋升报告。用户对这份报告明确批准上线后，以原话和消息出处登记批准回执，再执行当次工程接入、备份、回滚准备、路由切换、服务重载和八项验收。确认规范、选择研究方向以及历史上线指令均不产生新版本的批准。

候选/目标有实质歧义，或必须改经济/执行规则、新增系统权限/服务/凭据、迁移重要历史、真实交易或人工发送消息时，只就新增范围确认。Git推送、外部发布和测试通知不因本口令自动获准。自然跨日、月末、设备恢复和收悉未发生时保留待验证，不要求用户因此再次确认或无限等待。

## 准备与切换

2026-10-28 已获授权的历史例外阶段见[未通过正式准入的研究观察](research-observation-stage.md)。它保留正式前置的失败/不足，仅允许在完整工程验收后积累原始观察和模拟执行；原隔离复现入口为 `--stage research-observation`，使用独立schema与完整性标准，不继承quality-v7资格。下述普通机会评分发布规则不变。

所有标的新机会评分先按[统一校验与有限迭代](../research/contracts/score-iteration-v1.md)冻结并计算评分/四类策略对照；准备包由`prepare-score-release`生成。正式新评分路由使用`scripts/run_score_release.py`，默认只读预检，已获授权才`--apply`；主/辅助各时钟相位、原生身份、定义和账户结果任一不匹配即在写入前阻断。旧内部激活脚本只供原版本恢复/回滚，不作为新发布捷径。

1. **先固定交接内容**：新增／修改机会评分须取得[序准、值准评级](../research/contracts/score-history-quality-v1.md)，核验分布数据与调查，另验策略功能。资料完整性、5分含义、用途支持、全期严格顺序/并列/G未通过或不足时停止发布准备；分布形态仅诊断；动态模型先完成独立的v6经济研究，不能用分布改善豁免G下降。旧冻结判定保留。选型及反例、可恢复代码/合同、精确算法（含原始构件、截断/聚合顺序、状态初值/预热/缺失行为）、输入主体与可用时钟、原生价格/份额基准、共享执行合同。核对运行入口的所有消费者：来源/准入、出分与修订、解释/历史、账户、后台巡检、通知评估、API/页面及默认配置。缺接入就实施必要适配，不靠换标签完成。
2. **先在隔离环境核验**：冻结研究与运行实现逐项对齐；差异先排查输入版本、读入精度和状态，不能放宽容差。按共同价格修订规则确认可采用的统一基准，保留原抓取。验证版本切换/回滚和新增一期评分→巡检触发→账户推进，故障/缺失不造数；用受控数据必须标明，不污染正式库。
3. **再执行正式切换**：发布包验证通过后封存；重要写入前取得WAL一致备份和既有业务行基线、处理单写者。旧评分、研究和账户保留；新版本独立承接，当前评分与账户路由成对切换。核对活动指针、默认CLI和实际worker配置相同；按必要范围重载既有服务，失败恢复路由/配置，不用整库覆盖后来有效记录。
4. **完成实际验收后再报完成**：下表每项都要有证据。既有source等待/其他资产问题按真实范围保留，不要求全站无告警才允许局部上线；但不能把局部通过说成全局正常。发现漏项继续补齐，不把后续用户追问当验收步骤。

切换前统一执行[工程工作单](score-release-workflow.md)：真实隔离产品投影/完整渲染及浏览器检查、六维变更与同队列 G 归因、续算/回滚、WAL 一致备份和资源预检。`run_score_release.py --apply` 必须携带同候选、输入、代码/合同、路由前置和证据绑定的 `--readiness`，否则写入前阻断；新增线上版本一律走正式晋升；原观察包只用于历史验收与隔离复现。旧发布包保持封存，不追改其历史资格。准备通过仍须完成下述实际八门禁。

评分上线包含评分效果和策略跟踪同步启动。统一入口`run_score_release.py --initialize-runtime`消费冻结种子及原生效果包，自动初始化独立候选库；`prepare`与`--apply`重新核对实际原始评分、效果档案及共享策略/费用账户。缺档案、缺账户、日期/版本不符或运行缺口在切路由前阻断；未成熟收益可以待积累，不能靠空看板宣告上线。详见[同步启动](score-release-workflow.md#评分上线同步启动两类跟踪)。

## 必须覆盖的完成门禁

| gate_id | 需要证明的结果 | 不能替代它的现象 |
|---|---|---|
| `reproduction` | 该固定公式、输入版本、状态及原生适配/模拟计算与冻结证据一致 | 模型名相同、显示舍入相同 |
| `current_admission` | 当前必需输入/日期/单位/可用时钟、缺失停止和精确贡献核验通过 | HTTP成功、无关展示数据正常 |
| `isolated_continuation` | 隔离新增一期出分、质量复检、各策略/费用账户推进及版本回滚验证 | 只初始化种子、只检查函数存在 |
| `live_scoring` | 实际默认入口/服务采用新版本，持久评分及准入绑定当前目标/快照 | 手动传另一bundle才成功、页面标签更新 |
| `automatic_monitor` | 真实scheduled worker已完成同版本、目标期的后台巡检，完整质量合同结果留档；新分数会触发复检，轻/深检都覆盖 | 页面即时质量计算、手动巡检、进程存活、仅输入/贡献检查 |
| `simulation` | 当前各策略×费用账户同一新版本、同目标期且无缺口；原执行规则和迟到处理保留 | 净值图有线、拿旧模型账户接新分数 |
| `presentation` | 真实API/页面的分数、解释、质量、阶段和账户版本一致，默认布局及相关交互可用 | 测试fixture、受控截图、GET后才执行后台工作 |
| `preservation_rollback` | 一致备份、旧行/冻结材料保全及路由回滚证据；通知沿既有评估/去重规则、初次基线不补发旧消息 | 仅记“已备份”、覆盖整库回退、发送测试Push当成功证明 |

门禁不是新增收益资格；不能为工程错误改权重或临时挪阈值。已明确授权的共同规范修订须在重评前固定并保留旧判定。策略/费用、来源与日历从目标资产的有效合同解析，不把某资产固定因子数、账户数或服务标签写成通用要求。后台质量失败/无法验证进入现有问题链路；是否暂停执行遵守现有合同，不临时发明交易规则。

### 已上线验收结论的持续展示

保留原冻结标准下的上线验收。在评分历史标题行展示原验收标识、当前序准与值准评级以及逐日分布事实，复核依据和口径放进已有折叠区。

“上线验收通过”须绑定实际显示的模型、定义、账户及部署记录，并核对原八门禁证据覆盖与指纹；仅模型名、部署标记或新标签不能制造通过。旧记录尚无完整发布清单时，仍可展示经过既有完整性核验的“原版审核通过”，不能补造八门禁。当前失败、证据缺失和新版复核发现的反例分别明确提示，不追改历史结论。未准入研究观察只能标“观察上线验收通过”，正式研究资格的失败或不足继续保留。

默认收起时原验收与当前两项评级同时可见。研究参考使用自己的身份；指数样本单独标注，分布和曲线取所展示标的自身。

旧版发布按两个评级和分布调查验收。新增正式晋升逐项复核五项报告。经济评级根据保存的同版结论填写；样本不足列实际支持量，待检查会阻断发布。分布须有有效交易日数据，核验集中、贴边、跳变及漂移；策略功能另验同窗对照和费用复算。

发布准备的 `render_check` 核对实际产品与页面。序准、值准须与冻结结果一致；折叠栏展示分布事实，展开后应有三档天数、占比及可逐日查分的曲线。相关回归覆盖旧验收、后续失败、样本不足及证据异常。发布完成后回写带身份及证据引用的`deployment.json`。

## 证据覆盖检查

将本次验收写成独立`release-evidence.json`，每门禁记录`status`与实际证据文件的相对路径/SHA-256；控制环境和真实运行分开。执行：

```sh
.venv/bin/python .agents/skills/score-research/scripts/check_release_evidence.py --manifest /absolute/project/path/release-evidence.json
```

该只读检查器验证八项覆盖、证据哈希，以及后台原始报告/worker轮次的自动执行、版本/账户/目标绑定。它不执行部署，不替代来源、数值、页面或保护的实质核验，也不认证未来运行或收益；禁止只填passed制造完成。缺项、失败、未验证不能报发布已完成。

记录结构（路径相对该JSON；仅示意，省略的门禁实际也须填写）：

```json
{
  "schema_version": "score-observation-release-v1",
  "asset": "PRODUCT_SYMBOL",
  "market": "US",
  "model_version": "SELECTED_RUNTIME_VERSION",
  "model_definition_id": "EXACT_DEFINITION_DIGEST",
  "tracking_id": "NEW_TRACKING_ID",
  "quality_standard": "ACTIVE_COMMON_QUALITY_ID",
  "target": "YYYY-MM-DD",
  "started_at": "YYYY-MM-DDTHH:MM:SS+00:00",
  "gates": {
    "reproduction": {"status": "passed", "evidence": [{"path": "reproduction.json", "sha256": "FILE_DIGEST"}]},
    "automatic_monitor": {
      "status": "passed",
      "report": {"path": "automatic-quality-report.json", "sha256": "FILE_DIGEST"},
      "worker_tick": {"path": "automatic-worker-tick.json", "sha256": "FILE_DIGEST"},
      "evidence": [{"path": "readback.json", "sha256": "FILE_DIGEST"}]
    }
  },
  "deferred": ["尚未发生的自然跨日/月末等，说明下一次核验依据"]
}
```

后台报告保留原始结构：`scheduled=true`、`run_id/finished_at/targets/checks`；其中本次执行的检查携带当前asset、`actual.model_version/tracking_id/quality`与目标，模型定义由检查或报告绑定。worker轮次携带`mode=scheduled`、真实pid/时间、payload中同一report_id与该账户的完成状态。未知/沿用旧结果不能充当本次通过。

完成后回写本次发布记录、资产当前部署入口、任务及回滚位置，保留研究时点旧结论。最终一次说明已完成范围、真实入口和未发生的长期验证，不为本口令额外创建定时任务。

## 新发布交接清单 v3

新正式发布使用 `score-observation-release-v8` 清单，`quality_standard=score-promotion-v4`。根字段 `promotion_report_id` 指向本版报告；`handoff.artifacts.score_meaning` 指向原 report.json，`handoff.promotion` 的 ledger、package、readiness、apply 四个文件引用依次对应含批准的台账快照、预检包、工程准备回执和实际切换回执。八项工程门禁全部保留，巡检必须附真实 scheduled 运行与同版 `score_promotion_v4` 检查。原 release-v1 至 v7 使用 `--historical` 核验旧结论。

handoff指向带SHA-256的交接JSON，所有引用路径相对release-evidence.json。

交接JSON绑定asset、model_version、model_definition_id、tracking_id；artifacts包含model、input_contract、training_review、score_meaning、evaluation、effect_archive、rollback七项文件引用（path/sha256），另有daily_signal_review引用月内位置与每日信号检查。训练覆盖／外推须在拟合前诊断；纯固定公式明确训练不适用，不能编造名单。

claims分别写historical_research、native_evidence、historical_pit、independent_evidence的实际结论，失败／不足／依赖须保留。研究有优势、工程观察已上线和独立验证通过不得混写；原生稳健性失败不会因工程发布消失。

同一真实scheduled质量报告必须含`score-effect:<asset>`的effect_evidence检查，archive、daily_originals、month_end_signals、mature_outcomes通过并绑定本模型／定义／tracking；forward_performance可以是pass或limit（尚未成熟／效果需复核），不能用长期未成熟阻断工程发布。检查器验证交接完整性、绑定并复算分值目标；不认证原始来源真实性、经济选型主张、独立性或真实送达。

旧线上未安装效果档案者记not_configured，不自动重评、补档或切换；新上线需明确准备。效果档案安装默认检查，正式追加及模型路由切换仍属于已授权发布范围。上线后运行以[效果合同](score-effect-tracking.md)监测，收益不佳触发复核，不自动重训或调阈值。

> 2026-10-28 历史口径：当时的用户报告统一使用**序准、值准、分布、策略**和**通过、不通过、样本不足、待检查**。完整要求及版本边界以当前四项检查合同为准；序准失败先检查并优化评分算法，值准问题才检查保序映射。
