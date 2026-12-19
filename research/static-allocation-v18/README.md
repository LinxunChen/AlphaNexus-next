# 核心仓配置研究 · 从头搜索与统一检验

从行情和冻结规则开始，只建立一个主候选集合。沿用经过校验的交易引擎、正式基准、宏观数据可用日和滚动窗口实现。无需导入历史研究的净值、候选文件、名次或最终名单。若只想让原来的配置名单按新口径重新排名，使用[原名单复核](../static-allocation-v17/README.md)。

## 开始前

1. 在项目根目录使用现有 .venv。按照[独立仓库说明](../../.agents/skills/static-allocation-research/references/contract-and-commands.md)核实两次独立采集的市场截止日、快照、宏观预热和 H.10 发布日历。覆盖不完整时先处理数据问题。
2. 核实最近明确采纳的比例、资产池、正式基准、核心仓占比和再平衡规则。个人安装使用[本机目标配置](../../docs/getting-started.md#核对自己的目标配置)，输入前先确认比例。已有季度账本继承本机冻结的历史设置。研究计划以 design.py 的 SPEC 为准。嵌套的 protocol 保存历史引擎参数，其中的旧预算不用于新搜索。
3. 这套设计的配对项、滚动验证切点、指定比例和事件诊断分别在 design.py、contrasts.py、holdout.py、sensitivity.py 和命令行中定义。改变问题或样本区间时先核实相应设置，按新设计另存。完整搜索须在用户授权内执行，取未占用的 core- 开头目录。

## 执行顺序

以下是复算 2026-12-11 截止样本的命令模板。两份仓库的当前指针须与研究计划匹配。若已移动，先核实对应归档和输入身份。不要为复算回退生产数据或覆盖既有研究。

```sh
set -e
study=research/static-allocation-v18
name=core-20261213-replica
comparison=data/local-artifacts/static-allocation-full/review-20261213/comparison-r2
.venv/bin/python "$study/search.py" "$name" --authorize-full-search --workers 6
.venv/bin/python "$study/select_portfolio.py" "$name"
.venv/bin/python "$study/holdout.py" "$name"
.venv/bin/python "$study/contrasts.py" "$name"
.venv/bin/python "$study/paths.py" "$name"
.venv/bin/python "$study/timing.py" "$name" 2026-06-30
.venv/bin/python "$study/audit.py" "$name" --comparison "$comparison"
.venv/bin/python "$study/sensitivity.py" "$name"
.venv/bin/python "$study/check_controls.py" "$name"
.venv/bin/python "$study/tables.py" "$name"
```

- search.py 默认使用 data/local-artifacts/static-data，可传入 --home。仅在相同计划的分片搜索中断时给原命令附加 --resume。每步校验输入，完成后的同名结果受保护。有异常时先检查本步证据。
- 预抽样、粗网格、分层抽样、三项配对和两轮细查共用一份去重记录。只给全部通过均衡门槛的配置建立六项最佳值。其余偏好用于解释取舍。触及预算无法证明已经搜索了所有配置。
- holdout 仅在预抽样集合中按历史切点重选。contrasts 进行单项配对，paths 从真实 ETF 共同期重新建仓。timing 只用于诊断某次检查的影响。sensitivity 和 check_controls 在排名冻结后检验指定比例、近邻和宽基比例，复核是否会改变结论。禁止将局部对照当成第二个主选结果。
- audit 比对另一份独立快照和本次回放，不读取其他研究的表现。tables 生成中文明细、SVG 和 ECharts。按[报告要求](../../.agents/skills/static-allocation-research/references/static-allocation-report-schema.md)结合当轮证据另写决策结论，说明未通过项与不确定性。研究校验不等同于产品发布认证、真实样本外验证或调仓指令。
- 产物在 data/local-artifacts/static-allocation-full 下。项目内测试使用 `.venv/bin/python -m pytest -q tests/test_static_allocation_v18.py tests/test_static_allocation_v17.py`。
