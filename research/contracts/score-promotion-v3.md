# 量化评分研究与晋升规范

2026-12-06 生效，标识 `score-promotion-v3`。以下适用于一年期机会研究；报告须同时注明模型原本的用途。决定只有晋升或不晋升。研究符合条件后向用户交付同版晋升报告，用户明确批准该报告和版本后，方可执行正式上线及八项验收。

| 检查 | 数量与评价单位 | 达标条件 |
|---|---|---|
| ① 序准 | 自身逐日可成交买点，按得分排名分低、中、高三组，保留并列。每组至少 12 笔已持满一年的买点，分布在至少 6 个不同买入信号月 | 一年平均超现金收益低 < 中 < 高，高低相差至少 2 个百分点，高组跑赢现金和全体，三项风险均不高于全体。逐一删信号月，再删对高组优势或两个相邻收益差影响最大的约 5% 月份。保持原组，剩余各组至少 3 个月时，高组仍须跑赢现金、全体和低组。长行情段删除列为诊断。 |
| ② 值准 | 同一批成熟买点，按实际分数分为低于 4、4 至 6（含两端）、高于 6，每档至少 12 笔、6 个不同信号月 | 三档平均超现金收益严格递增，高低差至少 2 个百分点，中档与全部买点的平均超现金收益相差不超过 3 个百分点，高档三项风险均不高于全体。已够数的条件逐项判定，同时报告其他档的缺口。 |
| ③ 每日分布 | 自身同版每个交易日计一次，不等待一年。全历史每档至少 12 个有效日、覆盖 6 个不同月份。缺分日单列 | 核验日历、来源与计算。展示全历史、近 12 个月各档天数、占比和覆盖月数；近一年某端只出现于 0–1 个月，或任一窗口中超过 35% 的分数挤在宽 2 分的区间内，须以冻结输入及公式查清原因。异常、缺失和未决调查具名记录。10% 年度配额和月末分布不作评分门槛。 |
| ④ 调仓 | 以月末已知分数、约定的可成交时点及自身真实行情，计入同币种现金、交易费用，复算账户。研发回测与实际留存模拟账户分开 | 量化评分须能复算费后收益、最大回撤和与固定 75% 的对照。仅在同时启用仓位策略时要求一段事前隔离、未参与选版的连续至少 12 个完整月，费后累计收益高于固定 75%，最大回撤不更深。替换旧策略还须收益不低于、回撤不深于旧策略。事前留出的历史或定稿后的实际记录均可。 |
| ⑤ 替换旧版 | 首版和在用版日常体检免比；追溯既有换版须注明比的是哪次替换。两版只比共同日期、同一标的及同一收益。涉及的排名组或中档各需 12 笔、6 个月 | 改排序，事先选定高组相对整体或高组相对低组的优势，至少一项按预登记改进**超过** 0.50 个百分点，另一项不退步，高组风险不增，按①删月后改善仍为正。只改刻度，逐日保持排序、并列和组优势，修好事前登记的刻度缺陷；以中档误差为目标时绝对偏差须缩小超过 0.50 个百分点。旧版整档缺失可直接作为已登记缺陷。 |

三项风险是亏本金比例、逐笔本金损失（盈利记零）的平均值、逐笔持有期间最大跌幅的平均值。默认信号后下一自身交易日以复权开盘买入，买入周年日或随后首个交易日收盘退出。同期现金利率、计息方式、交易日历和可用时间随冻结输入留存。相邻买点的持有期可以重叠。不同信号月允许同月覆盖不同档，无跨三个买入年或单段离档要求。

## 数据和研究阶段

1. 在算法研究前登记用途、候选预算、停止条件、改进目标、原版身份和可用信息。指数型 ETF 优先用跟踪指数长历史选算法，区别价格／全收益、正式发布前的回溯和发布后的历史。正式研究结论用 ETF 自身复权行情和自身评分；个股用自身历史。
2. 因子库 L1 支持探索。拟正式晋升时在预登记冻结 [L2 量化评分用途资格](../../docs/factor-library.md)的字段、角色、来源和版本。预登记时间与历史信号可见时间分别记录；目录生效前的研究不能追认当日已有 L2。定稿及发布用隔离原分核对 L3 实取字段。AI评分沿用其独立用途合同。
3. 算法阶段先验①及必要的算法换版比较，再交给评分映射。映射阶段核对所有共同日保序和并列，完成②③、必要的映射换版比较和④。改变排序要返回算法阶段。当期数据质量、研究证据和用户授权分别留存。
4. 按本规范生成一行五项的晋升报告，每格先写通过、未通过或不适用。未通过指出是实测失败、数量不足或尚未查清，列实际值、门槛和缺额；适用条件都通过才可提出晋升。指数回测、ETF 自身回测和实际留存模拟账户各列来源、截止日期和证据身份。初次回测通过与调仓独立验证分列。
5. 报告和引用按指纹归档；批准须来自用户，绑定报告指纹、标的、量化评分版本和定义。确认研究规范、研究复核达标、已有上线记录都不能代替批准。新报告或发生实质变更的候选重新出报、重新批准。历史研究与原上线验收保留原结论。正式发布走 [八项验收](../../docs/score-observation-release.md)。

## 程序入口

在项目根目录运行，下列命令创建研究材料和单独的晋升台账。主业务数据库用于定位同目录的 `score-promotions.sqlite` 报告台账。可用 `--source-db` 指定隔离环境对应的主库路径。

```sh
.venv/bin/python scripts/run_score_research.py freeze-promotion-study --plan study.json --directory run/registration
.venv/bin/python scripts/run_score_research.py promotion-algorithm-review --plan algorithm.json --directory run/algorithm
.venv/bin/python scripts/run_score_research.py promotion-report --plan evaluation.json --directory run/report
```

- `study.json` 固定 `standard_id`、`asset`、`asset_type`（etf/equity）、`market`（CN/US）、`model_version`、`model_definition_id`、`algorithm_definition_id`、`purpose`、`selection_rule`、`stop_rule`、`candidate_budget`、模型定义 JSON 文件引用 `model_definition` 和因子库 `factor_inputs`。每个文件引用都含 `path` 与 `sha256`；模型身份使用项目对定义 JSON 的规范化指纹，文件字节另行校验。
- `upgrade_mode` 为 initial、algorithm 或 mapping。换版同时登记 `prior_version`、`prior_definition_id` 及 `target`。改排序用 advantage 或 spread，改映射用 middle_error 或 repair，后者还登记可计算的 `repair` 目标。`strategy_scope` 默认 score_only；activate_strategy 另登记 `holdout.start/end` 和历史留出文件 `sealed_evidence`、隔离方法 `independence_basis`。历史验证窗口须真实未参与选择，评审人须审阅该证据。
- `algorithm.json` 和 `evaluation.json` 都引用 `registration.json`、明确 `as_of`、按 `native` 指定自身冻结 CSV。CSV 列为 date、score、open、close、cash_factor；使用同一时区的交易日期、复权开收价和逐日现金因子。`native` 引用还带 `kind=native`、`subject`、`model_definition_id` 和来源清单引用 `provenance`。清单以相同的 subject、model_definition_id 和 daily_sha256 绑定数据，point_in_time、adjusted_prices、cash 分别引用信号当日可见数据、复权行情、同期现金的冻结证据。换版的 `prior_scores` 引用同一标的旧定义的 date/score CSV。
- `evaluation.json` 另引用算法阶段的 `algorithm_review`。触发调查时用 `investigation` 引用 JSON，内含同版分布指纹 evidence_id、已解释的触发项 resolved_triggers、证据说明 evidence、调查结论 conclusion，以及冻结原件引用 source。未核实的触发项如实记在报告。`sources.index_backtest`、`sources.live_observation` 各给原件引用或明确无资料的说明。报告与引用任一实质变化，都须生成新版本并重新提交。
- 脚本输出 `REPORT.md`、机器可读的 `report.json` 和独立台账内的报告指纹。先交付人可读报告，由用户决定是否批准。正式工作单绑定同版报告指纹；发布时重新核验报告、因子资格和隔离原分。归档、批准和执行分别留痕。
