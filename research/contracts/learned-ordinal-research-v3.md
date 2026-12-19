# 具有支持收缩的成熟案例研究输入

本合同继承[v2](learned-ordinal-research-v2.md)的全部主体、成熟时钟、重建与预算要求，仅增补显式`support`估计结构。不修改共同经济门槛或旧v1/v2算法行为，不授权生产使用。

Gaussian相对权重仍由固定状态距离/带宽计算。另保存最近案例的绝对相似度`s=exp(-min(distance²)/(2h²))`；这是相似度系数，不是概率、置信水平或密度估计。按已成熟案例的买入年汇总相对权重W，`year_effective_n=1/sum(W²)`，只表达权重分散度，不是独立样本数。`support.mode=nearest_similarity`时α=s；`nearest_similarity_entry_year`时α=s×N/(N+prior_years)。所有尺度、prior_years与risk_quantile须事前固定，不根据结果重调。

收益及平均回撤向相同成熟集合的等权均值收缩。`predicted_return`、`predicted_drawdown`始终表示收缩后的均值估计；局部原估计另存。风险可声明`risk_quantile=null`使用均值，或固定(0,1)内分位数，使用升序累计权重首次达到分位数的经验逆CDF；整体参照使用相同案例等权经验分位数。`stress_drawdown`表示局部和整体分位数的线性收缩，**不是混合分布分位数，也不承诺名义覆盖率**，不替代平均回撤字段。

相对收益效用为α(muY-bY)，联合效用再减penalty×α(localRisk-baseRisk)，风险单项为-α(localRisk-baseRisk)。固定tanh仅编码排序；α接近零自然接近5分，不能解释为已验证的普通机会或安全。少于两例保持解析中性初值；未来到期标签不得进入支持与参照。

注册必须冻结v3合同、估计实现和所有队列/支持配置；v2明确拒绝附加support，避免把新算法藏在旧合同下。共同CLI逐日精确重建并核对完整case IDs。完整原生相位、删除、配对、值准、分布、策略和发布边界全部不变。
