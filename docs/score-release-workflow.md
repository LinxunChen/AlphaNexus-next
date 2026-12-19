# 量化评分的审批与发布

日常使用已有模型只需[完成安装](getting-started.md)。[自动研究登记](autonomous-research.md#个人安装如何启用)仅启用本机研究。本文供准备正式切换模型的维护者使用。激活前逐项核对当前安装、报告、授权、备份和验收。历史工作单及托管部署路径不能用于新的个人安装。

> 自 2026-12-06 起，正式晋升入口要求[新规范](../research/contracts/score-promotion-v4.md)的同版报告及其用户批准。历史月末工作单只用于历史验算。

### 仅改取值时点

2026-12-15 增加[同资格时效切换规则](../research/contracts/score-timing-promotion-v1.md)。既有量化评分在相同定义、参数、数据与交易规则下可以单独比较取值期次。正式评分的准入标准保持 v4。研究观察版本的相对检查只产生 `timing_eligible`，不取得新的评分或策略资格。现有问题保留原评级。其他改动按下节办理。

采用 `scripts/run_score_research.py promotion-report --timing-only --plan <计划> --directory <新报告目录>` 复算并归档。当前适配器读取 159361 两版，核对登记时的路由、原件、连续窗口、成熟标签、两版原生逐日结果、风险及三档费用。保存规范文本和实现指纹，预检、登记批准和应用时须重新复算。候选 L2 目录先在独立目录演练；不得先将现行版本改为当日关联。

按下节同一顺序生成预检包并取得同报告批准。仅对该模式的包，发布器接受 `--stage research-observation` 和 `--apply` 组合。准备、真实当班原分、三类跟踪、来源资格、备份、回滚、浏览器及八项验收沿用原流程。原有研究观察预检包不能直接上线。版本切换后，时效报告在页面保留原始评级，验收仍核实原资格与报告绑定。

### 正式候选从研究到上线

1. 用研究入口 `promotion-report` 落库，向用户交付生成的 `REPORT.md` 和报告指纹。未通过的报告仍归档。
2. 研究通过后，用 `.venv/bin/python scripts/score_promotion.py package --report-id <指纹> --output <新工作目录>/preflight.json` 生成工作单的研究依据。工程预检沿用 `scripts/score_workflow.py prepare`。
3. 收到用户对该版本、该报告的明确上线指令后，将带原话与出处的批准回执登记到同一台账：`.venv/bin/python scripts/score_promotion.py approve --report-id <指纹> --authorization <用户批准回执.json>`。回执包含 schema_version=score-promotion-approval-v1、role=user、decision=approve_release、report_id、asset、model_version、model_definition_id、approved_at（带时区）、user_reference 及 statement。
4. 新增和替换线上版本只接受正式晋升。旧研究观察记录保留，隔离验证可以复现旧工作单。正式执行使用下述统一发布入口。系统再次复算并核对报告、批准、隔离原分和因子资格。按[八项验收](score-observation-release.md)逐项回读，继续跟踪调仓相对固定 75% 的效果。

正式切换同时登记该模型的因子依赖。发布器回读实际切换库的原分，核对当时 L2 和批准清单，然后在写入路由的同一事务中写入因子登记。发布回执的 `factor_registration_sha256` 可回查这次依赖的登记和退出。首分和以后各交易日的实用情况由因子库读取冻结记录。[因子库登记规则](factor-library.md#评分晋升时的登记与退出)

### 限时发布的独立调度

需要当班真实收件的发布，先完成可离线执行的复算、隔离演练和回滚准备。在用户批准同版报告、授权发布和本机调度后，由发布执行人提前登记。聊天提醒只用于跟进。没有登记回执和启动回执时，发布仍待安排。

每个标的、交易日单独保存一份 JSON 发布单，使用以下字段。

| 字段 | 取值 |
|---|---|
| `schema`、`asset`、`target`、`report_id` | `score-release-job-v1`、标的、交易日和获批报告指纹 |
| `release`、`prior` | 正式运行包完整 ID 和 `factor_production._active_route` 返回的原路由 |
| `package`、`adapter`、`dependencies` | 预检包、经审阅的当班发布脚本、该脚本额外依赖的列表。每份引用含绝对路径 `path` 和 `sha256`。脚本和额外依赖放在项目 `data/local-artifacts` 内 |
| `readiness` | 当班工程回执预定绝对路径 |
| `start`、`deadline` | 带时区的收件开始及最后允许启动切换的时间，遵守模型的独立窗口和市场上限 |
| `attempts`、`retry_seconds` | 含首次的收件总次数及重试间隔，分别不超过 8 次、不低于 60 秒。须计入同源额度，遵守供应方要求 |

当班脚本按参数依次完成 `collect`、`prepare`、`apply`、`verify`。仅当收件确认属于可重试的暂缺时才返回 75，其他失败返回非零。必须按真实时钟核对收件、准备和切换时限。切换沿用维护锁、正式 `scripts/run_score_release.py --apply` 和原回滚流程。回执不明时仅核实实际状态，禁止重复切换。验收阶段须回读正式服务、账户、自动监控和八项证据。先在隔离环境走通同一脚本，再按文件指纹登记。

```sh
"$TREE/.venv/bin/python" -B "$TREE/scripts/score_release_job.py" arm "$ORDER" --sha256 "$ORDER_SHA256"
```

`TREE` 使用 Web 与 worker 共同运行的正式目录。程序复核报告、批准、路由和日历，用当前用户的 launchd 独立启动。回读 `data/local-artifacts/score-release-jobs/com.$(id -un).alphanexus-next.release.<标的>.<交易日>/` 中的 `armed.json`、`started.json` 和 `state.json`。机器须登录、唤醒且网络可用。超窗停止，未经核验保持未完成。新交易日或不同版本不能沿用原任务。

> 2026-11-24 历史版本见[评分历史与质量](../research/contracts/score-history-quality-v1.md)。序准、值准各给评级；分布列三档实数和最密 2 分区间，集中超过 35% 时复核。日历及数值完整性、分布异常调查和策略功能仍各自验收。[基本质量计算规范](../research/contracts/score-meaning-v7.md)继续提供经济条件和支持量，旧报告按冻结版本恢复。

> 历史评分规范（2026-10-28）：[四项检查v6](../research/contracts/score-meaning-v6.md)取代新增评分的均匀分布硬门槛；分布仅诊断，严格保序和共同v6经济/工程要求继续执行。旧合同与冻结报告保持，重评不自动切换线上。

# 评分研究与发布工作单

旧版研究复算采用共同 v6 经济要求及 meaning-v7/distribution-v4/quality-v8 冻结内核。研究交付和发布展示读取上方现行口径。原研究观察可沿旧工作单在隔离环境复现。工程准备通过、正式切换、八门禁完成、独立收益验证是四件事。

## 默认顺序和停止条件

| 阶段 | 入口和证据 | 失败后的动作 |
|---|---|---|
| 定位当前状态 | `run_score_research.py asset-status --asset <资产> --brief`，实际 profile、current、deployment | 当前部署只读 deployment；旧研究阶段不能覆盖它；需判断服务现状时另查实际路由 |
| 评分算法研究阶段 | 按[阶段合同](../research/contracts/score-stages-v1.md)有限开发，`freeze-algorithm-review` → `review-algorithm`完成全部序准及必要升级对照 | 失败返回算法研究；不足明确保留；无合格者可有限收尾，但不交接正式映射 |
| 评分映射阶段 | `freeze-score-iteration`消费同版algorithm_review → `iterate-score`，完成保序、值准、分布调查和策略 | 原算法证据不符先返回算法研究；分布单独异常先调查；仅按批准的有限研究处理不足 |
| 归因与余量 | `score_workflow.py review --spec review-spec.json --output review.json` | 口径或标签不同不声称纯映射收益；剩余预算不自动续杯；靠近门槛只披露，不增加隐含否决项 |
| 工程准备 | `run_score_release.py --initialize-runtime`统一初始化评分历史、评分效果和策略账户；再完成隔离续算/回滚/浏览器及共用`prepare` | 缺档案、账户、同版当期原始分数或证据，均阻断准备和切换 |
| 正式切换 | 明确授权后 `run_score_release.py --apply ... --readiness readiness.json` | 锁冲突、输入/代码/路由变化、空间不足阻断写入；原值恢复走既有回滚，不覆盖全库 |
| 实际验收 | `score_workflow.py monitor` 提取真实 scheduled 报告，再执行原八门禁检查器 | 尚无真实巡检不得手工制造通过；自然跨日等保留待验证；监控越界进入既有问题复核，不自动重拟合 |

所有命令前缀为项目 `.venv/bin/python scripts/`。`prepare` 不执行 shell、不停止服务、不激活模型；资产适配仍负责公式、来源、种子、服务范围及真实浏览器交互。新发布不得绕过共同入口调用旧激活脚本。

## 变更披露与分布余量

阶段统一称**评分算法研究阶段**与**评分映射阶段**。算法阶段的完整序准结果按精确版本复用，映射与发布继续核对未退化及最终分数；工程准备不成为补做金融寻优的入口。流程修订不更改数值门槛，也不自动重评已部署模型。

每次变更明确六项 before/after：`return_model`、`score_mapping`、`input_vintage`、`evaluation_cohort`、`evaluation_rules`、`execution_rules`。填精确版本/指纹，不只写“未变”；evaluation_rules 应含收益、现金、币种、日历、取样时钟、支持规则和合同版本。执行规则不变也要重算四类策略对照，因为相同排序不等于相同仓位。

工具按 signal/entry/exit/horizon 对齐完整持有身份，使用共享分组内核重算共同队列 G；重复、空身份、缺值不静默丢弃。标签或评价规则变化时 G_delta 不给出可比结论。收益模型或输入版本变化时，仍可报告同队列差异，但不得归因于纯映射。新旧完整窗口另列新增/消失起点。这个对照不替代严格每日保序、并列和系统删除验收。

`review-spec.json` 接受 `result`、`distribution`、可选 `feasibility` 和 `change`。文件引用统一为绝对 `path` 与 `sha256`；distribution 可引用 meaning-review.json；change 含六项 before/after 与 old_rows/new_rows 引用，CSV/JSON 持有表须具备完整身份和 score/simple_excess（或可由共同内核转换的 log 标签）。原生/代理、现金、币种、可用时钟必须由适配者在 evaluation_rules 明确，文件哈希不认证来源真实性。

旧规范余量为“实际值距离最近边界”；新distribution-v4中这些边界仅是历史诊断参考，每项qualification_gate=false。余量本身，直接读取绑定报告的规则，报告中位数、各分箱、滑动集中度、CDF 和端点余量，附年度/滚动结果。逐相位和主/辅助支持、删年敏感性仍读原完整验收，不能用余量报告代替。小余量是观察提示，不预设新门槛，不承诺未来永远通过。每版仍按[图形合同](../research/contracts/research-visual-review-v1.md)交付评分时间曲线、分布与 G/策略对照；单纯工具改造不新增金融试验或无意义的新曲线。

不可行证据须给 `scope`、`exhaustive:true`、`intersection_count` 并绑定原计算材料；仅“未找到”或预算耗尽不得写成全局不可行。

## 工程工作单与恢复

### 评分上线同步启动两类跟踪

评分上线完成包含当期原始评分、评分效果、策略跟踪三者同版就绪。两类跟踪不能留待用户再次要求；初始化在发布准备中执行，页面GET只读。真实到期收益尚未积累时显示待积累，不妨碍已配置的运行监控；缺档案、混版或到期缺失属于运行缺口，不能以样本不足隐藏。

统一入口先在候选基础库的独立SQLite副本初始化，完整成功后才产出`prepared.sqlite`和`startup.json`：

```sh
.venv/bin/python scripts/run_score_release.py --initialize-runtime <startup-plan.json> --stage research-observation --db <primary.sqlite> --output <new-runtime-directory>
```

正式阶段使用`--stage qualified-score`，并与计划内阶段一致。该命令不切线上路由，不取新行情、不改公式；基础库须已有相同模型经当前来源准入的原始分数。所有输入引用均为`path/sha256`，相对路径相对于所在计划或效果包。计划结构：

- `schema_version=score-launch-startup-v1`；`identity`含asset、model_version、model_definition_id、target、stage，可含已确定的tracking_id。
- `base_db`：冻结的候选基础库引用；`seed`：冻结账户种子引用，缺账户时必须提供。复用共享账户初始化、执行合同与评分历史初始化；已有同版账户复用，不重置净值。新模型/规则仍使用独立跟踪版本。
- `tracking_snapshot`：可选已捕获的自身行情/同币种现金跟踪输入引用；沿共同账户推进规则补做当期估值，错过的执行不会补造。缺少当期估值即阻断。
- `effects`：缺评分效果档案时必须提供的冻结包引用。包使用`score-launch-effects-v1`，声明同一asset/model_version/model_definition_id和`sample_identity={kind:native,subject:<asset>}`；`rows`、`standard`、`support`分别引用JSON收益行、共同评价标准和支持规则，`source`保留来源边界与实际native_mature_n。训练适用性/真实训练量逐行明确，历史分数须与本版冻结路径一致。指数/代理不能重标原生。
- `space_budget`：simultaneous_copies、extra_bytes、reserve_bytes，沿公共容量检查。

已有同版效果档案可以直接复用；声明新资料与既有资料不同时拒绝覆盖。空历史只接受既有未准入研究观察合同允许的、明确原生成熟样本0的档案，不给正式资格填空。初始化失败保留`incomplete-*.sqlite`用于诊断，基础库和线上路由不变；同目录再次执行只复用完全相同输入与冻结结果，输入或副本变化须用新目录。

完成初始化后，将结果接到隔离主库，实际完成续算、回滚和浏览器检查，再以新候选库引用生成下面的工作单。`prepare`与每次`--apply`会重新读取候选及隔离库：当期准入原始分数、共享策略×费用全部账户、效果档案及四项运行完整性检查必须齐备，写入`readiness.startup`。不接受只有`ready`标签或仅页面有曲线的证明；旧readiness缺此绑定须重新准备。QQQM主库内候选与独立观察库均受同一校验。

本变更只约束新发布，不迁移已运行账户，不追改旧发布资格；初始化回执不替代金融前置、实际scheduled检查或八门禁。

`prepare --spec work-order.json --output <准备目录>` 的工作单字段：

| 字段 | 内容 |
|---|---|
| identity | asset、model_version、model_definition_id、tracking_id、target、stage（qualified-score 或 research-observation） |
| primary_db、package | 明确生产主库绝对路径、金融前置包文件引用；prepare 只读业务库 |
| isolated_db、isolated_dependencies | 完成演练并静止的隔离主库引用、关联模型库/外部证据引用；非 QQQM 路由到的模型库也必须隔离并绑定 |
| as_of | 带时区的演练时刻，对应 identity.target |
| route | 观察模型的 prepared_db 引用，或 QQQM 的 bundle 绝对目录与 bundle_files（完整相对文件名→SHA-256）；绑定实际待切对象 |
| preconditions | 将要采用的配置等文件引用；不包括秘密内容；变化必须重新准备 |
| space_budget | simultaneous_copies（至少 1）、extra_bytes、reserve_bytes；按发布同时存在的副本、模型库与材料估算，不能把通用工具的单库大小当全部空间 |
| change | 前述六维归因与 old_rows/new_rows 引用 |
| evidence | continuation、browser、backup 三份结构化证据引用 |

continuation/browser 回执含 status=passed、完整 identity、`implementation()` 返回的当前代码/合同/依赖版本指纹及 artifacts 文件引用；前者引用新增一期出分→质量→各账户→回滚的实际演练材料。browser 额外含 environment=isolated、isolated_db 引用、screenshots 引用、已验证 interactions、default_layout_checked=true；必须来自真实浏览器，工具生成 HTML 不是交互或视觉验收。执行者写入的事实声明仍需审阅，哈希不能证明实际做过检查。

backup 用 `snapshot --spec work-order.json --output <新快照.sqlite>` 生成：源库经 SQLite backup API 取得 WAL 一致完整副本，执行 integrity_check，旁边生成 `.receipt.json`。不裁金融数据，不覆盖已有目标。多数据库逐一备份并纳入原 preservation_rollback 门禁；准备回执强制绑定主库备份，不声称替代全部备份及旧行业务保全。

prepare 实际调用产品读模型和完整页面渲染器，导出 product.json/page.html；检查分数、历史、账户的版本/定义/目标以及当前质量或未准入阶段。默认收起的评分历史需显示两个评级、实际分布与原验收标识，展开后核对逐日分档和可交互曲线。研究观察另核对未准入阶段。全部页面交互和逐策略账户推进仍由真实浏览器及原门禁检验。

完成步骤带输入/输出指纹，重复 prepare 可复用；修改输入后旧目录拒绝复用，使用新目录。未完成步骤留下的部分输出也不覆盖，保留失败证据后换目录重做。源码/数值合同/静态资源/依赖版本改变使旧准备回执失效；正式评分跨过当前目标交易日也必须重新准备，不能拿昨日检查放行今日切换；冻结历史发布包仍使用其旧运行时，不用新门禁追改原资格。

发布锁按主库实际路径序列化参与共同入口的操作；它不能阻止其他工具写库。切换前仍需停既有写者、清队列、检查静止状态，保护业务行并复核配置和路由；CLI 验证准备回执后才调用原成对路由。不要把锁或一次校验称为所有外部写入的事务隔离。

`monitor --spec work-order.json --output scheduled.json` 使用 primary_db、identity、since（发布开始的带时区时刻），要求真实 scheduled 完成、报告与 tick 相互关联且时间包围、同模型/定义/账户/目标、本轮实际执行的质量检查通过。全局 tick 可 degraded；只证明该资产证据已提取。将其中 tick/report/checks 引用交给原发布完整性检查器，效果档案等其他门禁不由提取器授予通过。

## 共同规范修订生命周期

先定位错误种类，再考虑规则。修订前固定：原版本和失败项、样本/机制或有范围的不可行证据、候选修改理由、影响范围、用户授权引用、拟采用的新版本。不能看到哪个阈值卡住就逐资产放宽。

随后在同一冻结数据上并列重评旧/新规范，保留所有失败、原金融预算和受影响资产列表；修改共同合同及检查器，再给受影响资产单独重评资格。旧报告原判定不变，不继承新版通过；不得把诊断项变成暗门槛。规则修订、新映射、新收益模型分别标记；每次报告回答“改了什么、为什么、G/策略有什么变化、还缺什么”。

2026-10-28已按明确授权取消均匀形态门槛、改为诊断并限制不充分支持区域的用途；共同v6经济阈值与保序继续保持。后续修订仍遵循上述证据与授权流程。

## 当前部署与历史研究

`deployment.json` 是当前已登记部署的唯一来源；实际服务是否采用它另行核验。current.json 中历史阶段保持原内容，通过 historical_stage_records 显式标记其时间属性并指向 deployment，不把历史的 not_deployed 当成当前部署状态。更新导航后重算其 basis_sha256；不改写封存报告和旧发布包。

> 2026-10-28 历史口径：当时的用户报告统一使用**序准、值准、分布、策略**和**通过、不通过、样本不足、待检查**。完整要求及版本边界以当前四项检查合同为准；序准失败先检查并优化评分算法，值准问题才检查保序映射。

六标的策略跟踪复算接入准备、切换前复核和上线监测。准备阶段使用候选标的的隔离账户和其他标的的在用账户。复算逐项核对收益、净值、最大回撤、夏普率和卡玛比率的原值、页面读数及缺值原因。每标的覆盖两个期间、三档费用、三种策略，回执绑定账户版本和读数摘要。代码清单安装同样在写入成功回执前执行此项。上线监测读取实际 Web，工作单可通过 `product_url` 指定该部署的地址。

单独复核正式服务时，在项目根目录运行 `.venv/bin/python scripts/check_tracking_metrics.py --db data/runtime.sqlite --url http://127.0.0.1:8767`。程序以非零退出码表示验收失败。

### 2026 年 12 月 15 日五标的时效复核

[本轮容差](../research/contracts/score-timing-review-20261215.md)只作用于所列标的和已固定的取值候选，不影响 A500 已归档的无退步报告。看到结果后作出的取舍须标明。已有绝对评级、风险约束和实际收件限制保留。没有不同取值的标的保留在用版本。

使用 research/score-input-timing/round_catalog.py 生成隔离的同用途 L2 目录。research/score-input-timing/file_timing_round.py 读取已冻结的候选目录、实际收件和原生面板，用同一发布台账格式在独立目录归档。正式包预检重新计算全部指标和候选分数。旧运行树只识别旧规则，严禁将新规则下的报告写进未兼容的线上台账。先核对报告指纹、取得对应候选的明确批准，再在兼容版本下按原身份接入发布器并完成工程验收。QQQM 保留原有独立模型包和激活路径，不能借用 A 股观察库或变更模型资格。仅完成隔离预检不能宣称上线。
