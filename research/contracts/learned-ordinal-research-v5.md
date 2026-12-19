# 成熟回报估计与可观察部分风险的分离

继承[v4](learned-ordinal-research-v4.md)。拟合、中心、系数、基准仍只使用已经退出的完整一年案例。未到期案例只贡献已发生路径的压力观察，不伪装为成熟结果，不参与普通收益或风险均值拟合，不增加成熟支持数。

新增`dual_speed`显式声明mode、use_partial、anchor_column、amplitude、penalty、width。仅支持扩展成熟队列，不隐藏固定历史策略中途加入新信息。原v1—v4拒绝该结构。

每个训练主体分别绑定原价格/开盘/日历和原信号时状态。部分池包含已实际入场但尚未按一年期退出的原月末案例；入场按队列同一next_session_open/close约定，路径包括初始本金和至查询日的真实收盘。完整案例与部分池互斥。源冻结在查询日之前的队列不携带价格进入以后查询，不跨主体拼价格或沿用过期值。原点状态缺失必须失败，不能缩池。

设L_i为截至查询日已发生的部分最大回撤，m_i为当前完整成熟模型在该原点状态的风险均值估计。`gap=mean(max(L_i-m_i,0))`，整个部分池总权重1；多个起点共享行情，不当作独立风险案例，不因案例数更多增大总权重。`stress_drawdown=min(1,predicted_drawdown+gap)`只是一项压力修正，既不是新的条件均值，也不保证未来回撤下界/名义覆盖率。原predicted_drawdown均值单列保持。

joint效用为成熟相对收益减penalty×(stress_drawdown−成熟风险参照)，risk_only删除收益。anchor使用原技术基座加amplitude×tanh(成熟相对收益/width)，若启用部分压力，再减amplitude×tanh(penalty×gap/width)，最后裁到0—10。anchor减的是新增gap，不混入原成熟风险差，从而在gap=0时与无部分压力对照严格一致。少于2成熟案例时宏观/压力分支关闭：joint/risk_only解析5，anchor保留合法已知基座。

审计保存部分case IDs、L_i、m_i、各观察日期、gap、均值与压力值、公式组成和裁剪前分数。预测JSON的partial_case_ids与完整training_case_ids分开，全部精确重建；评价training_n仍只统计完整成熟案例。未来价格扰动、前缀重算、源过期、同一经济原点重复及退出边界须验证。

压力修正可能在风险发生后才下降，也可能因12个月持有池长期保留已经历的回撤而妨碍反弹。它不能倒改风险发生前的评分，不能替代年度机会资格或策略实际代价。共同金融门槛、值准、分布和发布边界不变。
