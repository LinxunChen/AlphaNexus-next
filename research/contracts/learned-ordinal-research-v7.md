# 绝对风险水平与相对风险差

输入合同 learned-ordinal-research-v7 继承v6，不改变共同评分资格。

joint/risk_only的dual_speed允许事前声明risk_basis=relative或absolute。relative继续扣除成熟风险均值参照；absolute直接使用相同的成熟风险均值加可选部分压力，不扣参照。部分池和成熟训练完全沿原合同，绝对风险不是已校准的风险上限或未来保证。

encoding可声明tanh或atan；后者固定为5+10/pi*atan(U/width)，避免高幅度原始效用被tanh压到二进制端点。它只是算法研究输出编码，不授予5分的普通机会含义，不是正式映射阶段。相同编码的控制用于区分算法改变与账户仓位的刻度影响。所有实际金融设置计入有限累计台账。

旧输入版本拒绝新选项。省略时旧计算及输出字段保持；anchor只允许原relative/tanh语义。所有每日输出、原效用、风险收费、成熟和部分案例标识须可从同版输入精确重建。
