# 研究与运行产物存储

本规则同时管理现有冗余和新任务增长。评分算法、金融验收门槛和历史结论不由存储操作改变。任务结束、算法达标、上线完成及档案保留状态分别表达。

量化评分的现行规范、研究报告及逐版批准保存在业务库同目录的 `score-promotions.sqlite`。报告引用的冻结输入属于保全范围。备份、迁移及还原这个独立台账时使用 SQLite 一致快照。核对规范指纹、各版报告和批准回执后再使用恢复副本。

## 保留与清理

| 内容 | 默认处理 |
|---|---|
| 实际运行、当前研究及其传递依赖、关键反例、必要恢复链 | 完整保留，可无损压缩和去重 |
| 已结束的可再生验收工作副本 | 保留必要结果与回执，核对引用和使用状态后回收 |
| 独有故障现场 | 无损归档，核对完整解压哈希后释放展开副本 |
| 被替代且不再支撑当前结论的旧研究 | 可保留结论、关键证据与试验台账，删除无独有价值的明细；标记不再保证完整复现 |
| 重复stdout、重复导出、相同嵌入报告 | 保留一个权威版本；独立内容不因日期或失败被删除 |
| 发布恢复材料 | 保全当前发布和最近一个已验证可恢复版本的完整恢复链；更老版本先核对独有数据及依赖 |

精简旧研究必须同时确认任务结束、有明确替代、不承担当前依赖及关键来源/反例用途。保留假设、主要结果、放弃原因、关键图表和累计试验记录，原失败/不足判定与累计搜索预算保持。保留状态使用`完整保留`、`无损冷归档`、`仅结论与台账`；后者不能继续充当完整验收证据。用途不明继续保留。

删除从明确清单执行。清单绑定实际文件指纹、保留证据和处理理由；执行前重新读取线上路由及研究入口，检查打开句柄和WAL，文件或保留证据变化即停止。清理回执记录实际逐项结果；目录大小和磁盘余量变化分别报告。并发研究/发布的材料须显式保护。

## 共同机制

- `artifact_store`以原字节SHA-256标识不可变内容，gzip压缩保存；同时校验压缩内容哈希、还原大小与原哈希。普通可写副本采用APFS写时复制或独立复制，不使用共享可写硬链接。
- 算法到映射交接保存`algorithm-review.tree.json`及对象引用，冻结与发布校验继续检查完整依赖。使用时临时还原原目录；完成后回收工作目录。清单指向对象库，跨机器迁移时须同时带上对象依赖，不能只拷贝清单。
- 冻结源码、合同与CSV保留既有读取布局，支持时以独立写时复制减少物理重复。旧冻结版本和原哈希保持原义；归档文件需先还原再运行旧程序。
- `artifact_jobs`统一登记归属、PID/进程启动时间、状态和同项目并发容量预算。项目主库与产物库同卷时，研究和备份任务启动前，按主库当前已提交的 SQLite 页数与实际镜像份数，为下一次巡检留出空间。该额度加在 5 GiB 基础余量和并发任务尚未写入的预算之上。巡检本身可以使用这份镜像预算。外部应用不受此登记控制，因此大写入期间继续检查空间。
- 成功任务仅自动释放本次独占、未发布且无证据引用的工作目录。中断或归属不明不凭年龄删除；独有失败现场保留。快照/解包等纯再生产物失败时保留有界诊断回执，释放本次部分副本，避免失败重试再堆满磁盘。
- `snapshot_session`对一个一致性基线派生多个独立副本，包含WAL中的已提交数据；质量检查、共同发布备份和旧QQQM演练入口使用共同管理。历史冻结脚本仍保留，手工调用前按本规则检查；不因旧脚本可用而绕过新任务入口。
- 对象引用和归档清单须随恢复材料保留。当前不按对象年龄自动清除证据对象；清理证据需先核对清单、归档标记、发布恢复链与活跃使用者。

## 独立周报

`data/codex-quality-reviews/reports/` 保留最近三份已登记的 Codex 独立周报。每次 `scripts/weekly_data_review.py record` 成功后检查保留数量，按周将更早正文无损压缩到 `archive/`，并在 `archive/rotations/` 保存逐项执行回执。原回执位于 `receipts/`，调度及故障证据位于 `operations/`。归档范围仅限周报回执指向的正文；程序巡检记录和快照单独保留。

已归档正文仍可由 `status` 校验。需要展开时，运行 `scripts/manage_artifacts.py restore --marker <archive/markers/下的标记路径> --to <新的查看路径>`。手动重试轮换可运行 `scripts/weekly_data_review.py archive`，并检查输出中的 `retention`。

## 运行诊断与兼容性

大型`runtime_ticks.payload`与`quality_reports.payload`压缩后按内容存入同一数据库的`diagnostic_objects`，原记录保留引用和检索元数据。选择同库对象表是为了让SQLite一致备份与回滚自动包含完整依赖，避免外部文件遗漏。相同内容复用对象；不能仅移出大JSON而保留未经压缩的重复副本。

项目`storage.connection`同时读取旧内联JSON和新对象引用，保持`sqlite3.Row`及原JSON结果。元数据查询保留SQLite原生JSON函数；检查项使用与原文哈希关联的`diagnostic_checks(payload)`查询投影，避免为每条规则展开保护台账。`diagnostic_json(payload)`用于显式读取完整原文，`diagnostic_summary(payload)`提供原文摘要。直接使用未经初始化的sqlite3工具只能看到引用与摘要，不能把摘要缺少checks当成已通过。Web只读缓存采用同一解码及数据版本失效机制。

历史迁移先在隔离副本逐字比较诊断原文，再通过显式复制所有表及rowid重建紧凑数据库，验证索引、触发器、外键、完整性和全部原记录。不使用可能改变隐含rowid的VACUUM。正式切换在无写入区间进行，先保全一致备份、验证旧模型逐日评分和原记录，再原子替换、补充真实兼容核验并受控重载。原模型定义、参数、来源门槛和评分记录保持。

## 操作入口

使用项目`.venv`和`scripts/manage_artifacts.py --help`：

```sh
.venv/bin/python scripts/manage_artifacts.py inventory
.venv/bin/python scripts/manage_artifacts.py jobs
.venv/bin/python scripts/manage_artifacts.py plan --spec SPEC.json --out PLAN.json
.venv/bin/python scripts/manage_artifacts.py apply --plan PLAN.json --receipt RECEIPT.json
.venv/bin/python scripts/manage_artifacts.py restore --marker PATH.archived.json
.venv/bin/python scripts/manage_artifacts.py restore --marker PATH.archived.json --to ISOLATED_PATH
.venv/bin/python scripts/manage_artifacts.py restore-tree --manifest BACKUP.tree.json --to NEW_DIRECTORY
.venv/bin/python scripts/manage_artifacts.py snapshot --source SOURCE.sqlite --to NEW.sqlite
```

`SPEC.json`的items逐项提供path、action（discard/archive）、reason、retained（保留证据路径）。计划不会自动把“旧”或“没有文字引用”认定为无价值。`archive`先验证无损对象，写归档标记并登记保留，再释放原文件；restore独占创建目标，拒绝覆盖。直接删除的工作副本不保证逐字节恢复，回执须明确这一点。

2026-10-28首批兄弟`.gz`归档标记由同一restore入口兼容。五份旧QQQ嵌入报告的原哈希及冻结清单未改写；按标记还原即可恢复旧路径，完整旧实验仍应使用自己的冻结代码和合同。

带非空WAL的旧库按数据库、WAL和SHM整组归档，原路径旁使用`.archived-tree.json`指向完整树清单；不单独压缩主文件后丢弃WAL。`restore-tree`只接受新目录，按原字节还原全部成员，并登记容量预算；恢复失败只清理本次创建的部分输出。使用还原目录中的数据库，不覆盖线上库。静态配置研究的`static-allocation`及`static-allocation-full`完整归档同样属于受保护来源，不因位于local-artifacts就认定可回收。

历史大报告与产品快照的冷归档保留全部原字节；摘要、关键曲线、结论与试验台账继续原位保留。调用要求旧明细的冻结脚本前，先按对应标记还原。新的验收默认留必要字段及指纹；必须留完整大响应时使用无损压缩或共同对象库，避免反复落同一份展开JSON。

## 临时Git目录

Git临时目录属于另一条增长链。已观察到应用启动Git的进程关系，但不能据此证明所有残留的创建者。项目生成数据库、测试副本和验证运行时采用忽略规则，任务规格与研究源码继续可见；新产物优先进入被忽略的数据目录。

2026-10-28追加执行授权后，已完成固定清单中440个未完成pack的存量核查和回收：要求索引为空且校验有效、pack尾哈希不完整、文件稳定、无打开句柄、无当前Git进程对候选路径的命令或环境引用；并另查仓库元数据引用。Git进程的环境只在内存中判断候选路径，不保存完整环境。339个有效松散对象约1.18 MiB保持原路径与哈希，未按垃圾删除。复核时无新的未审临时pack。

不部署按年龄盲删器，不改应用设置或停止应用。此次完成的是已核实的存量清理；应用自身的创建/退出回收代码仍是外部边界，不能保证它以后不再生成失败临时文件。未查清的其他外部材料继续保留。证据与恢复索引见`data/local-artifacts/storage-reclaim-20261028/FOLLOWUP.md`。

## 发布时的数据库恢复点

仅更新源码、配置或可重建读索引时，先停止 Web 和 worker，再用仓库入口安装逐文件哈希清单：

```sh
.venv/bin/python scripts/apply_runtime_release.py --db data/runtime.sqlite --manifest MANIFEST.json --backup-dir NEW_RELEASE/source --archive VERIFIED_ARCHIVE_DIR
```

首次接管的归档目录须包含原 snapshot-receipts.json 和每库的 .archived.json。安装器核对当前所有路由及通知库、逐库解压校验哈希，再保存原源码及小型恢复回执。后续发布省略 --archive，复用已登记的检查点。已有托管恢复点时，代码发布自动选择最近一代，显式传入更早的外部归档会被拒绝。回退代码时保留之后的账户和交易，通过同一批真实财务记录验证兼容性，再启动服务。无损归档记录的是原检查点的时间，不能充当当前时刻的数据镜像。发布脚本调用上述入口，旧任务目录中的 backup_only.py 仅供追溯。

新增模型库或发现最近一代遗漏当前库时，在没有其他发布或迁移的时段执行一次在线更新。将回执写入本次任务的新路径。

```sh
.venv/bin/python -B scripts/release_backup.py refresh --db data/runtime.sqlite --receipt NEW_RELEASE/refresh.json
.venv/bin/python -B scripts/release_backup.py code --db data/runtime.sqlite --receipt NEW_RELEASE/reuse.json
```

`refresh` 短暂锁住所有库写入，在每个库实际建立同一时点的读事务后放开写锁，优先复制会阻塞提交的非 WAL 库。回执中的 `taken` 为取样时间，`checked_at` 为检查结束时间。它为本次整组工作副本和压缩对象预留空间，强制逐库还原、检查完整性并核对库清单，成功后按最近两代轮换。写锁冲突、空间不足、库清单变化或验证失败时，原有恢复点保留。第二条命令核对代码发布可复用同一代，`database_files_created` 应为 0。

会改写财务记录、表结构或涉及不兼容迁移时，在停服后、迁移前使用新恢复点：

```sh
.venv/bin/python scripts/release_backup.py migration --db data/runtime.sqlite --receipt NEW_RELEASE/migration-backup.json --exercise
```

此入口独占 worker 锁并锁住整组数据库写入，逐库做 SQLite 一致性备份，临时展开一个数据库，归档后释放。--exercise 会逐一实际还原并检查 SQLite 完整性。专用目录 data/artifact-store/release-checkpoints 保留最近两代成功迁移的完整压缩备份，新一代整组验证完成后才轮换。之前手动保留的生产备份和外部接管的归档继续由各自原清单保护。迁移备份失败时立即清理本次未完成的目录；进程意外退出时，下一次启动会依据专属目录和台账恢复清理。失败或进行中的恢复点不替换已发布的恢复点。需要整库恢复时，按恢复回执的 ledgers 在新的隔离目录还原整组，核对源路径、哈希与迁移时间，再决定生产切换。

整组还原命令为 `.venv/bin/python scripts/release_backup.py restore --db data/runtime.sqlite --receipt RELEASE/database-recovery.json --to NEW_DIRECTORY`，其中 receipt 也可指定迁移备份回执。目标目录必须尚不存在。工具逐库校验还原字节及 SQLite 完整性。

单输出 SQLite 快照先固定源库的已提交版本，在独立文件中运行 SQLite backup、完整性检查和 SHA 校验。同卷交付直接转移这份文件的所有权，生产源库与快照各自独立。一次巡检因此只需为一份镜像加 5 GiB 余量预算。跨卷交付、文件系统不支持独占转移或显式请求多个可写副本时，按实际所需额外文件核算空间。

### 整组恢复后的隔离核验

托管恢复点同时收录现役与历史模型库、通知库、AI评分库和晋升台账。旧恢复点保留原覆盖范围。新增库后用 `refresh` 更新整组，涉及数据库迁移仍须停服并执行 `migration --exercise`。两种验证都会逐库回放并校验晋升规范、报告和审批指纹。

默认 `restore` 按原字节恢复，只读留证。另选新目录并加 `--runnable`，可从同一批归档独立生成离线测试副本。程序核对并改写副本的当前路由、历史路由、质量来源、通知策略和 AI 对比路径，因子登记先校验原有指纹再映射到副本。不得移除或移动 `.restore.json`。该副本用于隔离读写验证，禁止连接正式服务或运行后台任务。旧备份缺失必需路由时，保留原件并停止生成运行副本。


## 历史副本保全

先确认卷上的实际独占空间。APFS 克隆的逻辑长度可能远大于独占空间，回收效果按执行前后磁盘可用空间核对。

- 通过 plan 和 apply 对已离线、已结束的独立数据库执行 `archive-sqlite`。仅接受无日志或空 WAL 的库，将主文件及侧文件一并登记。大库可复用同组完整压缩对象，并保存差异块和各自的完整原文件哈希。清理前逐字节流式复算。保留全部基准和差异对象，使用 `restore-tree --manifest 原路径.archived-tree.json --to 新目录` 独立还原。
- 对历史演练中内容完全相同的普通文件可使用 `share`，在 retained 中指明同名来源。先核对原件指纹、文件属性及使用状态，通过 APFS 创建可独立写入的副本并校验，再原位替换。数据库、符号链接和受保护依赖禁止使用此操作。

## 评分发布备份的空间控制

评分发布入口对 64 MiB 及以上的同卷备份先做完整 SQLite 一致性备份、完整性检查和原文件哈希。支持 APFS 时，用独立写时复制文件复用相同的数据块。以已验证的备份为准，写回不同的块，包括尚在 WAL 中的已提交数据。只有整文件哈希再次相同才交付并释放原临时镜像。回执的 `derivation=verified_cow_image` 表示这一过程已完成。每份备份都能独立打开和恢复，后续改写源库不会修改备份。

增量写入预算为镜像大小的四分之一，最多 256 MiB。卷不支持、预算不足、差异过大或新文件哈希不符时放弃优化，沿用原完整备份。发布前仍按完整镜像、巡检空间和基础余量预检。日常巡检和跨卷备份保持原流程。历史备份、发布凭证和失败现场不按时间自动删除。

## 容量和发布目录

用 `.venv/bin/python scripts/manage_artifacts.py capacity` 查看实际可用字节、已预留容量、巡检需求和大型研究可用预算。加 `--record` 可主动采样。主项目每天按本地日期记录第一次成功登记任务时的卷余量、主库文件大小和并发预留，写入 `data/artifact-store/catalog.sqlite` 的 `capacity_daily`。无任务时无需唤醒机器。`volume_growth_bytes` 为上一个有记录日期的余量减去当前余量，包含同卷其他应用的变化。

扣除并发预留后，低于 50 GB 显示 `watch`，低于 30 GB 显示 `restricted`。主库和产物同卷时，预计写入至少 128 MiB 的研究、静态配置、季度任务、评分验证及发布演练，写完后须剩下至少 30 GB 和足够的巡检空间，取两者较大值。该限制适用于通过 `artifact_jobs.job` 登记的对应任务。巡检沿用镜像和 5 GiB 余量的检查。状态仅在本地显示，不发送通知或自动删文件。

从已安装版本构建新发布目录时，调用 `scripts/manage_runtime.py` 的 `build_release`，传入原版本清单和核准的变更清单。每个文件优先用 APFS 写时复制，不支持时独立复制。逐项检查指纹和文件独立性，再由发布工具校验虚拟环境、业务数据链接和保留证据。历史安装器仅用于取回原发布规则。研究发布入口已接入该构建方法。

已离线的报告可在现有 `plan` 和 `apply` 流程指定 `action=compress`，仍须列出理由和保留证据。适用范围为 `data/local-artifacts` 中独占的 JSON、JSONL、HTML、XML 和 CSV 文件。系统透明压缩保留原路径和原字节。已共享、已压缩、在用或属性不符的文件不替换。无压缩收益时保留原件。数据库组继续按 `archive-sqlite` 处理。

## 巡检快照与恢复

2026-12-16 起默认启用 `WRITE_SECTIONS = True`。新巡检在共享评分历史行的基础上，按内容哈希复用符合条件且至少 64 KiB 的数据段。首次遇到的数据需要完整写入，以后只为变化的内容新增对象。没有可复用数据段时仍可生成 v1 或原始格式。旧快照和已有报告指纹保持不变。

数据库恢复点不包含外部快照文件。备份与搬迁须保留整个 `data/quality-snapshots/`，含 `objects/`。不同报告可以共享同一对象，不能根据单份报告的日期删除对象。需要独立文件时执行 `.venv/bin/python -B scripts/manage_artifacts.py replay-inspection --run-id RUN_ID --to NEW_FILE.json.gz`。导出文件的哈希与报告记录的原存储文件哈希分别核对。

回滚须选择能识别 `inspection-sections-v2` 的版本。已用本次切换前的 `c70d6e074f2e3485` 及其前序 `cf5ca9feea902127` 对真实记录做完整导出比对。回退到只写 v1 的兼容版本时仍需保留新对象。后续发布从当前运行版本构建，已提前制作的候选包要复核写入开关和读取能力。
