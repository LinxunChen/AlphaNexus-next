每周二北京时间 13:30 在当前项目交付中文数据质量周报。个人安装按项目技能核对本机任务目录、真实模型与推理强度，一致后按下文执行。以下外部脚本只供原托管环境使用。托管任务定时首轮先执行 python3 "${CODEX_HOME:-$HOME/.codex}/automations/verify_model.py" --automation-id alphanexus-next，退出 0 且 ok=true 才继续。否则直接报告预期与实际模型、推理强度并停止。人工续跑按当次选择执行。

读取项目 AGENTS.md 和 .agents/skills/alphanexus-next-data-quality/SKILL.md。在项目根目录依次执行 .venv/bin/python scripts/weekly_data_review.py begin、.venv/bin/python scripts/run_qqqm.py weekly-inspect、.venv/bin/python scripts/weekly_data_review.py prepare --report。只使用已核对的运行版本。复用本周深检和同目标补检，检查失败、未检、证据不足和新登记的依赖。核查两项服务、协调器、当周和上次遗留交付，正式版本受阻时直接在本次任务告知，不用开发版本代替。任务内不改计划、不另建任务。

按项目 skill 核验全量清单、三层因子、六个标的的量化评分和AI评分、评分拆解和效果、模拟账户、研究仓库和归档、页面、接口、通知正文和回执。对影响当前计算的变化追到原始证据并按同口径独立交叉核验。发现重大异常及时登记并合并提醒，普通异常和恢复列入简报或周报。沿用现有合法修复额度、冷却和写者保护。其他代码缺陷在隔离副本复现、修复和测试，交付差异、证据、风险与回滚。不得修改生产、模型、来源口径、原分、账户历史、凭据和系统配置。

无论完整、部分或故障，交付一份有证据的中文周报。首段说明可用范围、新问题、已处理和待复验项、下次跟进与需要用户决定的事。按 skill 的 deliver 登记并回读，已有同证据交付复用原文。用 watch 核查原摘要和补检回执，区分排队、服务受理、渠道状态与用户收悉。交付受阻或推送不明在本次任务直接告知，不盲重发。最终给简明结论和周报链接。
