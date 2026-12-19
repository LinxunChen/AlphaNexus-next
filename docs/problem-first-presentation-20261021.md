# 方案A实现与正式启用记录

2026-10-21用户选择“按具体数据问题分组”，随后明确回复“启用 确认”。方案A已于北京时间20:01:17正式应用，既有Web/worker重载及正式回读完成。下文保留隔离阶段与应用前命令，最终状态以末尾启用结果为准。

每个问题以人话标题及来源开头，固定标的、影响、原因、处理四项。标的中文名（代码），评分受阻优先，准确列出依赖维度与特征；原因注明确认程度，处理基于实际请求、绑定LLM和修复记录，不把预算、冷却到期或HTTP成功视为执行/恢复成功。Web将日期、阈值、完整诊断及时间线放入一个折叠区，Push复用核心说明。旧格式长错误从Push核心区移到Web明细，原始记录不删除。

分组不再仅按来源及种类：同一数据源下不同失败原因独立，已确认的共同限流可以合并多个标的，未知原因不强并；标的范围按实际字段对应关系收窄。只有历史质量已通过、版本匹配且仅缺当期覆盖，并有上游行情准入阻断证据时，评分质量后果才并回该行情故障；真实质量失败仍独立。正常来源发布等待沿既有判定过滤，不修改时效规则、模型公式、来源合同、通知窗口或预算。

正式08:00证据回放呈现3组：纳指行情被限流、理杏仁估值未更新、伯克希尔行情仍是旧日期。后两项根因未确认，没有借用纳指的429。双标的同时429的构造场景则按一组展示。预览不代表当前仍有故障，也不构成自然修复验证。

验证：160项相关回归、最后44项针对性回归、ruff、3模块mypy通过；Web四字段一致、默认明细折叠及390px手机无横向溢出。6个正式文件基线哈希未变，没有测试Push，也未修改通知记录或服务配置。

冻结包：`data/local-artifacts/issue-presentation-implementation-20261021/package.json`。正式启用将先校验文件未漂移、来源及原始记录保护，再做一致性备份、原子替换6个文件并重载既有Web/worker；失败只恢复本包文件，不倒灌数据库。先确认无在途业务、诊断或发送，不重发历史通知。

只读检查完整命令：

```sh
./.venv/bin/python ./data/local-artifacts/issue-presentation-implementation-20261021/apply.py --check
```

仅在用户另行确认正式启用后执行：

```sh
./.venv/bin/python ./data/local-artifacts/issue-presentation-implementation-20261021/apply.py --apply
```

其中服务重载为既有标签的`launchctl kill SIGTERM gui/$(id -u)/com.$(id -un).alphanexus-next.web`及`launchctl kill SIGTERM gui/$(id -u)/com.$(id -un).alphanexus-next.worker`，不改LaunchAgent配置，不产生测试Push。

## 正式启用结果

2026-10-21 20:01:17（北京时间）应用冻结的6文件包并重载Web/worker。应用前已完成业务、诊断及发送在途检查，并保存5份SQLite一致性备份及本包原文件。来源合同和原始记录保护通过，应用后6文件哈希与冻结包一致。

正式目录再跑44项针对性回归通过。20:02只读核验`/api/health`、`/api/data?view=summary`、`/api/notifications`全部HTTP200，通知心跳20:02且error=null。日常检查normal，目标A股10月21日、美股10月20日；正式Web显示当前没有需要关注的数据问题，3项已恢复记录默认折叠。

备份与当前通知库的21条通知身份、状态、尝试次数及回执逐项一致；发送设置和来源重试预算一致，没有测试Push或历史重发。下一新批次采用新版；本轮未制造自然异常或验证新样式真实送达。

证据位于`data/local-artifacts/issue-presentation-implementation-20261021/`：`apply-receipt.json`、`formal-readback.json`、`formal-targeted.log`、`previews/formal-enabled.jpg`。备份目录为`before-apply-20261021T120111Z`。`package.json`保存的是启用前冻结状态；最终状态读取应用回执。应用前`--check`会因正式文件已切换而拒绝重复应用，不用于启用后的状态检查。
