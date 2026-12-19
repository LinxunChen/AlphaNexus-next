# 多主体成熟案例的评分研究输入

本合同扩展[v1](learned-ordinal-research-v1.md)的输入证据，保留共同经济门槛、支持和发布要求。适用于多个明确主体的训练队列及预登记的特征/更新对照，不按资产复制实现。

每个队列分别绑定主体、profile、ResearchInputs与原始时点特征。用共同一年持有标签重建结果；相同主体同一持有案例不能跨队列重复计数。`cohort_id:signal_date`是唯一训练身份。产品主体与训练主体、市场、币种、现金逐项核验，代理训练不能称为纯原生训练，不拼接不同主体的执行价格。

固定特征尺度、估计器和更新政策均事前声明。每次查询只可使用已经退出的案例，固定历史对照再受退出日截止限制；少于两个成熟案例时记录显式解析初始5分。预测保存完整`training_case_ids`，旧`training_signal_dates`必须为空；登记逐日重新生成分数并核对每条预测的训练成员。每项预测的training_n按case IDs计数，解析初始状态不伪造训练支持。

队列可显式声明`holding_execution=next_session_open/next_session_close`，缺省保留原开盘口径。只用实际对应价格，不能以收盘填充开盘；同一主体的训练与评价入场口径必须一致。收盘研究仍受`close-entry-information-v1`约束，不成为ETF开盘证据。

相对机会估计器可显式使用`conditional_relative_return`或`conditional_relative_joint`。它们在同一查询日、同一已成熟训练集合上分别计算条件加权均值与不按状态筛选的等权均值；排序效用为二者收益差，或收益差减去预登记penalty乘以两者回撤差。Gaussian状态距离、bandwidth、width及初值规则与原估计器相同。审计额外保存`reference_return`、`reference_drawdown`、`relative_utility`。该中心随已成熟信息更新，属于新评分算法，必须登记累计试验并完整重验；不能作为保序末端映射或作为已验证的5分普通机会解释。原估计器行为不变，旧冻结运行时继续恢复旧版本。

研究输出仍仅是排序量。四项检查、所有原生/辅助相位、系统删除和旧版配对要求不变；本输入扩展不授予PIT、独立验证、值准、发布或生产使用资格。v1既有入口和冻结结果保留。
