# AlphaNexus 持续研究操作说明

候选不再逐日采集。旧 `observe` 仅返回停用说明，不读写研究台账。正常收尾只执行 `review`，无需再执行 `report` 和 `watch`。正式量化评分和因子补证照常运行。

本轮 base 是冻结时的比较基准，opt 是按正式路由核实的现行版本，exp 是有编号和指纹的候选。用线上版对照时写明 base 与 opt 相同。模型的“研究观察”资格另列。历史原分、重建样本和真实前向样本分开统计。

## 个人安装如何启用

想先做单次研究，可以直接运行 `.venv/bin/python scripts/run_score_research.py shared status`。还没有研究记录时会返回 `uninitialized`。手工研究以自己的原分和模拟账户建立样本。没有合格记录时，计划会显示等待。无需先开通自动任务。

### 先核对程序

进入已初始化的项目目录。以下命令不启动实验，不发送周报，也不修改系统调度。

```sh
.venv/bin/python scripts/setup_local.py doctor
.venv/bin/python scripts/release_research_cycle.py test
.venv/bin/python scripts/release_research_cycle.py status
.venv/bin/python scripts/weekly_data_review.py status
.venv/bin/python scripts/run_research_cycle.py status
```

`test` 核对本机六个模型、实现和来源。首次运行尚无本周深检报告是正常情况。若想查看缺失样本会怎样处理，可以运行一次隔离计划，把结果留在演练目录。

```sh
.venv/bin/python scripts/run_research_cycle.py plan --rehearsal data/local-artifacts/autonomous-research/first
```

### 用自己的任务接续

按[日常使用](operations.md)启动网页与后台，保持电脑在线。自动审阅需要已登录、能在本机目录运行定时任务的 Codex 环境。AI评分使用的命令行工具本身不会替你创建定时任务。需要接收周报时先配置自己的 PushPlus 并核对接收端。没有实际审阅和渠道回执，不能完成交付验收。

在自己的调度工具中创建两个**本地项目任务**，选择同一项目根目录和合适的模型与推理强度。按北京时间设定。可将下表的工作说明作为任务提示词，先明确自己的取数、调用与消息授权。

| 时间 | 任务工作说明 |
| --- | --- |
| 周二 13:30 | 从本项目读取 `.agents/skills/alphanexus-next-data-quality/SKILL.md`。按个人安装流程核对本周深检、来源、原分、账户和页面。交付审阅报告并核对原回执。缺少证据时注明范围。 |
| 周三 21:30 | 读取 `docs/autonomous-research.md` 和项目的量化评分研究技能。检查 status 和本周审阅回执，再按本文的 plan、分项研究和 review 步骤执行。无可用样本时记录等待。不得自行切换模型或修改账户。 |

找到**周三任务**的 ID。以下命令会在当前安装登记启用日期、任务 ID 和代码版本。将示例值换成自己的 ID。命令不会新建、修改或启动外部任务。

```sh
.venv/bin/python scripts/release_research_cycle.py apply --automation-id YOUR_WEDNESDAY_TASK_ID
.venv/bin/python scripts/release_research_cycle.py status
```

`first_review` 表示下一个周二深检班次，`first` 表示随后周三的研究日期。更早的班次不算漏跑。看见 `scheduled_run_verified: false` 表示仍需等待自然调度。周三会按真实线程、任务 ID、工作目录和触发时间核对本地调度记录。缺少这些证据时不能把手工执行算进自然验收。两周交付和首个月报的结果用 `.venv/bin/python scripts/check_research_acceptance.py` 核对。

升级后在相同目录重启两项服务，先执行 `test`，再使用同一任务 ID 执行 `apply`。首次日期与旧登记会保留。需要暂停时停用自己的两项调度。后台仍会记录已登记但没有按期收到的回执。

### 备用研究与模型发布

个人安装的 `standby` 只在同周报告和研究计划完整、候选满足条件后建立本机备用资格。文件保存在 `data/local-artifacts/research-cycle/standby/`，半小时后下一次研究会重读证明并核对原件。备用池仅供研究，正式因子目录和量化评分模型保持原版本。正式切换须按[量化评分发布流程](score-release-workflow.md)另行核验和批准。

## 运行边界

本地 Codex 负责提出问题、判断研究价值、编写隔离方法、核对证据和交付。现有 worker 继续原有业务，在研究到期或中断时核查进度。量化评分候选按 v4 历史回测申请晋升。候选无需逐日在线出分，正式版本的原分和上线后效果跟踪继续留存。启用前只能使用下列演练目录。仅授权通过验收的联合研究和受限备用资格发布。正式模型等重大变更另按具体报告审批。

| 北京时间 | 入口 | 交接 |
|---|---|---|
| 周三 22:00 起 | 原 worker 在既有五分钟轮询中判断是否到期 | 到期后检查启动和收尾，未结束或漏跑时每小时复查。仅恢复已登记且中断的实验，正常收尾后本周停止启动研究进程 |
| 周二 10:30 和 13:30 | 原深检、独立审阅 | 周报交付回执、问题状态、因子补证。读上次研究的阻塞和经验 |
| 周三 21:30 | Codex 联合研究 | 读取本周回执和最新证据，完成下述流程。22:00 起监督启动和中断 |
| 首个周三 | 同一次 review | 汇总上月实验和当前存量。月报摘要合入下周二原消息 |
| 季度 | 原静态配置任务 | 独立，沿用原授权 |

不增加外部调用额度。AI评分算法、账户、策略、交易、来源切换、新服务、凭据、生产代码发布与评价标准不在研究授权内。原低风险运维白名单按周检规则执行。重大事项由 Codex 展示完整材料，PushPlus 沿原通道发送脱敏提醒。保持每项通知的首次发送、受理、渠道送达和用户收悉的区别。

## 命令与留痕

在项目根目录执行。下文子命令都使用 `.venv/bin/python -B scripts/run_research_cycle.py`。默认目录是 `data/local-artifacts/research-cycle`。演练必须对每个命令附加相同的 `--rehearsal data/local-artifacts/autonomous-research/<名称>`。演练只读业务数据，不登记正式报告，不触发真实发布。正式写入要求已启用且双服务、目录与评价代码一致。

```sh
.venv/bin/python -B scripts/run_research_cycle.py status
.venv/bin/python -B scripts/run_research_cycle.py plan
.venv/bin/python -B scripts/run_research_cycle.py resume
.venv/bin/python -B scripts/run_research_cycle.py review
```

1. 定时任务第一步核实真实模型和推理强度。读项目规则、数据质量和量化评分研究技能、因子库及 v4 规范。读取 status、plan。若 already_reviewed 为真，核实原回执，避免重复执行。resumed 表示复用同一周未完成的计划。同周完整交付可用。部分回执单独不能放行。若定时原报告已验签、全项目冻结清单补检齐备、深检遗漏逐条核实，另存研究补证。历史缺分还需核实当时确实没有原分、已登记处置、后来有同版有效原分和九条账户记录。每次使用重新核对，保留原报告状态，不能替代首次自然验收。摘要是否受理另验。检查 carry，先 resume 已登记工作。再从 context 核对 unfinished，按原授权接续尚未评价或未审图归档的实验。暂停和待决定的批次不得提交或关闭。启动时间、心跳、重试和产物均可追溯。缺少当周独立审阅时继续审查来源和收集问题，停止新增试验。读取周二逐标的原分核验和未关闭的紧急事项。单标的原分不符、未更新或面板核验未通过时，只阻断相关方向，分别见 quality.blocked 和 panel_errors。
2. 按 plan.factors.focus 核对每条原件，默认需求、探索、增强分别至多 5、3、2 项。研究价值要结合覆盖、重叠、机制和维护成本。使用 `screen --input 文件` 提交 findings 字典，以任务 ID 为键，每项给出 mechanism、overlap、coverage、evidence、restart。没有价值也应说明原因。evidence 和下文的文件引用都用绝对路径及原始字节 sha256，由 score_promotion_research.reference 产生。禁止把待补来源或同名字段当作资格。
3. `need --input 文件` 登记新的字段缺口，包含 identity、missing、reason。identity 写明 asset、field、use、source、source_version、window、cutoff、definition，计算特征还需版本及定义。按标的、用途和时间证据去重。对需要低风险修复的缺口，周二由原周检入口核对业务实况并跟进，禁止直接写质量结论。已有固定核验器跟踪实际收件。无核验器、无法证明历史可见性时，在 drafts 记录研究预登记、来源、预计日期、反例和算法，保留待补证状态。
4. 同级优先等待更久且资料充分的任务。无新增信息时允许零实验。沿用各标的历史禁用方向和更严预算。每周最多两个标的、各三个新单项，同方向累计至多三轮，伯克希尔按档案限制一轮。按同一标的、单项变化类型和历史轮次计数。已导入且可明确对应方向的旧轮次占用同一预算。所有拟比较的变体事先合并登记，不能换目录或调种子重置。首次执行失败时先查原因并 resume，最多两次重试。重试耗尽记入 exhausted 和失败经验，保留已扣预算，其他研究继续。基准、逐项删除和压力检查只验证既有假设。组合只允许至多三个独立合格单项，使用 score_combination.validate_combinations 验证所有必要的重新拟合和删除路径。
5. 按项目 [score-research Skill](../.agents/skills/score-research/SKILL.md) 的[共同操作](../.agents/skills/score-research/references/research-procedure.md#手工与自动研究的共同操作)完成量化评分迭代。周额度仅限制自动研究，手工按用户当次授权执行。自动续做计入本周标的数，原登记不重复扣实验数，新实验正常扣减。共用历史去重、累计轮次和停止条件。优先处理失效风险，然后接续已授权的手工研究，核对新因子与成熟样本，再处理有证据的模型弱项或新机制。按原授权执行，暂停、待决定、不支持或正在运行的任务保持原状。
6. 执行 review 并核对封存结果。review 已回读审批并生成到期月报，report 仅用于单独复核。后台按到期状态启动监督，仅在异常或中断需要诊断时手动执行 watch。记录未成熟、负例、下一次值得重启的条件，按项目规范回写研究档案，保留证据指纹。普通实验失败或无信息静默留档。研究目录和已登记证据按[产物合同](artifact-storage.md)保留。

台账用独立 SQLite。events 追加状态，latest 提供每个身份的最新值，trials 按实际登记扣减。查原件用下面的只读方式，也可按 asset、kind、state 过滤。

```sh
sqlite3 -readonly data/local-artifacts/research-cycle/ledger.sqlite "SELECT category,identity,payload FROM latest WHERE category IN ('task','lesson','history') AND json_extract(payload,'$.asset')='159361'"
```

## 备用资格与回滚

以下为原托管发布目录的操作记录。个人安装执行上文的本机流程，不能沿用托管服务的部署工具和批准。

在 review 返回后核对封存计划和周二原回执。仅在当周正式运行状态为 complete、且计划出现 publishable 后，执行 `.venv/bin/python -B scripts/release_research_cycle.py standby`。仅受支持的两个固定核验器可以生成新资格。重新读取自然收件和独立复算原件，资格限定在备用池，qualified_use 只记录拟用方向。正式用途查询、模型、AI评分选取和备用切换规则均不改变。不得原地修改发布树。核验重合、错源、缺证、版本变化或测试失败均停止发布，交 Codex 提供具体证据，不手工改库。发布开始后半小时才生效，切换未能及时完成即回滚。

本机程序升级复用三份指纹锁定的运维工具和数据库恢复点，保留原启用日、首周、调度绑定和台账。执行 `.venv/bin/python -B scripts/release_research_cycle.py test` 仅生成独立副本、核对原分及 54 个账户场景、页面、模型和启动配置。通过后需要一次正式授权，才可运行 `.venv/bin/python -B scripts/release_research_cycle.py apply`。发布失败保留 operation.json 和原启动项，切换过程按原服务和原配置回滚。生产数据库不随代码倒退。启用后的验收同时看两周自然交付及首次月报实际回执。

## 自然运行验收

schedule.json 登记周三 Codex 任务 ID，首条 plan 通过当前线程和项目路径只读核对本机 Codex 调度记录。允许计划时点前 15 分钟到 22:00 的调度偏移，缺证、人工执行或补跑不能替代自然验收。首次验收尚未完成时，在周三和月报并入周报后运行 `.venv/bin/python -B scripts/check_research_acceptance.py`。通过后关闭自然运行验收任务（需本机材料），停止专项检查。程序只读核实启用记录、首两周启动时刻、当周独立周报回执、研究封存、六份输入、漏跑和首次月报在原消息中的受理证据。未启用、未到期、缺证和已核实分别报告。另查实际运行期间的服务版本、通知审计、研究资源消耗和业务异常。服务受理不等于用户收悉。真实因子到期、晋升及发布另按各自原件验收。

验收结果的 `panel_gaps` 会即时列出已冻结的正式计划缺少哪些标的及原因。周六之前仍显示等待。后续隔离回放不会改变当周输入或验收结论。

## 在用版本与每轮取数

自 2026 年 12 月 16 日起，每周三北京时间 21:30 启动，22:00 起检查进度。更早的周次按原班次核验。自动与手工正式入口先核对 Web 和 worker 实际运行版本，用该版程序和因子目录执行，项目内读取资产档案和授权。已批准、待发布、已切换且验收通过要分开。当天安排换版的标的先核对验收结果，尚未完成的暂缓。

每轮 plan 核实实际在用模型、原分和账户行情，检查 panel_refs、panels、panel_errors 和 quality。研究冻结时，以同日同版最后通过准入的有效收件为准。有重算时，按原分与修订各自的时点、用途、来源、原件及分数分别复核，另查当前有效性。保存 original、original-snapshot、selected、snapshot 及准入标识。当日存在真实冲突、停用或未核实的新记录时暂缓。

若新账户首日行情与基准、上期研究都不重合，沿账户行情回执逐段往前核对。每段要有唯一的同标的、同市场、同来源版本原件，核对时间、指纹、完整交易日及交界日复权开收盘。只接续行情和现金收益计算所需的利率，按当前模型重算全部特征与量化评分。任一段不符就暂停该标的。

训练及回测只用当时可得期次，沿用已批准模型的历史时点推定、固化训练参数和校准口径。数据修订或模型变化生成新文件，原研究和线上记录保持不变。跨期现金收益按同一利率规则计算。受限于短行情窗口时，使用已核实的上期行情衔接。辅助样本沿用单列的冻结区间，不视为最新原生样本。每个标的只允许使用当前清单 research_columns 中的新增列，按 research_features 追溯定义，逐一检查原生有分日和辅助开发日。缺失、非有限值和窗口不足都不能缩窗凑数。A500 的 fast、slow 分别为当日市净率周期指标相对 21、126 个交易日前的变化，先拼接同来源原始序列，再按当前算法重算完整窗口。研究可用不授予上线资格。

正式计划已生成冻结输入时，无需调用 prepare。额外准备数据需在新计划中核实，不能替换已登记批次。无有效原分、验收与实际版本不一致或输入缺项的标的暂缓，不沿用过期文件。周报部分完成时只认程序核实的同周补证，仍有缺项就只做筛查、登记和跟进。核验自然运行时，周二原报告必须已获渠道受理。部分完成的周报还须核对唯一原件、同周补证、冻结时的指纹和原始检查记录，冻结后补证不能倒填。周报原状态保持不变。仍要求真实自动启动、六份输入、完成封存和首次月报的实际受理。
