# 开发与验证

[返回首页](../README.md) · [日常维护](operations.md) · [术语表](../GLOSSARY.md)

## 从一条评分开始读代码

以一次收盘后的记录为例。先确定应收哪个交易日的数据，再核对供应商、数据用途和收到的时间。核验通过才会保存评分及输入快照。模拟账户随后使用自己的价格和费率更新净值。网页读这些记录，便于追溯当时依据。

| 问题 | 入口 |
| --- | --- |
| 哪些命令会启动服务 | [命令入口](../scripts/run_qqqm.py)和[后台调度](../src/investment_assistant/__main__.py) |
| 新安装怎样得到同一组模型 | [安装与核验](../scripts/setup_local.py)、[安装逻辑](../src/investment_assistant/personal_install.py)、[方法清单](../config/methods/index.json) |
| 如何证明数据在当时可用 | [质量约定](data-quality-contract.md)与[因子库](factor-library.md) |
| 页面怎么把分数、账户和质量放在一起 | [产品读取](../src/investment_assistant/product.py)与[网页入口](../src/investment_assistant/web.py) |
| 如何验证新想法、决定是否采用 | [持续研究](autonomous-research.md)、[共同晋升规范](../research/contracts/score-promotion-v4.md)与[量化评分发布](score-release-workflow.md) |

个人安装直接从项目目录运行。托管服务从已核验的发布目录运行，发布目录是运行副本。代码修改只在源码工作区维护。两者各自保留运行记录，切换版本前都需要核对模型和证据。

## 验证一份干净的源码

在独立克隆中按[首页](../README.md#从自己的第一天开始)安装依赖并初始化。初始化会生成测试所需的本机目录和方法文件。无需填真实凭据。随后执行以下命令。

```sh
.venv/bin/python scripts/setup_local.py upgrade
.venv/bin/python scripts/setup_local.py doctor
.venv/bin/python scripts/check_runtime_bindings.py --db data/runtime.sqlite --all-source-methods
.venv/bin/python scripts/release_research_cycle.py test
.venv/bin/python -m pytest -q
git status --short
```

查看跳过和失败的用例，确认没有生成待提交的个人文件。日历过期可能需要联网核验公开公告。以上检查无法证明实际数据权限、模型调用、真实交易日时点或投递成功。持续运行的验收还要检查后台跨轮次写入、停止与恢复、错误输入阻断和周报实际交付。

## 分享前检查

在自己的仓库设置 GitHub 隐私邮箱。只暂存审阅过的文件，确认配置、报告、账本和设备路径没有混入变更。不分享完整工作目录、凭据文件、数据库、备份或个人研究记录。

```sh
git diff --cached --stat
git diff --cached --check
.venv/bin/python scripts/check_share.py --staged
.venv/bin/python scripts/check_share.py
```

第一种扫描检查待提交文件与作者邮箱。第二种检查整个 Git 索引，包含压缩内容。两种扫描都会拒绝强制加入的忽略文件。规则识别有局限，仍需人工查看变更、配置示例和可能含有个人信息的文字。

## 发布历史与本机保护

本项目的公开历史从经过审阅的源码快照开始。提交者使用统一公开别名 `AlphaNexus` 和自己的 GitHub 隐私邮箱。发布前在完整克隆中执行 `.venv/bin/python scripts/check_publish.py`，程序会核查从根提交到当前版本的每个文件版本、提交说明、作者和提交者。它会拒绝混入其他根历史、未审阅的额外元数据和浅克隆。扫描不会更改你的 Git 配置。

Git 克隆默认不会自动安装钩子。发布维护者需单独核对本机 `.githooks/pre-commit` 和 `.githooks/pre-push` 的安装状态，并在获得授权后登记目标地址和已验收根提交。缺少登记时，推送钩子会拦截发布。正常发布仅允许向指定的 `origin` 更新同名的 `main`，且不能覆盖已有的不同历史。普通用户只需拉取和运行，无需发布许可。

本机钩子可以被绕过。远端工作流是上传后的复核，不能阻止已经发生的曝光。请勿把含旧历史的工作区用作公开发布源，也不要推送备份分支、全部标签或镜像。

**旧提交要另查。** 删除文件或取消跟踪无法抹掉已有提交、分支、标签、派生仓库和下载副本。如果凭据曾泄露，先在对应服务撤销或轮换，再单独安排历史处理。公开前还应从计划发布的来源重新克隆并验证。
