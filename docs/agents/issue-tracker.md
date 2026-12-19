# Issue tracker: Local Markdown

本仓库的任务和规格以 Markdown 文件存放在 `.scratch/`。

## 文件约定

- 每个功能使用一个目录：`.scratch/<feature-slug>/`。
- 规格文件：`.scratch/<feature-slug>/spec.md`。
- 每个任务单独一个文件：`.scratch/<feature-slug>/issues/<NN>-<slug>.md`，从 `01` 编号。
- 在任务顶部用 `Status:` 记录分流状态，取值见 `triage-labels.md`。
- 用 `Execution: open / claimed / blocked / resolved` 单独记录执行进度。
- 用 `Blocked by: NN, NN` 记录前置任务；所有前置任务 resolved 后才可领取。
- 评论和讨论追加到文件末尾的 `## Comments`。
- 完成任务时，记录交付结果、验收证据和未解决事项，再标记 resolved。
- 分流标签和执行状态不授予超出用户授权范围的操作权限。

## Skill 操作对应关系

- “publish to the issue tracker”：在上述目录创建或更新相应文件。
- “fetch the relevant ticket”：读取指定路径的任务；只有编号时，在当前功能目录定位。

## Wayfinder

- 工作地图：`.scratch/<feature-slug>/map.md`。
- 子任务沿用 `issues/<NN>-<slug>.md`，用 `Type: research / prototype / grilling / task` 区分类型。
- 按编号选择 open、前置任务全部 resolved 的任务。
- 开始工作前设为 claimed；遇到阻塞时记录原因并设为 blocked。
- 解决后追加 `## Answer`，设为 resolved，并在地图中追加结论摘要和任务链接。
- Wayfinder 的领取和完成状态写入 Execution；Status 保留为分流状态。
