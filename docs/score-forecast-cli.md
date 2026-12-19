# 共同评分研究 CLI：定稿接口

新研究绑定[评分共同合同 v6](../research/contracts/score-review-standard-v6.md)及其 JSON。标签仍使用 `long-horizon-evaluation-v4.json`；标签版本与评价版本独立。旧v1—v5实验按自身冻结版本恢复，不回写旧报告。

## 运行边界

统一区分[评分算法研究阶段与评分映射阶段](../research/contracts/score-stages-v1.md)。register/run/report进行候选算法比较；正式交接前使用freeze-algorithm-review → review-algorithm完成所有时钟及原生相位的完整序准和必要升级检查。其绑定result.json通过后才进入freeze-score-iteration/iterate-score。该出口不训练新模型、不调末端映射，也不授予独立预测或发布资格。

入口 `scripts/run_score_research.py register|run|report|verify`。导入已冻结预测，计算一年G、两项相邻收益差、Δ、风险与稳健性；J／双方RMSE仅在预测与实际均为普通收益口径时作诊断。同一年评分的三年持有结果单独辅助。**不拟合、不搜索、不生成扰动预测、不交易、不改线上。** 每日推理与月度评价抽样分开，新预测生成另需研究授权。

```sh
.venv/bin/python scripts/run_score_research.py register --asset <asset> --assets-root <isolated-assets> --plan <plan.json> --directory <new-output>
.venv/bin/python scripts/run_score_research.py run --experiment <new-output>
.venv/bin/python scripts/run_score_research.py report --experiment <new-output> --format markdown
.venv/bin/python scripts/run_score_research.py verify --experiment <new-output>
```

工程验收用隔离资产根目录；真实资产档案流程见[通用入口](../research/assets/README.md)。`report` 读取并核验冻结输出，不按活动模板重写旧结果。

## 计划和输入

- `evaluation_kind=long_horizon`，`evaluation_standard=research/contracts/score-review-standard-v6.json`，`research_method={path: research/contracts/score-review-standard-v6.md, version: score-review-standard-v6-20261025}`。
- `evaluation_contract=research/contracts/long-horizon-evaluation-v4.json`，`horizons=[12,36]`。保留 hypothesis、new_information、campaign_id、max_rounds、stop_rule、clocks、scopes、budget、support、selection；`selection.primary_clock` 明确唯一主时钟，`G_tolerance`（有限非负数）、`simplicity_order`、`reference_candidate` 事前冻结。旧`J_tolerance`不承担v6选型。
- `support`：minimum_mature_training_origins、minimum_common_evaluation_origins、minimum_origins_per_group、minimum_entry_year_coverage、minimum_remaining_support_after_each_deletion；每项正整数。两个期限独立判成熟；样本不足保留不足，不裁一年样本迁就三年。
- `bundle` 包含 asset、currency、cash、sample_identity、historical_pit、candidates、clocks、inputs、signals、forecasts、provenance_files。底层输入规格沿用通用入口。
- `forecast_contracts` 以 `12`／`36` 为键，可缺一个期限；新普通收益预测声明 `target=annualized_simple_cash_excess_return`。各自声明 horizon_months、validation_status（reused_history／held_out／synthetic）、prediction_timing、fees、dividends、price_convention、prediction_evidence、baseline_eligible_signal_dates（每个时钟的全部合格历史起点）。证据必须加入 provenance_files。
- 兼容旧冻结预测须保留 `target=annualized_log_cash_excess_return` 并显式加 `prediction_use=ranking_only`。原预测和原基准不改，原基准仍按其旧口径核对来源，但不参与新版普通收益误差计算；新版J/RMSE为null且`prediction_diagnostic_status=not_available_target_mismatch`。禁止指数化旧预测、改target标签或用评价结果校准来伪装普通收益预测。
- 预测行：candidate_id、clock、signal_date、predicted_at、horizon_months、prediction、baseline_prediction、training_signal_dates；可选 display_score 必须绑定冻结严格递增映射。predicted_at 为信号收盘日期；训练收益在该时点已成熟；基准是同期限、同预测目标的全部合格成熟历史均值。缺失用 null，不能拿另一期限填充。
- 导入限额累计所有期限、时钟和候选：max_candidates、max_return_cells、max_risk_cells、max_forecast_paths、max_forecast_rows。max_new_fits／max_bootstrap_draws／max_portfolio_replays 为0。计划的技术导入预算不代替此前真实开发累计预算。

## G、顺序、风险与稳健性

实际普通收益从每例原始标签重建：`simple_excess=expm1(log_return)-expm1(log_return-log_excess)`。一年是普通持有收益差；三年是标的与现金各自CAGR之差，不能将三年总收益直接除以三。G、Δ、相邻差以及可计算的J/RMSE均使用这个目标。

v6必填`selection.reference_candidate`和`budget.max_stress_comparisons`。预算覆盖所有时钟的单体和配对删除单元，由预检查计算，不沿用v5旧计数公式；不足即拒绝，不截掉检查。原金融试验台账不增加新候选但必须完整保留。风险、删除比例及支持规则来自[共同合同v6](../research/contracts/score-review-standard-v6.md)，不在资产中复制标准。

`forecast_evaluation.opportunity_review`保存自身及新旧比较结论、全部删除日期／支持量／指标；`eligible_ranking`是完整样本资格通过且自身稳定后按G选优的名单，`opportunity_review.upgrade_ranking`另外列得到升级支持的候选。参照算法和全部案例不是同一基准。全期实际高组数量因并列不同，配对比较记不足，不强拆并列使覆盖率相同。

固定原组逐一删案例，分别联合删对G／中低差／高中差影响最大的约5%，逐一删买入年和持有期相交的日历年；配对另查最影响G优势的约5%。双方删同日期，不重训、不重分组。自身删除后要求G、高组超现金均值、两相邻差仍为正；升级配对要求G优势仍为正。风险完整样本判断，压力风险披露，不要求每场景重复达到全部完整样本门槛。分类为stable／dependent／insufficient；依赖不等于因子无效，但不授予稳健升级。

仅重评已有预测用`purpose=standard_reassessment`，所有导入算法角色为reference/baseline，保留原预测、来源、合同和台账，在新目录封存报告。旧J、旧结论及恢复不改；不为补齐普通收益诊断训练新模型。正文只留简表、明确结论及关键限制，删除明细进附录。

新计划可在用户要求同时观察评分走势时，事前冻结 `report_options: {"score_return_chart": true}`。CLI在既有一年主图之外，为同一个按G优先且稳健合格的算法增加一张上下分面的评分信号／随后一年实际普通超现金收益图，共用买入日期轴。已有冻结 `display_score_contract` 与 `display_score` 时，上图原样使用0—10分；没有时保留原预测作为排序信号，明确标注对数或普通收益预测单位，不产生新映射，不把两轴当作同单位误差图。完整未成熟月份保留信号、实际收益留空；不平滑、不跨缺口连接。附带JSON保存图中原值。月度曲线仅显示月间变化，不认证日频平滑。该选项不改变评价或选优规则，旧计划默认保持一张正文主图，旧封存输出不重写。

## 全量历史滚动开发协议

v6沿用已有开发协议，必填 `plan.development_protocol`；路径相对 bundle 所在目录，均加入 `bundle.provenance_files`。例中预算仅示意，必须根据实际研究预定，不能照抄为各资产标准。

```json
{
  "history_use": "all_available",
  "prediction_mode": "rolling_origin",
  "evidence_use": "development",
  "evidence": "development-evidence.md",
  "search": {
    "family_id": "declared-research-family",
    "max_trials": 12,
    "complexity_unit": "预定的自由参数计数口径",
    "max_complexity": 3,
    "ledger": "search-ledger.json"
  },
  "current_trials": {"A": "trial-01", "B": "trial-02"},
  "perturbation_review": {
    "rule": "候选冻结后，按预定的小幅参数变化逐项检查；记录全体结果",
    "status": "not_evaluated"
  }
}
```

台账格式：

```json
{
  "family_id": "declared-research-family",
  "trials": [
    {"trial_id": "trial-01", "candidate_id": "A", "round": 1, "complexity": 2, "status": "evaluated"},
    {"trial_id": "trial-02", "candidate_id": "B", "round": 1, "complexity": 3, "status": "planned"}
  ]
}
```

- trials 包括已尝试、失败、不足及计划中的试验；status 为 planned／evaluated／failed／insufficient。trial_id 唯一，每次改变结构、参数或映射并查看结果均计入，不借新 campaign 清零。每个导入候选绑定一个当前 trial；当前候选不能标 failed／insufficient。
- CLI 核对台账数量 ≤ max_trials、全部 round ≤ plan.max_rounds、当前候选复杂度 ≤ max_complexity。保留以前更复杂的失败试验，不能为降低上限删台账。同一资产根目录中已登记的同一 family_id，跨 campaign 也核对旧台账：不能删除/改写试验或提高冻结上限；planned 可更新为最终状态。外部目录与未登记试验仍需人工审阅。
- `perturbation_review.status`：not_evaluated 如实未评价；recorded 必须有冻结 evidence 文件，仅表示记录存在；not_applicable 必须有 reason。当前导入器不自动生成扰动，不认证材料内容为通过。
- `evidence_use`：development 对应 reused_history；synthetic 对应 synthetic；untouched_declared／forward_declared 对应 held_out。前瞻实际时间和版本、是否曾参与选型另审；独立性始终输出 unverified，不接受直接声明“verified”。
- 全量历史可用于设计候选，但每个历史时点的拟合、预处理、校准和自动调参必须仅用当时已成熟标签。协议和 training_signal_dates 只能作核验线索，不能替代源代码及来源可见性审阅。外部漏记试验不可由 CLI 自动发现。

## 同一评分的三年持有诊断

`forecast_evaluation.same_score_three_year` 使用原一年最终预测，对三年成熟完整共同起点重新应用固定三分组规则（并列不拆），计算年化普通超现金收益口径的G、Δ、两相邻差及高/中/低/全部案例持有结果。排序与冻结展示评分一致。数据中没有一年预测时返回不足；不得换用三年预测、删缺失月份或计算跨期限J／RMSE。

`direction=positive|non_positive|insufficient` 只是收益区分方向；支持量检查沿用计划，不增设选优门槛。原一年 eligible_ranking 和三年预测评价不受影响。JSON 保留每候选／时钟／范围的起点、分组、金额、风险、缺失和支持量。

## 月内取样诊断

固定模型的月内取样可显式绑定[月内取样合同](../research/contracts/monthly-phase-sampling-v1.md)：`plan.monthly_sampling={"kind":"trading_day_ordinal","ordinal":5,"signal_months":["2017-04","2026-07"],"contract":"research/contracts/monthly-phase-sampling-v1.json"}`。`ordinal`可为正整数或`"last"`；月份须事前冻结。原NPZ保持完整原生交易月，signal／forecast使用所选日期，T收盘信号、次日开盘买入、12／36月后同位置收盘退出。共同CLI自动绑定补充合同；未启用时旧月末路径不变。

原模型训练日期与成熟性继续按原月末标签核验；新相位标签只作评价。各相位分别登记同一个模型、执行G及自身检查，跨相位不伪造同日期算法升级。旧log排序预测允许缺数值基准，但不因此生成普通收益J。报告明确取样位置，不挑选表现最好的交易日。每日推理输出属于另行授权的固定参数历史重建，不能标为当时真实留存的日评分。

## 简洁报告与恢复

模板 `score-iteration-report-v7`：一年主表突出G，顺序、Δ、风险及稳健性给明确结论；J／RMSE仅作诊断，旧log预测如实缺失。同一评分三年单独精简辅助表。正文最多一张一年合格且稳定的较优算法图；普通收益预测可同轴，旧log仅排序时用实际收益按组着色或分面，禁止混单位比较。无合格者不展示优胜图。开发/扰动/证据状态简短披露；全部细节写 `diagnostics.md` 并与图片、JSON、Markdown一并封存。

三年预测评价与同一一年评分三年诊断用独立名称。未做独立验收不阻断研究，不能从历史筛查推导独立预测能力。未来记录随版本分别冻结；改变模型不得把旧前瞻记录重新当作新模型当时的预测。

## 估值可用时间

QQQ／QQQM日频估值以[可用时间合同](../research/contracts/valuation-availability-v1.json)为权威：T日收盘出分，1交易日为主（最新T−1），2交易日作延迟对照（最新T−2），旧5日仅作压力检查。其他来源时钟保持；每个交易日不是自然日。

```sh
.venv/bin/python scripts/run_score_research.py valuation-inputs --snapshot /path/to/raw-valuations.csv.gz --calendar /path/to/native-calendar.csv --directory data/local-artifacts/valuation-inputs/unique-run
```

该命令只生成原始日期重建的输入，无训练、搜索或业务库写入。raw支持`trade_date,field_name,field_value`长表，或以`date`为索引的宽表；日历CSV含date／trade_date／signal_date，必须为完整原生交易日。生成1日、2日、5日的特征及每字段source-dates；只将前两者用于新主比较。表达／本地百分位在观察日计算后一次延迟，保留缺档和有界沿用；不能反移旧延迟缓存。已有QQQ输入迁移的确定入口为`research/qqq-valuation-inputs-v1/prepare.py`，输出冻结在`data/local-artifacts/score-research/QQQ/valuation-availability-v1/`。

新QQQ信息研究登记必填：

- `plan.valuation_policy=research/contracts/valuation-availability-v1.json`；`selection.primary_clock=valuation_lag1`，`clocks=[valuation_lag1,valuation_lag2]`。
- `bundle.valuation_inputs`指向生成的manifest；`valuation_feature_frames`按时钟绑定实际预测输入CSV。manifest、全部输入文件、实际特征帧加入`provenance_files`。
- 共用`fixed_forecast_batch.prepare(...,valuation_inputs=manifest_path)`与`valuation_feature_frames.compose`复用该输入；不再默认继承nominal／factors_plus1缓存。旧参考预测也需同一政策绑定，不能将5日预测重标为1日。

新登记会重建并核对特征、来源日期、政策和哈希；校验元数据不能认证供应商历史PIT或训练程序正确。旧study.py／features.py属于冻结实验恢复材料，新的登记／batch入口会拒绝旧时钟。旧报告通过实验自身recovery CLI读出，原报告、预算和判定不覆盖。迁移完成不等于新时钟下的J／RMSE已完成重评。

### 同轮比较不同预测目标（v6）

`forecast_contracts`仍定义每期限默认合同。可选`candidate_forecast_contracts`按候选ID、期限给出完整覆盖合同，例如`{"RD_LEGACY":{"12":{...完整旧log ranking_only合同...}}}`。只允许已声明候选与期限；每份合同独立验证预测目标、冻结证据、成熟训练名单和对应基准均值，证据状态必须与默认合同一致。不能靠候选覆盖遗漏主选择名单或新增未知路径。

### 冻结原评分的阶段重评

按`frozen-signal-reassessment-v1.json`声明`source_mode=frozen_algorithm_reassessment`、`purpose=standard_reassessment`，可复用各版本原时钟，不把旧估值延迟改名为新时钟。此路径仅允许0新公式／拟合／策略回放／来源请求，候选全部为reference；`frozen_signal_sources`须给每候选／分析时钟绑定原CSV或预测JSON、原clock、版本证据及其checksum指针，所有导入数值、原训练名单与原基准逐笔等于来源。它不适用于新研究，常规QQQ研究仍按1日主／2日对照。

原0—10评分用`target=frozen_ordinal_score`、`prediction_use=ranking_only`、`score_bounds=[0,10]`、`score_direction=higher_more_attractive`；固定公式声明`training_requirement=not_applicable_fixed_formula`，训练名单为空、基准为null。报告记录训练量不适用，不能伪造60个成熟标签。G、普通收益、风险及删除门槛不变；J／RMSE为null、状态`not_applicable_ordinal_score`。收益学习模型仍核验成熟训练与原口径基准。原评分作图保留0—10单位，不乘100或冒称收益率预测。

同一轮普通收益模型和旧log排序模型可以在相同实际收益上比较G/分组/风险；J/RMSE逐候选按目标判断，旧log仍为不足。不能为获得共同数值诊断而指数转换旧预测或把旧数值改标普通收益。既有省略此字段的导入行为不变。

## 新固定算术与收盘信息研究

新增未经收益拟合的因子排序检验使用`purpose=information_research`、`source_mode=fixed_formula_research`、`fixed_ordinal_contract=research/contracts/fixed-ordinal-research-v1.json`。bundle.fixed_ordinal包含models（JSON，候选ID到共享score_research_models的canonical表达）、feature_frames（时钟到预对齐CSV路径）、input_availability_evidence。三类文件全部进入provenance_files。CLI重建并核对每个12月排序值，缺输入保持null；不能混称旧原始观察或伪造收益训练／基准。原ordinal字段名`target=frozen_ordinal_score`保留兼容，实际证据身份由source_mode区分；J／RMSE不适用。

只有收盘总回报数据时，可显式声明`holding_execution=next_session_close`及`holding_execution_contract=research/contracts/close-entry-information-v1.json`，仅用于信息研究。NPZ保留真实closes并省略opens；次原生交易日真实收盘进入、到期月末收盘退出，现金及风险使用同一持有路径。不声明该合同的旧开盘路径仍要求opens。月内诊断另须在`monthly_sampling.contract`显式绑定[收盘相位协议](../research/contracts/close-entry-monthly-phase-v1.md)的JSON；原开盘协议拒绝隐式收盘取代。该信息研究不认证可开盘执行的ETF策略。

共同v6选优、风险、支持量和删除规则不变；完整历史、三年辅助和不同窗口的缺失均保留。产品分值含义、日频／相位、策略和发布资格仍分别验证。研究选择见[因子信息流程](../research/contracts/factor-information-workflow-v1.md)。

## 分值含义审核

新评分统一入口：`.venv/bin/python scripts/run_score_research.py meaning-audit-v4 --plan /absolute/plan.json --directory data/local-artifacts/meaning/unique-run`。

输入含definition及calibration/training、outcomes、daily、rank_reference四份SHA256绑定CSV，参照保留原G模型的资产/时钟/模型身份。当前声明distribution_standard_id=score-distribution-v2；六项分布硬门槛、跨度诊断和全期严格顺序/并列/G要求见[统一v4](../research/contracts/score-meaning-v4.md)。旧v1计划须显式更新版本另行重评，原冻结恢复保持。0=全部通过，2=完成但失败/不足，1=输入/执行错误。审核只重算已给定路径，不新增金融候选、来源请求或账户操作；生成器复算属于技术重放。

旧meaning-audit、meaning-audit-v2、meaning-audit-v3在活动CLI必须显式--historical，仅恢复/审核原标准；旧实验优先使用自身冻结CLI。原v1 rows格式仍见[历史输入](../research/contracts/score-meaning-v1.md)，不改标签套用当前资格。冻结输入、定义、实现及合同，原结论保留，新目录不覆盖。

## 配置化预测生成（与评价分开）

register/run/report/verify仍只导入和评价冻结预测。新授权研究可先用`freeze-generation --plan ... --directory ...`封存候选与训练配置，再`generate --experiment ...`调用共同拟合内核；不改评价标准、不搜索额外公式或交易、不写线上。`canonical-inputs`只在新目录转换旧日期格式。计划、预算、训练覆盖及恢复说明见[当前研究流程](../research/contracts/research-workflow.md#配置化训练与诊断)。标准重评不因此获得训练授权。

## 多期限固定预测（实验补充）

显式使用[multi-horizon-generation-v1](../research/contracts/multi-horizon-research-v1.md)；旧生成schema仍只允许原一年／三年，不继承新设置。每头独立成熟、同日初训后固定；固定权重、缺失不重分权。综合目标只是实验口径，线上和共同v6保留。

```sh
.venv/bin/python scripts/run_score_research.py freeze-generation --plan /path/to/plan.json --directory /path/to/new-generation
.venv/bin/python scripts/run_score_research.py generate --experiment /path/to/new-generation
.venv/bin/python scripts/run_score_research.py multi-horizon-review --experiment /path/to/completed-generation --directory /path/to/new-review
```

评价复用共同G／分组／风险／系统删除内核，按各期限成熟样本分别报告；完整综合结果仅在所有期限均成熟的子集计算，不虚构综合账户或回撤。综合值与一年收益目标不同，J／RMSE只在每个期限自己的预测头计算。未完成生成、依赖变动、缺头或修改封存结果均阻断。恢复用登记目录内冻结包，旧回测不因此获得独立证据或新分值含义。
