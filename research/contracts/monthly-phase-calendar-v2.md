# 完整交易日历中的月内相位缺位

显式选择monthly-phase-calendar-v2时，计划必须声明market。完整原生行情日历先验证，漏行情仍报错；真实月份少于指定交易日序号时，记录signal_ordinal_absent或exit_ordinal_absent，不移动日期、不伪造价格或收益。信号缺位月份没有信号；退出缺位时保留原信号行、无收益标签，并与未来待到期区分。采用真实下一交易日开盘或显式next_session_close，其他收益/现金/风险规则保持。

历史monthly-phase-sampling-v1及close-entry-monthly-phase-v1继续按原规则拒绝缺位，不修改旧计划、合同或冻结判定。新报告保存完整calendar_absences；日历缺位不充当成熟案例、独立样本或通过证据。
