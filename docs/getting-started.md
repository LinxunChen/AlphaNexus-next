# 第一次在本机运行 AlphaNexus

[回到首页](../README.md) · [读懂页面](reading-the-dashboard.md) · [日常使用与排障](operations.md)

先完成[首页的安装步骤](../README.md#从自己的第一天开始)。新安装和已有服务用同一份源码。只有第一次安装才运行 `init --accept-methods`。它会按清单核验初始文件，遇到同名但内容不同的记录会停下。已有数据库、设置或本机安装目录时会拒绝覆盖。换机器或换目录前先备份，数据库中有指向本机文件的绝对路径。

## 已有记录时怎么更新

先备份数据库、个人配置、原始收件和研究目录，再更新源码。运行 `.venv/bin/python scripts/setup_local.py check` 核对六个模型和记录数。确认一致后运行 `.venv/bin/python scripts/setup_local.py upgrade`。它会核验当前安装并保存升级回执。旧的个人安装还会补齐辅助指数的空白研究档案，保留已有记录。个人安装更新后重启网页与后台。已启用自动研究的，按[启用步骤](autonomous-research.md#个人安装如何启用)重新核对版本。若提示版本、来源或实现不一致，请保留当前服务，按[维护手册](runtime-operations.md)验证兼容性再切换。已有服务的发布目录不会随代码更新自行切换。

`data/`、个人配置、已有研究及本机生成的核验文件不随 Git 同步。请单独备份，避免在工作目录执行会删除忽略文件的清理命令。提交前可以用 `.venv/bin/python scripts/check_share.py` 检查 Git 暂存区中的整棵源码树。规则只检查当前内容，不能清理旧提交。

## 先确认安装结果

`init --accept-methods` 表示你选择使用仓库里的六个方法版本。安装会核对代码、模型定义、因子目录和研究观察资格，建立空库。使用别人的研究方法不会让你继承他的审批或历史业绩。初始化不会启动后台或通知。随附日历足够确定首个收件日时可离线完成。若日历已到期，程序会先联网核验公开公告，仍无法确定日期就会停止。

用 `.venv/bin/python scripts/setup_local.py doctor` 看中文检查清单。需要核对详细字段时，执行 `.venv/bin/python scripts/setup_local.py check`。核对六个模型名和记录条数。初始的 `missing_keys`、`rates: false`、`index: false`、`pb: false` 提醒你还缺哪些输入。离线检查只能核对文件和标识，无法验证远端权限。

打开[因子库](http://127.0.0.1:8877/factor-library)选一个指标。先看它来自哪里、能用在哪个标的，再看最近交易日有没有真的使用它。研究目录保留字段说明和方法，未附带的原始研究文件无法在本机复核。过往收盘价、AI评分和交易记录不会自动出现在新账户。

## 接入自己的数据

先向你的行情服务商确认它支持的 Tushare Pro HTTPS 根地址。**这台服务器会收到你的令牌。** 以下使用保留示例域名，运行前务必替换。若不使用该来源，跳过这一步并留空令牌，相关输入会缺失。

```sh
.venv/bin/python scripts/setup_local.py gateway --endpoint https://gateway.example.org/
```

网关地址只写入 `data/private/tushare.json`。只接受 HTTPS 域名，不能包含用户名、端口、路径、令牌或查询参数。请在网页和后台停止时设置。重复指定同一地址没有副作用。已有地址不能用命令覆盖，以免混用不同来源的证据。新安装没有预选网关。原托管服务保持原有数据来源。

在本机编辑 `data/private/secrets.json`。程序已创建空模板，不要把真实值写到示例配置、命令行或聊天里。

| 用途 | 如何配置 |
| --- | --- |
| A 股行情、估值和宏观指标 | 把自己的令牌分别填入 `api_keys.lixinger_api_token`、`api_keys.tushare_api_token`。确认拥有估值、指数、基金行情和复权等所需接口的权限 |
| 美股日线及部分汇率 | 运行 `.venv/bin/python scripts/setup_local.py tiingo`，在隐藏提示输入 Tiingo 令牌。该操作只创建 macOS 钥匙串条目，不替换已有授权 |
| 美国利率 | FRED 的备用 API 使用 `api_keys.fred_api_key`。也要能访问 FRED、美国财政部等公共接口 |
| 伯克希尔估值及美股行情 | 按[富途接入说明](futu-brk-source.md)配置本机 OpenD 及数据权限。需要 OAuth 的接口可运行 `.venv/bin/python scripts/run_qqqm.py futu-authorize`，由本人确认 |
| AI评分与诊断 | 需要可执行且已登录的 Codex CLI。后台可能把评分所需的市场输入提交给模型服务并消耗额度。请先核对数据授权及自己的服务设置 |
| 消息推送 | 如需通知，在 JSON 顶层添加自己的 `pushplus_token`。持续后台会按日程向该渠道发送。启用前确认接收端，留空不提供推送授权 |

允许程序联网取数后再执行下面的命令。`fetch` 会先检查公开日历，再按需取得黄金训练历史、FRED 利率、中证指数和理杏仁数据。单项失败可以用 `fetch --source gold`、`fetch --source rates`、`fetch --source index` 或 `fetch --source pb` 重试。

```sh
.venv/bin/python scripts/setup_local.py fetch
.venv/bin/python scripts/setup_local.py check
.venv/bin/python scripts/check_runtime_bindings.py --db data/runtime.sqlite --all-source-methods
```

四个境内标的共用上面的个人配置。若另有 `data/private/static-research.json`，请检查其中是否设置了独立的取数凭据。首次拉取较长历史时，程序会分段请求 Shibor，并在需要时读取 SEC 的历史申报页。红利质量会按本机实际收件日记录新收到的 PPI，同一天收到多期时采用最新一期，原件仍保留。

`rates` 是 QQQM 的 DGS2 利率前缀。红利质量的全收益指数和 A500 的中证 800 市净率须与模型冻结版本一致。若供应商修订或缺少历史行，受影响的输入会被拒绝。请保留错误信息，确认接口权限与同版本数据，不能改哈希放行。

## 黄金从哪个月开始记录

可以在年中加入，无需别人的月末评分。例如在 2027 年 4 月 11 日安装，`check` 会显示 `gold.first_session` 为 4 月 12 日，`months` 为 4。随附模型已有截至 2026 年 11 月的月末训练特征，首次 `fetch` 只需补齐 12 月到次年 3 月这四个月末的宏观输入。实际计算时再结合你有权取得的黄金 ETF 历史行情与现金利率。

`init` 执行时就确定首个收件日。北京时间交易日 15 点前安装，从当天算起。15 点及以后或休市时安装，从下个境内交易日算起。如果当天是月末且已经收盘，该月末归入训练历史。请在首个收件日 15 点前留足时间配置和启动后台，最好在早上开市前就准备好。

| `check` 中的 `gold.status` | 接下来怎么做 |
| --- | --- |
| `not_required` | 无需补历史，仍要启动后台接收当日数据 |
| `fetch_required` | 运行 `.venv/bin/python scripts/setup_local.py fetch --source gold` |
| `ready` | 初始原件已封存，可核对 `edition` 和 `frozen_at`。重试不会更新这份历史 |

历史训练只使用首次取得并核验通过的美国财政部实际利率年表和欧洲央行六币种汇率历史。原件和收件凭证留在本机 `data/personal/518850.sqlite`。训练使用取得时的历史版本，无法证明每个月末当时看到的数值。来源修订可能使不同安装的分数有差异。程序不会生成过去的原始评分、交易或账户收益。

进入日常运行后，黄金量化评分仍需当日有效的财政部原件、北京时间 15 点前收到的欧洲央行汇率及其核对材料、ETF 行情和现金利率。月末也要保留同版本原分及绑定快照。漏掉当日窗口时，历史取数不能补成原分。若缺月末原分，下一月会暂停量化评分，需先核查当日原件与备份。请连同 `data/local-artifacts/factor-library/` 备份本机数据库。

## 跨年和日历更新

运行日常后台后，程序每 24 小时检查一次公开公告。有来源请求失败时，6 小时后再试。也可以随时手动检查，第一条命令可在初始化前执行。

```sh
.venv/bin/python scripts/setup_local.py calendar
.venv/bin/python scripts/setup_local.py check
```

第一条命令联网核验并显示结果。第二条只读本地文件，查看输出里的 `calendars`。

| 字段 | 怎么看 |
| --- | --- |
| `through` | `CN` 为沪深交易日，`US` 为纽约证券交易所，`bonds` 为美国债市，`options` 为美国期权常规交易时段，`ppi` 为国内 PPI 发布计划。年份表示已覆盖的末年。美股初始值 0 表示尚未核对官网，交易时段由本地交易所日历计算 |
| `cn_2027_provisional` | 为真时，2027 年仍使用随附的国务院放假安排和交易所周末休市规则，等待沪深年度公告共同确认 |
| `review` | 这些日历还没有覆盖下一年。发布机构可能尚未公布，先看本期是否仍在覆盖内 |
| `errors`、`retry_at` | 最近一次更新失败的来源和下次检查时间。若公告冲突，请保留现场并[按维护说明核对](runtime-operations.md#境内交易日历) |

新年度公告核验通过后，运行中的后台会自动采用。某一来源暂时不可用时，其他日历仍可更新。缺少接续年度时，程序不会凭工作日猜测开盘时间，也不会把缺失行情当作节假日。换机时请一并备份 `data/local-artifacts/market-calendars/`，其中保留公告原文、接收时间和版本摘要。

## 开始每日记录

先确认允许取数、AI 调用和已配置的消息发送，再在独立终端运行后台。另一个终端保留首页的网页服务。

```sh
.venv/bin/python scripts/run_qqqm.py worker
```

程序会按市场日历和评分截止时间工作。按 `Ctrl+C` 可停止。用 `.venv/bin/python scripts/run_qqqm.py read` 查看当前记录。在数据总览查看哪一项来源还未就绪。网页只负责查看，后台需要持续运行。不要在另一份安装上重复启动同一组服务。

- 首次有合格原始量化评分且取得对应收盘价后，以 100 为起始净值建立三种策略、三档费率的九个模拟账户。模型和固定仓位以 75% 为起点，持续持有以 100% 为起点。起点只记估值，不记历史成交。159209 的评分使用全收益指数，账户另等 ETF 收盘价。
- 复算分不能替代原分开户。账户从自己的第一条记录开始积累。缺少真实月末冻结输入、时点证据或完整样本时，相关模型和研究会等待或阻断。黄金的首次训练历史和安装后收到的原件分别保存。
- 研究观察资格与是否出分分开看。单标的研究从 `.venv/bin/python scripts/run_score_research.py shared status` 开始。个人研究以本机获准的日评分和模拟行情建立样本，样本未成熟前不会生成评价。自动研究、每周审阅和发布另有[运行条件](autonomous-research.md)，克隆代码不会创建定时任务。

## 核对自己的目标配置

在项目根目录运行下面的命令，生成 `data/private/allocation.json`。初始值取自[教学示例](../research/static-allocation-quarterly/settings.example.json)中的 `adopted`。示例仅用于验证安装，开始研究前请改成自己的目标。只需初始化一次，重复执行不会覆盖已有文件。请先完成安装，无需启动网页。

```sh
.venv/bin/python scripts/run_static_research.py quarterly allocation --init
```

用文本编辑器打开生成的 JSON 文件，只改数字。每组都按百分数填写，例如 65 表示 65%，可以填小数。每组单独加到 100。只填目标比例，文件中不需要账号、资产金额或密钥。

| 分组 | 这组的 100% 代表什么 | 填写项 |
| --- | --- | --- |
| `core` | 整个核心仓 | 股票 `stock`、短债现金 `cash`、黄金 `gold` |
| `stock` | 全部股票 | 美股 `US`、A 股 `CN` |
| `cash` | 全部短债现金 | 人民币 `CNY`、美元 `USD` |
| `US` | 全部美股 | `VOO`、`QQQ`、`BRK-B` |
| `CN` | 全部 A 股 | 红利低波 `563020`、红利质量 `159209`、中证 A500 `159361` |

保存后运行以下命令。不加 `--init` 时只读取配置，不会建账、联网或运行回测。

```sh
.venv/bin/python scripts/run_static_research.py quarterly allocation
```

- `source` 为 `local` 时使用本机文件。还没有文件时，显示 `default` 并用默认值演示。文件格式有错时会报错，请按提示修改。
- `target_percent` 是你填写的分组比例。`core_percent` 把它们换算到同一个分母。例如股票占核心仓 45%，美股占股票 60%，QQQ 占美股 50%，那么 QQQ 占核心仓 **13.5%**。静态配置使用 QQQ 和 518880，日常仪表盘跟踪的是 QQQM 和 518850。
- `ledger` 只和本机封存的**初始季度账本**比对。新用户通常看到 `missing`，不影响核算。`matched` 表示各组比例相同，`different` 表示有差异。

在新的独立安装中，季度研究会采用这份本机配置。修改已封存的目标需要登记切换日期，不能靠改文件覆盖旧账。已有历史工作区的个人比例检查仍与旧季度流程分开。

## 从第一个季度开始

组合研究使用独立资产池与数据快照。可先检查配置和最近已结束的季度，两个命令都不联网。

```sh
.venv/bin/python scripts/run_static_research.py quarterly status
.venv/bin/python scripts/run_static_research.py quarterly preflight
```

预检应显示本次的目标比例、季度、两地收盘日和上一季记录。首次 `previous` 为空。季度研究沿用原方法的整数百分比、风险约束及固定资产池，能算出目标比例不代表已经满足搜索约束。

如需单独准备静态数据，运行 `.venv/bin/python scripts/run_static_research.py refresh`。它会发起数据请求。默认读取个人凭据，另有 `data/private/static-research.json` 时优先使用其中的独立设置。

**以下命令会联网并执行耗时的全量搜索。** 仅在你决定开始本季度研究后运行。默认从最近结束的季度开始，之后按连续季度接续。中断后将 `run` 改为 `resume`。

```sh
.venv/bin/python scripts/run_static_research.py quarterly run --authorize-full-search
.venv/bin/python scripts/run_static_research.py quarterly report
```

每次分别取两份数据，核对完整性和截止日。首季建立自己的 base、opt 和候选 exp，尚无前瞻记录。后续季度保留上季仓位，检查已冻结候选的表现。报告与附录保存在 `data/local-artifacts/static-allocation-quarterly/`。报告不会自动发送或写入笔记。

## 保存和分享

`data/` 下的凭据、账本、回执和报告都属于本机。按[备份清单](operations.md#维护与备份)保留本机材料。单独保管授权，避免将数据库加入 Git。安装后运行 `git status --short` 应看不到这些材料。不要用 `git add -f` 绕过忽略规则。

测试可运行 `.venv/bin/python -m pytest -q`。测试覆盖离线流程。远端权限、供应商修订、自然交易日的真实评分、AI 和消息送达需要在本人环境中独立核对。
