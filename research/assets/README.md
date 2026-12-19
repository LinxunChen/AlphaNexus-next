# 单标的研究

[项目首页](../../README.md) · [手工与自动研究](../../docs/autonomous-research.md) · [晋升规则](../contracts/score-promotion-v4.md)

`index.json` 记录研究对象、产品代码和研究方法。比如 QQQ 与 QQQM 的样本分开管理，历史代理只能用于约定用途。

初始化会为每个对象在本机建立独立的研究摘要、实验和经验记录。先在根目录查档案。

```sh
.venv/bin/python scripts/run_score_research.py asset-status --asset 563020 --brief
.venv/bin/python scripts/run_score_research.py shared status
```

已有评分方法可以每天计算。本机没有做过的实验，档案仍显示未开始。等本机有合格评分、对应输入、收盘行情和现金利率后，按[研究流程](../contracts/research-workflow.md)登记问题和预算。个人研究只采用同标的、同版本、连续交易日的样本。端点迟到、资料不全或重新取得的数据不同，先核查再继续。

首个季度或首份研究报告都不会自动更新在用模型。旧实验的登记摘要与新实验的真实证据分别保存。涉及个人记录的文件只留本机。
