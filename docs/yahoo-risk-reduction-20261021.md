# Yahoo 行情风险优化与独立备用源进度

2026-10-21。本轮范围是 Yahoo 行情风险，不是 FRED 备用接口。已完成隔离修复、真实授权读取及正式启用。用户要求把此前说明的上线和只读核验一起完成后，于2026-10-21 14:32（北京时间）应用恢复保护、追加核验并重载worker/web。**候选历史行情没有切入正式数据。**

## 找到并修复的项目问题

旧共享冷却器把请求上下文正常退出当成“Yahoo恢复”。因此，元数据读取成功、读取后才发现身份不符、空行情/缺复权列/NaN/缺日期，都可能清掉刚结束的限流退避；另一标的或DXY的成功也不能证明QQQM历史行情恢复。这个问题会削弱原有15/30/60分钟的退避，增加过早重试风险，但它不是外部429的唯一成因。

`repro-metadata-success.json` 复现元数据读取将failures从1清为0；`red-tests.log` 的7个针对性用例在旧代码全部失败。隔离修复：

- 请求必须显式确认恢复；元数据或未经验证的成功不会自动清零。
- 新失败记录保存 `history:QQQM` / `history:QQQ` / `history:BRK-B` / `chart:DX-Y.NYB` 等操作身份。仍共享同一来源冷却和进程锁，不绕过IP限流；只有触发该失败的同一操作确认恢复才清零。旧状态没有操作身份时，首个经验证的完整历史成功可兼容清理；不伪造旧身份。
- 行情恢复判定核对请求对象/币种、完整的项目美股交易日、原价/复权价及有限有效数值。研究分段读取只有完整历史和身份均完成才确认。DXY按其独立图表身份、有效数值、严格递增日期及目标日确认自身恢复，不清QQQM历史限流。
- 保留原有原始数据留证：坏NaN仍交给原写入校验保存明确的坏值标记并拒绝发布，不为判断恢复而删行、补0或修改复权价。
- 不增加请求、自动批次、重试预算或永久调度，不改代理、凭据或环境。15/30/60分钟退避及手动/后台/跟踪/研究共享保护继续有效。

## 验证

证据目录：`data/local-artifacts/yahoo-risk-20261021/`。

- `regression.log`：最终 **229项通过**，含新增14项恢复保护回归。相关运行模块和测试Ruff通过。测试为隔离SQLite、固定时钟和合成Yahoo响应，没有真实请求Yahoo。
- `semantics-parity.json`：Yahoo价格行构造和history请求参数AST一致；CN行情分支AST一致；评分、账户及FRED代码逐文件一致；来源身份、语义、资格状态未改。
- `rehearsal-receipt.json`：正式三库只读备份到独立副本，追加绑定新来源合同和验证证据的兼容性记录后，红利低波/黄金正常通过日常入口，分数仍为2026-10-20的2.0680035360945954 / 2.5867831610650796，原始记录保持。未直接改旧指纹，未写正式库或发送通知。
- `initial-review/` 保留DXY自身恢复确认补强前的227项回归和演练，以当前冻结 `plan.json`、229项回归和最终演练为准。

这降低可复现的错误恢复判定风险，不等于Yahoo永不429或所有错误已有独立备用。

## 独立备用源的新线索与边界

旧项目的治理原则继续适用：同证券/股类、币种、交易日、常规交易时段、拆股/分红及复权基日、完整历史和下游决策都必须对应。指数不能替ETF，单日价接近也不能证明历史复权可替换。

本轮发现应修正之前评估范围：**富途当前WebAPI有HTTP历史K线和复权事件接口，不必仅依赖OpenD SDK。**之前本地客户端只开放快照/身份/估值，不应据此判断供应商不存在HTTP历史能力。

- [历史K线官方文档](https://open.futunn.com/api/quote/basic-data/history-kline)：支持日线、原价/前复权/后复权及分页，单页最大370条。本地已保存原始官方页面及哈希可复核文件；浏览检索读取部分页面超时，但现有urllib路径成功读取了官方正文。
- [复权因子官方文档](https://open.futunn.com/api/quote/basic-data/rehab)：提供分红/拆合股及调整因子，支持include_divi模式；同时明确ETF等品类通常返回空事件列表。QQQM如返回空，不能据此认定它没有分红，仍须取得完整事件证据。
- [平台限流说明](https://open.futunn.com/api/overview/rate-limit)：需控制调用频率。本次方案每秒至多一次，先最多6次行情样本查询，遇错误/未解释差异/事件缺失即停；通过后才继续全历史，累计最多80次行情查询。

`futu-probe-results.json` 保留未登录试读的HTTP401。用户随后授权沿用既有quote:read及正常续期，本轮授权读取HTTP200成功，不能再把“缺授权”当作富途当前阻塞。新结果见下方；未新建授权，未读取交易或账户。

准备好的样本脚本仅允许QQQM和BRK-B的日线/复权事件GET；不触及交易、账户、购买、生产写入或新授权：

```sh
PYTHONPATH=src .venv/bin/python data/local-artifacts/yahoo-risk-20261021/probe_futu_authorized.py --authorized
```

此命令**已获授权并执行**；不带授权标记的保护检查仍会直接退出，不读凭据、不请求网络。0.0001美元仅为事前声明的样本数值筛查精度，不是跨源方法等价或正式准入阈值。样本相同仍不等于全历史、复权方法、公司行动和消费者复算通过。

其他候选的现有缺口仍在：此前EODHD凭据401，本轮未重复调用；其[免费EOD窗口为一年](https://eodhd.com/financial-apis/api-for-historical-data-and-volumes)，不足完整原生历史。[Alpha Vantage日频复权接口](https://www.alphavantage.co/documentation/#dailyadj)标为Premium，本轮未购买；新增一次既有凭据读取已明确返回Premium要求，见下方。国内ETF前复权差异也没有借本次修复放行。

## 已执行的正式应用

经用户明确同意，在项目目录执行：

```sh
PYTHONPATH=src .venv/bin/python data/local-artifacts/yahoo-risk-20261021/rollout.py apply
```

脚本核对冻结文件和线上基线，确认模型写入空闲；先备份三库和受影响文件，再应用恢复保护及来源实现绑定，追加有证据的兼容性记录并验证旧评分/账户保留，最后执行：

```sh
launchctl kickstart -k gui/$(id -u)/com.$(id -un).alphanexus-next.worker
launchctl kickstart -k gui/$(id -u)/com.$(id -un).alphanexus-next.web
```

后台与页面短暂重载；不发送测试通知、不清空现有Yahoo冷却、不切换供应商或模型。失败按脚本备份恢复本次文件及此前有效核验，不用旧库快照覆盖正式数据；断电/强制终止仍需按回执检查，不宣称跨文件和数据库具有统一事务。

正式启用后的页面/API、三个模型、原记录及worker首轮运行已回读通过；详见下方。没有制造真实Yahoo限流，因此不把这轮正常运行冒充自然限流恢复验证。


## 本轮最终结果与剩余风险

### 项目恢复保护已正式生效

- `apply-receipt.json` 保存正式备份位置和两份追加核验；冻结包逐文件哈希与正式代码一致。
- `post-apply-readback.json`：健康接口、QQQM/红利低波/黄金页面和数据总览均HTTP200；六资产报价current，三个已有评分模型current，日期均2026-10-20；当前日常数据状态normal。
- `post-apply-integrity.json`：41个来源绑定与FRED九个接口资格有效；原始评分/账户逐行保护验证通过，worker/web均运行。
- `post-apply-readback.json`记录首轮14:32:29至14:32:53调度完成；`natural-worker-verification.json`进一步记录14:43:00至14:43:20自然调度完成，仪表盘complete，三个模型账户入口均already_recorded。没有伪造新成交或为演练主动发送通知。旧QQQ研究归档仍保留既有Yahoo限流状态；总体health的历史范围降级提示没有被消掉。

### 富途可读取，但候选尚未通过

`futu-authorized-samples/` 留存事前协议、真实原文、252日Yahoo只读基准及请求收据：

- 使用既有只读授权，US.QQQM 2020-10-13至2021-10-12原价样本HTTP200，252个交易日日期集合完全一致。
- 事前数值筛查精度为0.0001美元，4日超出，最大绝对差0.00040463867188123004美元。触发暂停条件后**没有继续请求**复权价、事件或BRK-B，也没有消耗剩余请求预算去绕过停止条件。
- `futu-precision-diagnosis.json` 进一步做零网络离线诊断：252日保留三位小数均相同；将富途价保留三位后转float32也逐项重建Yahoo样本。与表示精度差异相容，但仅凭这个拟合不能证明供应商的实际处理规则。已核对本地yfinance `rounding=False` 路径，没有本项目主动舍入至三位的代码。
- 小误差**不能据此认定为模型口径不同，也不能直接宣称绝对不可替换**；它仍是待独立解释的差异。没有后改阈值、舍入候选、调整比例或改模型来放行。
- 本轮未验证该候选的完整原生历史、前复权序列、分红拆股及下游影响；BRK-B历史候选也未因QQQM样本取得资格。

另一个必须保持的口径：[Yahoo官方历史页](https://finance.yahoo.com/quote/QQQM/history/)明确Close已经调整拆股，Adj Close再计入分红/资本利得分配；[Yahoo官方调整说明](https://in.help.yahoo.com/kb/adjusted-close-sln28256.html)给出相应乘数。代码里“raw Close”应理解为Yahoo返回的Close，不能泛化成完全不调整拆股的真实成交价。富途或其他来源的autype=0/完全未复权OHLC不能仅按字段同名直接映射，尤其BRK-B历史拆股必须另行核验。本轮没有因此重写原数据。

### 其他已配置候选也有实际限制

- `av-current-probe/result.json`：对QQQM日频复权完整历史仅请求一次，HTTP200但业务返回Premium要求，无行情；不重试、不购买。
- `fmp-current-probe/result.json`：按[当前官方股息调整历史接口](https://site.financialmodelingprep.com/developer/docs/stable/historical-price-eod-dividend-adjusted)，使用既有key仅请求一次，HTTP402，无行情；不重试、不购买。
- EODHD保留同日此前的401证据，没有在凭据/权限未变时重复请求。

`candidate-evidence-manifest.json`绑定本次候选证据原文与哈希。上述读取全部只写隔离候选目录，没有进入正式行情、评分或账户。

**当前最终边界：项目可复现的错误恢复判定已修复并上线；Yahoo长期不可用的单点风险仍存在，没有合格的独立备用行情。**现有采集失败时继续共享冷却、有界重试、保留原日期及原分数，并暂停依赖缺失输入的账户步骤。富途后续需要来源精度的独立解释及全历史/复权/事件核验；付费源需要实际权限。不存在只靠修改一个工程开关就能安全消除这些缺口的办法。
