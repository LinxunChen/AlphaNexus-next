# 新版研究入口

以下命令从项目根目录执行，按问题选用。冻结复现见[归档说明](../../../../research/static-allocation/README.md)，完整实验见[V16 工作流](../../../../research/static-allocation-v16/README.md)。两份说明保留了迁移时的默认值。当前行情来源以[数据合同](../../../../src/investment_assistant/static_data_contract.py)为准，成本实验的默认输入以[执行代码](../../../../src/investment_assistant/static_research.py)为准。

## 复算与成本检查

- `static-validate` 核对清单、配置、合同和文件身份。要验证历史数字，另用 `static-reproduce`。后者按冻结输入复算 V14、V16 基准和代表，逐日核对原曲线、批量和逐笔参考引擎，检查指标差异和失败项。分清参考引擎没有独立提供的指标。
- `static-continue` 只对已有权重做有限成本回放。默认[当前仓库合同](../../../../config/static-tiingo-cost-check.json)使用默认独立仓库当下通过校验的输入。要求沿用原 V16 行情时，显式指定[冻结成本合同](../../../../research/contracts/static-allocation-cost-check.json)。不能用它恢复全量搜索。

```sh
.venv/bin/python scripts/run_qqqm.py research --research-mode static-validate
.venv/bin/python scripts/run_qqqm.py research --research-mode static-reproduce
.venv/bin/python scripts/run_qqqm.py research --research-mode static-continue --experiment config/static-tiingo-cost-check.json
.venv/bin/python scripts/run_qqqm.py research --research-mode static-continue --experiment research/contracts/static-allocation-cost-check.json
```

两份成本合同都固定 V16 基准和全局均衡型。0 倍保留原费用，1 倍在原费用上每边加 5 个基点滑点，换汇加 10 个基点。比较同一输入下两档结果。跨快照时行情来源和样本首尾都可能改变，不能把两次回放的差额全归给成本。

只查结果时优先核对已有回执的 `preregistration`、合同、配置、输入和输出文件哈希，以及 `coverage` 和实际曲线首尾。匹配时可以直接引用并标明原实验。用户要求重新计算时仍执行新回放。

自定义 `--experiment` 时，每个风格须唯一命中原代表或基准，保持同一再平衡规则。限 1–8 组配置、1–3 个互异且在 0–2 之间的压力倍数，每个引擎预算为二者数量之积，`search`、`formal_promotion` 均为 false。未设置 `market_inputs=current_static_warehouse` 会使用冻结行情，不能靠实验名称判断来源。

## 独立数据与诊断

先看默认仓库 `data/local-artifacts/static-data`。若用户指定独立仓库，对以下数据命令一致传入 `--home`，限定在 `data/local-artifacts/` 下。成本实验的默认仓库不能靠此参数切换。

```sh
.venv/bin/python scripts/run_static_research.py status
.venv/bin/python scripts/run_static_research.py freeze
```

`status` 读取上次状态。对照用户截止日查 `as_of`、`market_cutoffs`、`run_id`、`revision`。只有 `freeze` 回读通过才采用返回的 `snapshot` 目录，它校验现行来源合同、原始响应、数据库和输入哈希，既不联网也不延长样本。用该目录的 `manifest.json` 核实各市场日期和版本。遇到仓库缺失、校验失败或日期不足，说明缺口。不能把旧的 accepted 记录当作最新数据。

用户要求更新或重算需要新行情时，按指定截止日设置 `AS_OF`（YYYY-MM-DD），核对供应商额度。以下命令会联网、双次采集并更新独立仓库状态，成功后自动冻结。不要仅为查看历史结果执行它。

```sh
.venv/bin/python scripts/run_static_research.py refresh --as-of "${AS_OF:?}"
```

当前美国行情来自 Tiingo，中国 ETF 行情和复权因子来自 Tushare。汇率 DEXCHUS、美元现金 SOFR 走 FRED，人民币现金用 Tushare Shibor 3M。确认实际来源、复权、代理切换、交易日覆盖、宏观可见时间及延续规则。冻结旧结果按其真实来源保留。采集失败按项目排查要求核实接口鉴权和脱敏响应，不改凭据、来源或日期绕过失败。主仓库拒绝倒退，指定历史截面优先找相应的留存快照。今天重新拉取的历史序列无法单独证明当时可得。

将 `SNAPSHOT` 设为已核验的快照目录。预检核对代码、合同、数据准备和 V15 缓存预演。小预算诊断仅在需要试跑时执行以下第二条命令，或用 `scripts/run_static_research.py diagnose` 绑定所选仓库的当前快照，两条诊断路径选一条即可。

```sh
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-preflight --static-snapshot "${SNAPSHOT:?}"
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-diagnose --static-snapshot "${SNAPSHOT:?}"
```

预演为 `diagnostic_only`。诊断最多筛选 24 套、完整复核 3 套（含人工变体），会生成带诊断标记的报告和图表。`not_certified_diagnostic` 不得改为正式认证。预检通过也不能证明搜索收敛。

## 全量研究

使用[项目入口](../../../../src/investment_assistant/static_workflow.py)及[V16 执行器](../../../../research/static-allocation-v16/run.py)。启动前核对研究问题、合同、快照、历史依赖、明确授权及计算和[空间预算](../../../../docs/artifact-storage.md)。当前 V16 方案最多回放 200 万个不同配置。全量授权覆盖同一范围内的续跑，不能从“看看上次结果”或“做个试跑”推定授权。

设置 `RUN_DIR` 为 `data/local-artifacts/static-allocation-full/` 下本轮独有的实验目录，末级目录名就是研究编号。先在单独目录对同一快照完成预检。新实验只运行下列启动命令一次。

```sh
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-run --research-directory "${RUN_DIR:?}" --static-snapshot "${SNAPSHOT:?}" --authorize-full-search
```

运行中先读实验内 `status.json`（阶段与进度）、目录旁的 `<实验名>-worker.log` 和进程状态。`v16-status` 只回读上一次 `workflow-status.json`，首次未落盘时可能不存在。不要把旧状态或恢复读取耗时当作新进度。默认单次进程预算 900 秒，留意 CLI 摘要中的 `budget_exhausted`。超时先确认原进程已退出、分片有效、尚有总预算和新增进度。重复卡在同一阶段时先诊断，避免无界重试。

```sh
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-status --research-directory "${RUN_DIR:?}"
```

仅中断后恢复原实验。核实 `execution-identity.json`、`spec.json`、`input-snapshot.json.gz`、运行合同及实现身份，不刷新、不换快照。指纹不一致时保留失败证据，另建实验。

```sh
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-resume --research-directory "${RUN_DIR:?}" --authorize-full-search
```

`calculated` 只表示计算完成。审计前核对 `result.json` 和独立比较快照 `COMPARISON` 的来源、覆盖及截止日。比较快照须能独立核对研究窗口，不能拿原输入的副本证明无修订，也不能把历史比较写成当前认证。

```sh
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-audit --research-directory "${RUN_DIR:?}" --static-snapshot "${COMPARISON:?}"
```

查 `certification.json` 的数据口径、计算一致性、收敛、稳健性、历史候选及发布物哈希。确认同一结果为 `certified` 且 `publication_status=passed` 后检查审计生成的报告。仅需重新渲染时才执行下列命令，随后重核文件哈希。

```sh
.venv/bin/python scripts/run_qqqm.py research --research-mode v16-render --research-directory "${RUN_DIR:?}"
```

各次研究命令的 `--out` 是摘要路径，省略时使用新时间戳目录。保存每步的退出状态、摘要和实验目录，避免复用同一文件覆盖证据。报告生成不包含对外发布。
