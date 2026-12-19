# 固定初训形状映射 v1

这是meaning-v4支持的一种末端生成器，不改变分布、语义、顺序或发布门槛。只在初训已成熟名单上拟合一次；全部结点与参数终身固定。

mapping.kind=`fixed_training_cdf_blend_v1`，声明有限正width_multiplier及0<blend<1。输入calibration/reference沿meaning-v2，成熟日、名单、样本量和年份由共享检查器核对。中心m为初训原始信号均值，s0=IQR/(2atanh(.6))。相异原始信号x_i、计数c_i的结点概率q_i=(累计c_i−c_i/2)/N；结点间线性插值。左指数尾q_0 exp((x−x_0)/t_l)，t_l=(x_1−x_0)q_0/(q_1−q_0)；右尾1−(1−q_k)exp(−(x−x_k)/t_r)，t_r=(x_k−x_{k−1})(1−q_k)/(q_k−q_{k−1})。尾部值/一阶导数连续，不剪裁输入。

令z=m+(X−m)/width。T=5+5tanh((z−m)/s0)；Q为上面的固定概率函数；z≤m时A=5Q(z)/Q(m)，否则A=5+5(Q(z)−Q(m))/(1−Q(m))。S=(1−blend)T+blend A。理论上连续严格递增，原m仍为5；极端浮点饱和并列按meaning-v4真实路径严格检查，不豁免。

核：`src/investment_assistant/fixed_score_shape.py`；统一入口meaning-audit-v4，保留原G参照。初训分布与评价期可能漂移，漂亮初训分布不等于评价通过；5分普通收益、排序G资格、账户、PIT与独立证据仍分别评价。禁止评价期经验分位数、未来收益拟合、随时间重算结点、资产复制阈值。旧历史入口不支持这个新生成器。
