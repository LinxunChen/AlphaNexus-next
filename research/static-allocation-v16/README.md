# V16独立研究工作流

本目录补齐任务05的完整研究代码，原冻结参考包`research/static-allocation/`保持不变。日常仍由用户在Codex中描述研究问题、输入截止日、固定条件及计算预算，再由Codex通过独立研究入口执行；不需要操作Web研究界面。

## 能力与当前边界

- 已迁入原V16搜索、分层筛选与精炼、完整稳健性复核、六维Pareto/最大遗憾与27组尺度敏感性、历史候选防漏、人工校正、reader-v5报告及独立审计代码。30份旧研究模块及纯合同提取的来源和执行哈希见`provenance.json`；全量V15预演还需要`preflight-materials.json`列明的39份本地材料。
- 小预算诊断真正执行搜索/精炼、完整复核、选点、结构变体、图表/报告和独立复算审计。诊断域含旧冻结参数及有限参数块重组，只证明执行能力；最多24套筛选、两个候选加一个人工变体复核，原资产池、月度3/30、现金、FX和所有候选门槛保持。诊断报告及分享图明确标识，不能晋升为新配置建议或原百万级搜索一致性证明。
- 全量`run/resume`调用原`run_static_allocation_v16`，恢复原预算与筛选顺序。没有用户另行明确授权时，拒绝启动，不以诊断结果替代完整搜索收敛。正式报告只有在原独立审计通过后生成；小预算产物不能通过该入口变成已认证报告。
- 原研究池已接入新版独立采集与治理：9个物理资产/代理由Yahoo/Tushare采集，汇率DEXCHUS及美元现金SOFR由FRED采集，人民币现金采用Tushare Shibor3M。研究仓库和产品库隔离；日常运行不读取旧项目。历史canonical导入入口保留作显式离线导入，日常最新研究使用下方专用入口。
- 每次refresh按需完整回读两次，检查身份、交易日覆盖、OHLC/复权/行动、宏观数据及原准备器条件。两次稳定才采用新版本；失败保存原因和原始响应，保留前版材料，但freeze/diagnose拒绝将前版冒充最新。没有接入产品定时服务，也未建立任务06的生产调度。

## 运行入口

既有新版`.venv`和锁文件增加`pillow==12.2.0`，只安装在项目隔离环境，用于原报告分享图。没有全局依赖或用户配置变更。代码在独立子进程运行，避免与旧冻结包的同名模块相互污染。所有研究产物仅写`data/local-artifacts/`，不写产品库。

最新输入日常操作（从新版项目根目录执行）：

```sh
.venv/bin/python scripts/run_static_research.py refresh
.venv/bin/python scripts/run_static_research.py status
.venv/bin/python scripts/run_static_research.py freeze
.venv/bin/python scripts/run_static_research.py diagnose
```

默认独立仓库为`data/local-artifacts/static-data/`，可用`--home`选择该隔离树内另一目录；`--as-of YYYY-MM-DD`限定采集截止日，拒绝未来日期及已采用版本倒退。refresh自动冻结并校验，freeze回读已采用的不可变快照；diagnose总是绑定该仓库最新通过治理的版本，仅运行24筛选/3完整复核。专用入口没有完整搜索开关。

联网前提是新版私有文件`data/private/static-research.json`（已忽略、权限0600）：`tushare_api_token`及可选`tushare_http_url`、`proxy`。凭据由本机现有配置一次性迁入，运行时不回旧项目找凭据；换机器需单独配置，不提交或输出令牌。FRED无需密钥，Yahoo使用仓库专属缓存。代理仅作用于本次进程，不修改系统配置。采集包含长历史，两次完整读取会消耗供应商配额；临时限流有界重试，失败后可重新refresh，不自动绕过门禁。

本轮完整禁止旧项目访问的操作系统验收使用：

```sh
sandbox-exec -f .scratch/first-release/evidence/task05/independent-data/deny-legacy.sb .venv/bin/python scripts/run_static_research.py refresh --home data/local-artifacts/static-data-independent
```

同一前缀执行freeze/diagnose；专用CLI与计算子进程还内置旧目录Python访问拒绝。OS沙箱验收与Python探针分别留证，不将探针当作完整系统隔离。

既有冻结及完整V16接口仍可使用：

```sh
# 合同、执行模块和V15预演材料检查，不启动搜索
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-preflight

# 小预算端到端诊断；默认15分钟进程组预算，超时连同子进程停止
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-diagnose

# 显式来源，先门禁、再一次事务读取、完整性/执行语义核验、原子发布
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-snapshot --source-db /absolute/path/to/canonical.sqlite

# 已有实验状态；不会启动搜索
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-status --research-directory data/local-artifacts/<experiment>
```

未指定`--out`时新建时间戳目录；`--research-directory`指定实验，`--out`保存紧凑摘要；`--static-snapshot`指定已通过治理核验的快照目录。来源不合格时退出1、`status=blocked`、不发布快照，不用旧日期伪装最新。

最新快照校验包括：全部9个物理标的的clean/revision和唯一来源、价格有限正值/无重复、各市场已收盘日历覆盖、本地交易日价格完整性、原代理有效边界、宏观必需项和重复vintage拒绝；随后用原准备器再次验证FX/现金可见时间、最大延续和实际执行条件。保存输入SHA-256、配置身份、实际读取时间、覆盖及门禁状态。历史PIT仍未验证。针对原准备器的样本边界作一处明确适配：只由逻辑资产最终原生标的决定终点，已到期代理不截短后续区间；切换与逐日有效价格检查不变。快照预检同时断言实际研究终点达到各市场截止日。冻结样本的数值保持另有复算证据。

全量模式必须在另行授权后使用`v16-run`及`--authorize-full-search`；`v16-resume`使用同一实验和授权开关，合同/输入/实现改变则拒绝恢复。`execution-identity.json`额外绑定完整执行模块清单、runner、配置、预演材料、快照适配器及实验spec/输入；缺失或变化时恢复、审计和正式报告均拒绝继续。代码没有默认启动全量搜索。预算超时可以恢复已完成分片，不能将恢复读盘耗时当新计算吞吐。

完成全量计算后，`v16-audit --research-directory <dir> --static-snapshot <独立比较快照>`调用原审计链，检查原门槛、历史候选、搜索收敛及同源报告；`v16-render`只接受已认证结果，调用reader-v5。审计的输入是明确冻结的比较快照，不能把某个历史快照比较说成实时数据认证。任何采集、快照与对比截止日不同都须在研究说明中标注。没有自动发布、正式权重调整或生产切换。

## 结果查阅与保留

`workflow-status.json`是最后操作状态，worker日志保留先前成功/失败请求；诊断还保存`preregistration.json`、冻结输入、各筛选分片、`screening-records.json`、`selection.json`、完整`reviews.json`、人工变体、Markdown/技术附件、SVG/ECharts/PNG及`certification.json`。诊断认证状态固定为`not_certified_diagnostic`。

全量结果沿原V16的`spec.json`、`run-contract.json`、`result.json`、分片与复核缓存、独立`certification.json`、人工校正和reader-v5模型保存。原资产和基准配置固定，不因为Web使用QQQM/518850替换QQQ/518880。

V15 预演材料已按 [清单](preflight-materials.json) 迁入。恢复时携带本项目的 `data/local-artifacts/static-allocation-full/source/V15-preflight/` 和 `data/local-artifacts/static-allocation/source/`，两处均在 Git 之外。`scripts/migrate_v16_workflow.py` 仅用于首次迁入。

独立数据治理证据见本轮验收（需本机材料）。完整参数搜索未执行，不能宣称已重新得出原最优配置；06不推进。

已有本轮最新快照及结果：`data/local-artifacts/static-allocation-full/latest-source/snapshot-run/snapshot/`、`latest-source/diagnostic/`。新研究先生成新快照目录，再向`v16-diagnose`传`--static-snapshot <新快照目录>`；不要覆盖已有输入或复用旧目录冒充新实验。日常在Codex交互给出问题与预算即可。


独立仓库`state.json`指向最新状态，`runs/<run-id>/`保存两轮共24份压缩原始响应、接受输入、canonical.sqlite3、快照、progress和report；失败目录也保留。report/manifest绑定来源版本、合同与实现哈希、输入及原始响应SHA-256，结果在`experiments/<id>/`查阅。迁机器应连同忽略的原始材料与历史归档一并携带，逐项核验；仅Git不包含私有设置和这些大文件。

保留原前复权价格容差（6有效位、相对1e-5/绝对1e-6），两次同源稳定性不是独立供应商交叉认证。宏观原始FRED receipt没有历史真实发布时间；为保留旧研究语义，canonical release_date采用观测日兼容标记，严格下一估值日才可用、最多延续5个来源交易日。历史PIT仍未验证，不因联网更新升级资格。原515180/510300代理退出及原生切换、518880、QQQ、现金/汇率、核心80%与全资产月度3pp/30%均保持。
