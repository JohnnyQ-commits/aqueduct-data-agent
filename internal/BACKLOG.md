# Aqueduct Backlog

> 记录暂不实现但值得关注的功能想法。定期回顾，根据用户反馈调整优先级。

---

## P2 - 等有了外部用户再评估

### skill 独立使用前置声明（依赖闭包说明）

- **来源**: 2026-11-17 对齐 v0.8.0 时的依赖分析——data-developer skill 的命令（`python -m src.aqueduct.tools.*`、`python src/aqueduct/memory/history.py`）引用 repo 内路径，脱离完整仓库单独安装 skill 会全部 ModuleNotFoundError
- **现状**: 无需动作——skill 与脚本同仓库开源，clone 即自足（依赖闭包仅 ~1900 行纯标准库：`tools/` 五件套 + `utils/regex.py` + `memory/history.py`）
- **触发条件**: 第一个用户反馈"想只装 skill、不装整个框架"时，在 SKILL.md frontmatter 下加 3 行前置声明（`pip install aqueduct` 或 clone 后在 repo 内使用）；若决定做独立 skill 包分发，则升级为正式计划（需重新设计脚本路径与打包方式）
- **预估工作量**: 小（声明本身 3 行；独立打包是另一个量级）

### 引导式导览（Guided Tour）

- **来源**: Understand Anything 项目启发（61.9k stars）
- **想法**: 产出报告中附带按依赖顺序的架构 walkthrough，帮新人按正确顺序理解生成物
- **前置条件**: 有用户反馈"不知道怎么开始看产出物"
- **预估工作量**: 中（需要生成导览顺序 + 简化版摘要）

### 角色自适应输出（Role-Adaptive Output）

- **来源**: Understand Anything 项目启发
- **想法**: Report.md 针对不同角色输出不同详细程度
  - 开发：完整 SQL + DDL + 字段级血缘
  - PM：业务指标摘要 + 表数量 + 预计工期
  - 新人：概念解释 + 术语表 + 分步导览
- **前置条件**: 有 3+ 外部用户，且有人反馈"报告太复杂"或"信息不够"
- **预估工作量**: 大（需要设计 3 套模板 + 维护）

---

## 已否决 / 暂不考虑

_（暂无）_

---

## 已提升到正式计划

_（暂无）_

---

> 最后更新: 2026-11-17
