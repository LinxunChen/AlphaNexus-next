# 正式晋升研究的逐日输入

正式报告使用标的自身的完整交易日历。每个交易日需要复权开盘价、复权收盘价和同币种现金增长倍数；有量化评分的日期还要能找回当天实际用到的因子，以及当时已经可以取得该值的依据。

| 材料 | 内容 | 程序核对什么 |
|---|---|---|
| 候选日线 CSV | `date,score,open,close,cash_factor` | 日期与登记窗口逐日一致。缺分日保留该行，`score` 留空。 |
| `point_in_time` | 同版逐日阶段评分、实取因子编号、冻结观察文件 | 算法阶段用 `algorithm_score`，映射阶段用 `mapped_score`。每个实取值的字段、来源、版本均已登记，必需项齐全，观察日和实际可用时间均未越过信号时点。 |
| `adjusted_prices` | 该标的自身复权开收价的来源说明与冻结数据 | 逐日比对 CSV 中的 `open`、`close`，核对币种、主体和分红拆并股复权口径。 |
| `cash` | 该研究用同币种现金的来源说明与冻结数据 | 逐日比对 `cash_factor`。例如 1.0001 表示该日资金增长万分之一。 |

## 文件引用

每个文件引用均含 `path` 和文件字节的 `sha256`。相对路径从引用所在清单解析。登记文件 `study.json` 的 `native_sources` 固定上述三项来源；算法和映射各自的 `native.provenance` 同时绑定这三项引用、自身标的 `subject`、`model_definition_id`、`algorithm_definition_id` 和候选日线文件指纹 `daily_sha256`。

## 一个信号日的材料

以下为格式示例。示例中的版本、分数、观察值和指纹均须换成研究原件。

**1. 冻结观察文件。** 每条记录保存收到的具体值、观察日和该版本已可取得的时间。时间含时区。因子编号在文件内唯一，同一观察的多个历史版本分别编号。

```json
{
  "schema_version": "score-factor-observations-v1",
  "subject": "QQQM",
  "observations": [{
    "id": "rate-2026-12-02-v1",
    "field": "DGS2", "source": "fred", "source_version": "investment-assistant-fred-capture-v1",
    "observation_date": "2026-12-02", "source_available_at": "2026-12-03T16:00:00-05:00",
    "value": 3.5
  }]
}
```

**2. 逐日因子证据。** `inputs` 引用当天实际采用的观察。需要回看多个日期的字段可以列多条；同一字段、同一观察日仅保留当时选取的版本。选配缺项可省略。整日缺分可省略该日证据，候选日线仍保留该交易日。

```json
{
  "schema_version": "score-daily-factor-evidence-v1",
  "subject": "QQQM", "market": "US", "model_version": "<版本>",
  "model_definition_id": "<模型定义指纹>", "algorithm_definition_id": "<算法定义指纹>",
  "observations": {"path": "observations.json", "sha256": "<文件指纹>"},
  "days": [{
    "date": "2026-12-04", "algorithm_score": 5.8, "mapped_score": 6.1,
    "inputs": ["rate-2026-12-02-v1"]
  }]
}
```

时点在 `study.json` 中固定。`signal_clock` 默认为 `session_close`，采用该市场当天实际收盘时间，含提前收盘。研究按既有简报时点出分时登记 `session_brief`。来源的观察日期和当时可得该版本的时间分别检查。今天下载历史修订值时，须提供对应历史版本的发布时间或当时收件证据。

**3. 复权行情及现金证据。** 两份清单均含 `schema_version=score-native-market-evidence-v1`、`kind`、`subject`、`market`、`currency`、`source`、`source_version` 及原件引用 `data`。

| kind | 额外字段 | data 支持的原生数据 |
|---|---|---|
| `adjusted_prices` | `price_basis=split_dividend_adjusted` | CSV 的 `date,open,close`；或 ResearchInputs NPZ 的 `dates,opens,closes`。 |
| `cash` | 无 | CSV 的 `date,cash_factor`；或 ResearchInputs NPZ 的 `dates,cash_daily_factor`。 |

行情和现金可引用同一份冻结 NPZ。评价窗从该标的自身交易历史开始后取数，每个交易日须有唯一、有限、正数的原值，与候选日线逐日一致。候选 CSV 自身不能充作原件。

## 已结束的研究与前瞻留出

全历史研究在登记时冻结三份实际来源。窗口尾日在登记之后时，预先固定来源定义，并在 `forward_extension` 中登记 `through`、两阶段日线 `algorithm`、`mapped` 和已有逐日因子材料 `point_in_time`。`through` 取登记时最近一个已收盘的自身交易日。

实际来源清单须绑定相应的 `source_definition_sha256`，并与登记的主体和市场相符。行情及现金另逐项核对 `kind`、币种、来源和来源版本，行情还核对复权口径。截止后复核原有各日评分、行情、现金、实取因子值及可用时间，再评价新增日期。

### 换版对照与独立策略证据

换版时在 `study.prior_scores` 登记旧版完整自身路径（含缺分日）、起止交易日、旧模型定义与指纹。其 `provenance` 中的 `score_source` 固定主体及模型、供应来源和版本，`observations` 引用原始 date/score 文件。各组、各档在真实共同日期上比较。

历史留出要有选版前形成的封存证据。把区间、模型定义和执行合同指纹保存在 `holdout.sealed_evidence`。其中 `seal_record` 指向 `event=holdout_sealed` 的原始记录，`selection_record` 指向 `event=selection_started` 的选版记录；后者注明排除的封存件指纹。两个原件都要有记录时间和模型身份。未来留出则从预登记的有效交易日之后继续累计，真正走满登记区间才验收。

## 这些检查能证明什么

因子库在研究登记时核实该标的的**量化评分用途资格**。上面的逐日证据核实历史时点、来源身份、实际选值和阶段评分记录的一致性。发布另查候选在目标日的隔离原分及实际字段，既有生产使用记录不授予新资格。

阶段日分与冻结记录相符，只能说明所评估的是这条已存评分路径。任意新模型的公式数值重演、输入窗口计算及供应商原件真实性，仍须结合该模型的冻结实现、原始供应商记录和研究复算证据检查；目录条目或单独写下一个可用时间不足以证明历史原件真实。

研究入口及五项判断见[正式晋升规范](../research/contracts/score-promotion-v4.md)。因子用途和资格范围见[因子库说明](factor-library.md)。

## 实际冻结时点

新增 `signal_clock=first_ready` 时，每个有分的交易日在原有 `days` 记录登记带时区的 `decision_at`。该时点必须在真实收盘与市场允许截止之间。观察版本的 `source_available_at` 不得晚于当次实际冻结。原有收盘和简报时钟仍可读。日常研究用 `mode=latest_revised`，推定时间记录 `availability_basis=inferred`。这些研究材料不具备正式时点证明力。正式晋升仍需核对原始观察、算法版本、真实日历、资格使用范围和原有金融质量要求。
