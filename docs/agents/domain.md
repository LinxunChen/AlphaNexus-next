# Domain Docs

本仓库采用 single-context 布局：
- 根目录 `GLOSSARY.md`：领域术语及其定义。
- `docs/adr/`：架构决策记录。

## 阅读规则

探索代码前，读取已有 GLOSSARY.md 和与当前工作相关的 ADR。
文件尚不存在时直接继续；领域术语或决策明确后，由 domain-modeling 按需建立。

## 使用规则

- 任务、设计、代码和测试中的领域概念沿用词汇表定义。
- 新概念先核对已有术语；确有缺口时记录，供 domain-modeling 处理。
- 方案与现有 ADR 冲突时，明确指出对应 ADR 和重新讨论的理由。
