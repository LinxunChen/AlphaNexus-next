# BRK固定校准观察版

本版 `BRK-B-X-CAL-v2` 将原X盈利收益率末端映射改为固定初训均值/IQR映射75%＋初训CDF形状25%，宽度1。初训60例截至2013-04-30已成熟，只拟合一次；2013-05-01起评分、2013-06-03起独立账户。原财务口径、原始信号、方向、排序、并列与同样本G保持；仓位改变，所以账户收益另比。原X记录和账户保留在旧库。

本次选择原研究位置221，沿用已看过的开发历史，累计位置229；不是新增独立投资发现。既有PB时期依赖、较弱三年辅助、历史PIT及独立前瞻缺口继续披露。

共同规范以[统一验收](../research/contracts/score-meaning-v4.md)及其JSON为唯一权威，不在本资产复制阈值。主/辅助角色显式绑定；旧计划必须另存重评，旧判定不回写。5分是有容忍带的普通相对机会档，不能解释为精确平均未来收益、概率或买入阈值。删年偏差仍留警示，不因改成诊断而声称稳定通过。

独立库 `data/brkb-x-cal-observation.sqlite`；原来源沿用 `data/BRK-B-X-v1-inputs` 及原发行人/SEC核验，不新增数据源。后台轻/深检读取统一quality-v5，并校验报告、计划、CSV、实现和当前全日分布；来源、样本或证据变化进入复核，禁止自动重训/调阈值。模型初次观察沿既有通知基线和去重规则，不补发旧消息。

发布与回滚证据：`data/local-artifacts/brkb-calibrated-release-v32/release-evidence.json`。回滚脚本默认只读：

```sh
.venv/bin/python data/local-artifacts/brkb-calibrated-release-v32/rollback.py
# 明确执行回滚时：
.venv/bin/python data/local-artifacts/brkb-calibrated-release-v32/rollback.py --apply
```

仅恢复BRK到旧观察库，保留两版全部分数与账户及兼容共享代码；禁止用整库覆盖新业务行。自然新交易日、新季度、新月执行、休眠恢复、通知自然收悉及一年成熟前瞻只能在发生后验证；受控续期不能替代这些结论。
