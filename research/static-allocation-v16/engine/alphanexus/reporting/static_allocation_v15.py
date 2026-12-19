"""V15 report using the stable static-allocation report schema."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from alphanexus.backtest.static_allocation_parameters import fingerprint
from alphanexus.reporting.static_allocation_v10 import _pct
from alphanexus.reporting.static_allocation_v12 import _robustness_row
from alphanexus.reporting.static_allocation_v14 import (
    _candidate_cards,
    _classes,
    _historical_table,
    _main_row,
    _parameter_table,
    _subclasses,
    _write_curve_artifacts,
)

if TYPE_CHECKING:
    from pathlib import Path


REPORT_SCHEMA_VERSION = "static-allocation-reader-v1"
REPORT_SECTIONS = (
    "研究怎么做，什么样才算过关",
    "结论：优质候选及相对基准的变化",
    "每套候选的完整 Excel 大类和小类参数",
    "累计收益曲线",
    "大类配置分析",
    "小类配置分析",
    "再平衡建议",
    "每套候选的稳健性结果",
    "为什么这些结果比较可靠",
    "计算口径与研究边界",
    "附件：技术台账与历史候选比较",
)

REQUIRED_TABLE_HEADERS = (
    "| 项目 | 本轮实际做法 |",
    "| 条件 | 代码里的真实要求 | 意味着什么 |",
    "| 复核项目 | 代码实际如何判定 | 它在防什么 |",
    "| 候选类别 | 评价标准与选择顺序 | 适用场景 |",
    "| 方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 研究门槛 |",
    "| 参数组 | Excel 参数 | 正式基准 |",
    "| 候选 | 美股有效小类 | 美股最大单项 | A股有效小类 | A股最大单项 | 年化收益 | 最大回撤 |",
    "| 历史候选 | 关键参数 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 完整复核 |",
    "| 搜索阶段 | 理论或预算量 | 生成前底线过滤 | 实际生成 | 去重剔除 | 进入回测 |",
    "| 美股有效小类 | A股有效小类 | 进入细搜索 |",
)


def _primary(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    return next((item for item in candidates if "全局均衡型" in str(item["style"])), candidates[0])


def _direction(before: float, after: float) -> str:
    return "增加" if after > before else "减少" if after < before else "维持"


def _class_analysis(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    primary = _primary(candidates)
    base, cells = baseline["parameters"], primary["parameters"]
    rows = [
        (
            "股票",
            "提供长期增长，也最容易放大回撤",
            _direction(base["B50"], cells["B50"]),
            f"核心内由 {base['B50']:.0%} 调整为 {cells['B50']:.0%}；是否值得取决于收益改善能否通过同一套回撤和压力复核。",
        ),
        (
            "短债现金",
            "降低波动，并为再平衡保留资金",
            _direction(base["B52"], cells["B52"]),
            f"核心内由 {base['B52']:.0%} 调整为 {cells['B52']:.0%}，仍须守住 30% 下限。",
        ),
        (
            "黄金",
            "在部分权益压力期分散风险",
            _direction(base["B54"], cells["B54"]),
            f"核心内为 {cells['B54']:.0%}，折合全资产 {cells['B54'] * 0.8:.1%}，仍受全资产 10% 上限约束。",
        ),
    ]
    lines = ["| 维度 | 在组合中的作用 | 本轮方向 | 后续判断方法 |", "|---|---|---|---|"]
    lines.extend(f"| {' | '.join(row)} |" for row in rows)
    return lines


def _subclass_analysis(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    cells = _primary(candidates)["parameters"]
    base = baseline["parameters"]
    rows = [
        (
            "美股／A股",
            f"美股 {base['C50']:.0%} → {cells['C50']:.0%}；A股 {base['D50']:.0%} → {cells['D50']:.0%}",
            "地区比例由搜索结果决定，但仍受全资产美元敞口上限约束。",
        ),
        (
            "VOO／QQQ／BRK-B",
            f"{base['O2']:.0%}／{base['O4']:.0%}／{base['O6']:.0%} → {cells['O2']:.0%}／{cells['O4']:.0%}／{cells['O6']:.0%}",
            "不再人为限制单项比例；集中到一只也必须通过相同的回撤、压力和邻近比例复核。",
        ),
        (
            "红利低波／红利质量／A500",
            f"{base['O8']:.0%}／{base['O9']:.0%}／{base['O10']:.0%} → {cells['O8']:.0%}／{cells['O9']:.0%}／{cells['O10']:.0%}",
            "早期共用代理无法精确区分两只红利 ETF；真实共同期只提供较短的补充证据。",
        ),
        (
            "人民币／美元短债",
            f"{base['C52']:.0%}／{base['D52']:.0%} → {cells['C52']:.0%}／{cells['D52']:.0%}",
            "两种短债与美股一起计入美元敞口，不能只看股票地区比例。",
        ),
    ]
    lines = ["| 小类 | 均衡型相对基准 | 怎么理解 |", "|---|---|---|"]
    lines.extend(f"| {' | '.join(row)} |" for row in rows)
    return lines


def _concentration_table(candidates: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| 候选 | 美股有效小类 | 美股最大单项 | A股有效小类 | A股最大单项 | 年化收益 | 最大回撤 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for item in candidates:
        sleeves = item["classification"]["concentration"]["sleeves"]
        lines.append(
            f"| {item['style']} | {sleeves['US']['active_assets']} | {_pct(sleeves['US']['maximum_weight'], 0)} | "
            f"{sleeves['CN']['active_assets']} | {_pct(sleeves['CN']['maximum_weight'], 0)} | "
            f"{_pct(item['summary']['annualized_return'])} | {_pct(item['summary']['max_drawdown'])} |"
        )
    return lines


def _candidate_summary(candidates: list[dict[str, Any]]) -> str:
    primary = _primary(candidates)
    return f"全局均衡型采用：{_classes(primary['parameters'])}；{_subclasses(primary['parameters'])}。"


def _historical_table_v15(
    history: list[dict[str, Any]], checks: list[dict[str, Any]], baseline: dict[str, Any], days: int
) -> list[str]:
    """Reuse the table layout while removing V14's diversification gate semantics."""
    normalized_checks = [{**item, "diversified": True} for item in checks]
    return _historical_table(history, normalized_checks, baseline, days)


def validate_v15_report_schema(path: Path, candidates: list[dict[str, Any]]) -> None:
    """Validate stable structure without freezing explanatory prose."""
    content = path.read_text(encoding="utf-8")
    headings = [
        line.removeprefix("## ").split(". ", 1)[-1]
        for line in content.splitlines()
        if line.startswith("## ")
    ]
    if headings != list(REPORT_SECTIONS):
        raise ValueError("V15 报告的11个模块或顺序发生变化")
    missing = [header for header in REQUIRED_TABLE_HEADERS if header not in content]
    if missing:
        raise ValueError("V15 报告缺少固定表格字段：" + "、".join(missing))
    for item in candidates:
        style = str(item["style"])
        required = (f"### {style}", "大类：", "小类：", "执行：每月检查")
        if any(value not in content for value in required):
            raise ValueError(f"V15 候选卡片结构不完整：{style}")
    if "![累计收益曲线](equity-curves.svg)" not in content:
        raise ValueError("V15 报告缺少统一累计收益曲线")


def _search_ledger(search: dict[str, Any]) -> list[str]:
    stats = search["stage_statistics"]
    stages = [
        (
            "性能试跑",
            f"{int(stats['pilot']['unique_replays']):,}",
            "有效父组合内抽样",
            stats["pilot"],
        ),
        (
            "25点粗网格",
            f"{int(search['coarse_factorial_rows']):,}",
            f"{int(search['coarse_hard_prefiltered_rows']):,}",
            stats["coarse_factorial"],
        ),
        (
            "5点九结构细搜索",
            f"{sum(int(value) for value in stats['global_stratified']['admitted_by_support'].values()):,}",
            "有效父组合内抽样",
            stats["global_stratified"],
        ),
    ]
    stages.extend(
        (f"联动精炼第{index}轮", f"{int(item['raw_parameter_rows']):,}", "生成前逐项过滤", item)
        for index, item in enumerate(search["refinement_statistics"], start=1)
        if item.get("unique_replays") is not None
    )
    lines = [
        "| 搜索阶段 | 理论或预算量 | 生成前底线过滤 | 实际生成 | 去重剔除 | 进入回测 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for label, theoretical, filtered, item in stages:
        lines.append(
            f"| {label} | {theoretical} | {filtered} | {int(item['raw_parameter_rows']):,} | "
            f"{int(item['duplicates']):,} | {int(item['unique_replays']):,} |"
        )
    lines += ["", "| 美股有效小类 | A股有效小类 | 进入细搜索 |", "|---:|---:|---:|"]
    coverage = stats["global_stratified"]["admitted_by_support"]
    for us in (1, 2, 3):
        for cn in (1, 2, 3):
            lines.append(f"| {us} | {cn} | {int(coverage[f'{us}-{cn}']):,} |")
    return lines


def render_v15_local_report(result_path: Path) -> dict[str, str]:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    search, history, baseline = result["search"], result["historical_compatibility"], result["baseline"]
    if not search.get("search_complete") or not search.get("review_complete") or not history.get("complete"):
        raise ValueError("V15 搜索、复核或历史审计未完成，拒绝渲染优质候选报告")
    if not search.get("historical_regression", {}).get("passed", False):
        raise ValueError("历史候选严格支配本轮结果，必须扩展通用搜索后才能发布")
    if search.get("invalid_candidates_sent_to_replay") != 0:
        raise ValueError("V15 有违反配置底线的候选进入回测，拒绝生成报告")
    candidates = [item for item in result["representatives"] if item["classification"]["tier"] == "优质候选"]
    if not candidates:
        raise ValueError("V15 没有通过完整门槛的优质候选")

    output = result_path.parent
    chart_path, echarts_path = _write_curve_artifacts(result, output, candidates)
    certification_path = output / "certification.json"
    certification = json.loads(certification_path.read_text(encoding="utf-8")) if certification_path.exists() else {}
    certified = certification.get("certification_status") == "certified"
    certification_lines = [
        (
            "> **研究认证通过**：计算正确、搜索覆盖和稳健性检查完整。"
            if certified
            else "> **研究认证待完成**：当前报告还没有取得计算、输入、搜索、稳健性和发布产物的完整机器认证。"
        ),
        "",
    ]
    days, sample = int(result["sample"]["valuation_days"]), result["sample"]
    main = [
        "| 方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 研究门槛 |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
        _main_row("正式基准＋月度3/30", baseline, baseline, days),
        *[_main_row(str(item["style"]), item, baseline, days) for item in candidates],
    ]
    robust: list[str] = []
    for item in candidates:
        robust += [f"### {item['style']}", "", "| 检查项目 | 结果 |", "|---|---|"]
        robust += _robustness_row(item, baseline, sample, result["proxy_identifiability"]["all_real_common_start"])
        robust.append("")
    historical_checks = list(certification.get("historical_candidate_checks", []))
    report = [
        "# 核心仓位静态资产配置 V15：固定月度 3/30 后的完整研究报告",
        "",
        *certification_lines,
        "## 1. 研究怎么做，什么样才算过关",
        "",
        "这一节把实验设置、配置底线和稳健性标准放在一起。先统一回测口径，再从源头排除不符合底线的组合，最后检查结果是否只在某段历史或某个精确比例上好看。",
        "",
        "### 1.1 回测和搜索口径",
        "",
        "| 项目 | 本轮实际做法 |",
        "|---|---|",
        "| 正式基准 | `config/portfolio_strategies.json`；核心固定占全部可投资资产 80%，未读取 Excel 改权重。 |",
        f"| 数据 | {sample['start']} 至 {sample['end']}，{days:,} 个估值日；开始后冻结 canonical 前复权行情、汇率、短端利率与 revision。 |",
        "| 成交 | 收盘后形成决策，下一当地开盘成交；跨市场按当时可见价格、汇率与资金预算执行。 |",
        "| 再平衡 | 每月检查七个风险标的与人民币／美元短债；全资产绝对偏离≥3个百分点，或相对目标偏离≥30%，任一满足即恢复目标。 |",
        "| 成本 | 使用正式配置中的双边佣金与汇兑成本；压力复核对基准和候选同时加严。 |",
        f"| 搜索 | 先过滤现金、美元敞口和黄金不合格的大类组合，再展开股票小类。粗搜索检查 {search['coarse_generated_valid_rows']:,} 个有效组合；随后按九种持仓结构做5个百分点细查和两轮联动精炼。不符合底线的组合不会进入回测。完整方法见[《资产配置回测研究方法论》](../../operations/strategy-research-methodology.md)。 |",
        "",
        "| 读表指标 | 怎么算，意味着什么 |",
        "|---|---|",
        "| 年化收益 | 含成本复利增长折算为每年，回答长期增长效率。 |",
        "| 最大回撤 | 从历史高点到后续低点的最深跌幅，是风险底线。 |",
        "| 严重回撤均值 | 最深 5% 水下日的平均跌幅，反映深跌期间通常有多难受。 |",
        "| 下跌捕获率 | 基准下跌月份中承受的复合跌幅比例；低于100%通常更抗跌。 |",
        "| 夏普率 | 相比人民币短端利率，每单位净值波动换来的额外收益。 |",
        "| 交易负担 | 主动调仓次数和年化双边换手；每月检查不等于每月交易。 |",
        "### 1.2 进入稳健性复核前，先过配置底线",
        "",
        "这些条件会在候选生成时直接过滤。组内持有几只、单只占多少不属于配置底线，也不影响推荐资格。",
        "",
        "| 条件 | 代码里的真实要求 | 意味着什么 |",
        "|---|---|---|",
        "| 现金缓冲 | 核心仓位内部的短债现金不低于30% | 这是核心组合的缓冲，不是家庭全部资产的现金比例。 |",
        "| 美元资产 | 占全部可投资资产不超过60% | 美股和美元短债合并计算，避免货币敞口过度集中。 |",
        "| 黄金 | 占全部可投资资产不超过10% | 黄金承担分散作用，不能成为主导仓位。 |",
        "| 权重结构 | 参数使用整数百分点；叶子权重加总为100%；不允许负权重或杠杆 | 结果可以落回现有配置表，也不会靠借钱或做空改善历史指标。 |",
        "",
        "### 1.3 稳健性复核的真实通过标准",
        "",
        "| 复核项目 | 代码实际如何判定 | 它在防什么 |",
        "|---|---|---|",
        "| 全样本与固定阶段回撤 | 全样本以及每个预设阶段的最大回撤，都不能比正式基准多2个百分点以上 | 防止更高收益掩盖某一段明显更深的亏损。 |",
        "| 连续年度落后 | 连续两个自然年的累计收益都比基准低2个百分点以上才否决；单个落后年份只记录 | 防止组合长时间失效，又不过度惩罚正常轮动。 |",
        "| 真实ETF共同期 | 共同期内不能同时收益低于基准、最大回撤又深于基准 | 防止长期代理的结论换成真实产品后站不住。 |",
        "| 五个压力情景 | 两档额外成本，以及人民币、美元、人民币＋美元短端利率各下降1个百分点；每个情景都要通过风险检查，且不能同时收益更低、回撤更深 | 防止结论只依赖理想成本或单一利率环境。 |",
        "| 2年／3年滚动窗口 | 胜率只展示；硬条件是任何滚动窗口的相对回撤都不能比基准多2个百分点以上 | 防止少数连续窗口出现不可接受的风险。 |",
        "| 邻近比例 | 关键参数上下移动1或2个百分点；合格邻近组合至少70%通过风险检查，优质候选要求80% | 防止最终比例只是稍微移动就失效的尖点。 |",
        "| 优质候选额外缓冲 | 最差相对回撤收紧到不超过基准1.5个百分点，邻近通过率达到80% | 给长期持有留余量。 |",
        "| 历史候选 | 旧版本候选按同一数据、成本和3/30规则重放 | 防止新报告只因口径变化看起来更好。 |",
        "",
        "通过顺序是：配置底线 → 2个百分点回撤硬线及全部风险复核 → 70%邻近硬线 → 1.5个百分点回撤缓冲和80%邻近推荐线。集中程度不在这条判断链里。",
        "",
        "| 候选类别 | 评价标准与选择顺序 | 适用场景 |",
        "|---|---|---|",
        "| 少改动型 | 年化收益或夏普至少一项超过基准；经 Pareto 筛选后，依次优先改动距离小、换手低、年化收益高。 | 想在原配置上小幅优化。 |",
        "| 稳健防守型 | 严重回撤均值不能差于基准、下跌捕获率不高于100%；之后依次比较严重回撤、下跌捕获率、收益和换手。 | 优先改善深跌体验。 |",
        "| 全局均衡型 | 年化收益至少高于基准0.5个百分点、夏普不低于基准；之后依次优先最大回撤较浅、夏普较高、收益较高、换手较低。 | 作为长期核心的综合选择。 |",
        "| 收益增强型 | 年化收益至少高于基准0.5个百分点；之后依次优先收益、夏普和低换手，最终仍须通过全部稳健性门槛。 | 更看重增长效率。 |",
        "| 结构精简型 | 先选实际使用的股票小类更少的组合，再比较收益、夏普和换手；允许单个地区只保留一个小类。 | 降低维护复杂度，同时接受更集中的风格风险。 |",
        "",
        "## 2. 结论：优质候选及相对基准的变化",
        "",
        *main,
        "",
        _candidate_summary(candidates),
        "历史候选已按同一规则重放，没有发现严格支配本轮全局均衡型的旧候选。",
        "",
        "## 3. 每套候选的完整 Excel 大类和小类参数",
        "",
        *_parameter_table(baseline, candidates),
        "",
        *_candidate_cards(candidates),
        "## 4. 累计收益曲线",
        "",
        "![累计收益曲线](equity-curves.svg)",
        "",
        "思源笔记使用同源的 `equity-curves.echarts.json` 生成交互图；静态图和交互图的月末数据、系列顺序与颜色完全一致。",
        "",
        "## 5. 大类配置分析",
        "",
        "先看全局均衡型相对正式基准的变化，再判断收益改善来自承担更多风险，还是来自组合内部重排。",
        "",
        *_class_analysis(baseline, candidates),
        "",
        "### 如果进一步集中大类，会得到什么",
        "",
        "| 做法 | 可能的好处 | 主要风险 | 本轮判断方法 |",
        "|---|---|---|---|",
        "| 提高股票、压低短债 | 上涨期更容易提高收益 | 回撤更深，现金缓冲更少 | 必须重新通过30%现金底线和全部回撤、压力复核。 |",
        "| 提高黄金 | 部分极端风险期可能更抗跌 | 权益强势期可能拖累收益 | 全资产10%是硬上限，不从历史高收益继续外推。 |",
        "| 提高短债现金 | 净值更稳、再平衡资金更充足 | 长期增长可能下降 | 适合防守偏好，不能只凭回撤更浅就替代增长目标。 |",
        "",
        "## 6. 小类配置分析",
        "",
        "小类比例参加了完整搜索。代码不再预设至少两只或单项70%上限，最终保留什么，只看目标和其余硬约束。",
        "",
        *_subclass_analysis(baseline, candidates),
        "",
        "### 集中程度怎么看",
        "",
        *_concentration_table(candidates),
        "",
        "更集中通常更容易维护，也可能减少小额调仓；风险是结果更依赖单一指数、公司或风格。这里不把集中本身判为好或坏，而是同时看收益、回撤、压力情景和比例微调后的稳定性。某个集中组合如果全部通过，就可以成为正式候选；如果失败，报告列出真正没有通过的项目。",
        "",
        "## 7. 再平衡建议",
        "",
        "固定采用月度3/30。它来自此前独立的规则复核；除非成本、税务、现金流或执行方式改变，不在每轮配置研究中重复挑选再平衡规则。",
        "",
        "## 8. 每套候选的稳健性结果",
        "",
        "下面逐项说明候选在不同时间、真实ETF、压力情景和邻近比例下的表现。",
        "",
        *robust,
        "## 9. 为什么这些结果比较可靠",
        "",
        "同一配置依次接受全样本、固定阶段、滚动窗口、年度、真实ETF共同期、压力和邻近参数检查。候选生成前已经应用配置底线；配对区块重抽样和PBO只用于描述不确定性与选择偏差，不代表未来胜率。",
        "",
        "## 10. 计算口径与研究边界",
        "",
        "全资产偏离等于固定核心80%乘以核心内叶子权重偏离；Excel实盘仍以随卫星变化的真实全资产gap为准。真实ETF共同期较短，历史回测也不能保证未来收益或回撤。",
        "",
        "## 11. 附件：技术台账与历史候选比较",
        "",
        *_historical_table_v15(history["anchors"], historical_checks, baseline, days),
        "",
        *_search_ledger(search),
        "",
        f"粗网格理论组合 {search['coarse_factorial_rows']:,} 个，生成前过滤 {search['coarse_hard_prefiltered_rows']:,} 个，实际展开 {search['coarse_generated_valid_rows']:,} 个；进入回测的非法候选为 {search['invalid_candidates_sent_to_replay']}。",
        f"行情 revision：`{result['source_snapshot']['market_data_revision_id']}`；冻结输入哈希：`{result['source_snapshot']['input_content_hash']}`；协议哈希：`{result['protocol_hash']}`。",
        "",
        "### 研究认证台账",
        "",
        (
            f"认证状态：`{certification.get('certification_status')}`；输入状态：`{certification.get('data_status')}`；"
            f"搜索状态：`{certification.get('search_status')}`；稳健性状态：`{certification.get('robustness_status')}`。"
            if certification
            else "尚未生成 `certification.json`，本报告不能视为已认证。"
        ),
        "",
        (
            f"PBO诊断：{float(certification['selection_bias_diagnostic']['pbo']):.1%}。它不是未来失败概率。"
            if certification.get("selection_bias_diagnostic", {}).get("pbo") is not None
            else "PBO诊断未能识别；原因已记录在认证文件中。"
        ),
    ]
    path = output / "report.md"
    path.write_text("\n".join(report), encoding="utf-8")
    validate_v15_report_schema(path, candidates)
    return {"report": str(path), "chart": str(chart_path), "echarts": str(echarts_path)}


def write_v15_dashboard_manifest(*, result_path: Path, report_path: Path, output_path: Path) -> Path:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    baseline = dict(result["baseline"])
    preferred = ("少改动型", "稳健防守型", "全局均衡型")
    by_style = {str(item["style"]): item for item in result["representatives"]}
    candidates = [by_style[name] for name in preferred if name in by_style]
    if not candidates:
        candidates = list(result["representatives"][:3])
    if not candidates or any(not item["classification"]["strong_recommendation_passed"] for item in candidates):
        raise ValueError("V15 Dashboard 缺少已通过完整复核的代表候选")

    def candidate(rank: int, item: dict[str, Any]) -> dict[str, Any]:
        summary, base_summary = item["summary"], baseline["summary"]
        return {
            "rank": rank,
            "representation": item["style"],
            "parameters": item["parameters"],
            "allocation": item["allocation"],
            "policy": item["policy"],
            "summary": summary,
            "concentration": item["classification"]["concentration"],
            "delta_vs_baseline": {
                key: float(summary[key]) - float(base_summary[key])
                for key in ("annualized_return", "max_drawdown", "sharpe_ratio")
            },
            "review_state": "通过",
        }

    sample = result["sample"]
    summary = {
        "status": "ready",
        "research_version": "V15",
        "report_schema_version": REPORT_SCHEMA_VERSION,
        "protocol_version": str(result["protocol"]["version"]),
        "config_hash": result["config_hash"],
        "report_id": result["research_id"],
        "conclusion": _candidate_summary(candidates),
        "sample": {**sample, "market_data_revision_id": result["source_snapshot"]["market_data_revision_id"]},
        "formal_baseline": baseline,
        "constraints": {
            "minimum_total_cash_weight": 0.30,
            "maximum_usd_asset_weight": 0.60,
            "maximum_total_gold_weight": 0.10,
            "concentration_handling": "report_only",
        },
        "observation_candidates": [candidate(index, item) for index, item in enumerate(candidates, start=1)],
        "reading_note": "候选是长期核心配置研究结果，不会自动修改正式权重或生成交易指令。",
    }
    payload = {
        "schema_version": 4,
        "report_id": result["research_id"],
        "generated_at": result["generated_at"],
        "generator": "alphanexus.reporting.static_allocation_v15",
        "dashboard_summary": summary,
        "summary_sha256": fingerprint(summary),
        "provenance": {
            "data_as_of": sample["end"],
            "config_hash": result["config_hash"],
            "market_data_revision_id": result["source_snapshot"]["market_data_revision_id"],
            "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
            "report": str(report_path),
        },
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_suffix(output_path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(output_path)
    return output_path


__all__ = [
    "REPORT_SCHEMA_VERSION",
    "REPORT_SECTIONS",
    "render_v15_local_report",
    "validate_v15_report_schema",
    "write_v15_dashboard_manifest",
]
