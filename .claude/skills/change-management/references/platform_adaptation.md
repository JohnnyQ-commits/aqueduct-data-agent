# 平台通道适配映射 —— change-management Phase 5 线上执行手册（默认平台：BDP）

> 记录时间：2026-09-10
> 来源：CR-005 实战（需求 741 三表新增出仓/时效内派送指标，2026-09-08~09-10）
> 适用：变更 SQL 审查通过后，在平台完成表结构变更、任务更新、测试发布与回归验证
> 与 data-developer 的 [platform_adaptation.md](../../data-developer/references/platform_adaptation.md) 同规范：skill 正文通道无关，平台专有内容集中本文件——接新平台只改本文件
> 工具依赖：bdp-cli（登录/IDE/离线任务/数据地图），详见 bdp-plugins skill 手册

---

## 执行总流程（顺序不可乱）

```
1. ALTER TABLE 加字段（IDE, hive 引擎）
2. 定位线上任务（data-map code 按表名反查）
3. 拉取任务代码 → 本地打补丁（锚点替换+断言）
4. dry-run 校验 → 提交新版本
5. 测试运行（卡点强制）→ publish 发布
6. 回归验证（7 项清单）→ 归档
```

## 1. ALTER TABLE（一次性）

```bash
bdp-cli ide execute-sql --clusterId 1 --engineName hive \
  --statement "alter table <db>.<ads_table> add columns (<col> <type> comment '<中文>[CR-NNN]', ...) cascade" \
  --risk high --block false
```

- **必须带 `CASCADE`**（IDE skill 强制校验），同步历史分区元数据
- 历史分区新列为 NULL 属正常，不回刷
- **⚠️ 铁律：ALTER 与线上任务新 SQL 必须同窗口发布** — 表扩列后旧任务 SQL 的 INSERT 列数不匹配，下次调度直接编译失败
- 用 presto 查新列验证生效（能查到即成功，hive 状态有滞后）

## 2. 定位线上任务

```bash
# 任务名搜不到时，按代码内容反查（首选）
bdp-cli data-map code --keywords <产出表名>
```

- 注意三种形态：**单任务**（全链路 SQL）、**工作流**（flowId + 节点，TMP 与 ADS 拆分）、一次性刷数任务（勿混淆）
- `task-detail --taskId <id>` 确认：任务类型、调度周期、当前版本、脚本行数

## 3. 拉代码 + 本地打补丁

```bash
# 全量拉取（大结果自动落盘），落到本地临时文件
bdp-cli offline-task-operate task-detail --taskId <id> --taskType SPARK \
  | sed -n '/^脚本内容/,/^任务参数设置/p' | sed '1d;$d' > .tmp/task_vNNN.sql
```

补丁规范（本地 Python/sed，禁止手工盲改）：
- **锚点替换 + count 断言**：每个替换点 `assert s.count(old)==1`，防错位/漏改
- 结构校验：drop/create/insert 计数、末尾字段顺序、无残留宏
- 拼写修正类变更必须查全链路：别名定义 → 中间引用 → INSERT 引用 → DDL（改不全 = 调度报列不存在）

## 4. 提交任务新版本

```bash
# 独立任务
bdp-cli offline-task-operate edit-script-task --taskId <id> --taskType SPARK \
  --sql-files <绝对路径> --version-description "[CR-NNN] <改动摘要>" \
  --dry-run true   # 先校验（含 SQL 语法检查），再去掉正式提交

# 工作流节点（edit-script-task 会被拒，必须走 flow 入口）
bdp-cli offline-task-operate edit-flow-task --taskId <flowId> \
  --targetNodeTaskId <节点taskId> --scriptNodeContentUpdate-sql-files <绝对路径> \
  --version-description "[CR-NNN] <改动摘要>"
```

- dry-run 会报 `belongsToFlow` 提示是否需要走 edit-flow-task
- 提交成功自动生成新版本（Vxxx+1），`isPublishedRebase: true` 表示基于已发布版 rebase
- 变更字段一律**表末尾追加**（Hive INSERT 按位置匹配列序）

## 5. 测试运行 → 发布

```bash
# 测试运行（卡点强制要求；先 task-version-list 确认版本号）
bdp-cli offline-task-operate task-test-run --taskId <id> --taskVersion Vxxx --isConfirmedToRun
bdp-cli offline-task-operate job-detail --jobId <jobId>   # 轮询状态

# 发布（内嵌卡点检测：规范+稳定性）
bdp-cli offline-task-operate publish --taskId <id> --applyReason "[CR-NNN] <原因>"
```

关键认知：
- **测试运行 = 变相重刷当日分区**（调度变量解析到同一个 T-1），可当等价数据验证，但操作前要知情
- 工作流的测试实例用 `data-map job-instance --flowId <flowId>` 查节点状态
- 首次 publish 可能被稳定性卡点拦截（未测试执行）→ 正确路径是测试运行后重新 publish，不建议用豁免（每月 3 次限额，有通报风险）
- 测试通过后 publish 会重跑卡点，全部 PASS 才生效

## 6. 回归验证（7 项清单，全过才算闭环）

| # | 验证项 | 判定 |
|---|--------|------|
| 1 | 行数 = 主键数 | `count(*) = count(distinct emp_code)`，防膨胀 |
| 2 | 行数 = 变更前 | 无丢数 |
| 3 | 新字段非空率 | nvl 置 0 设计下应为 100% |
| 4 | 正值人数 = 覆盖率实测值 | 与 Phase 1 数据源验证数字吻合 |
| 5 | 均值/汇总量级 | 与全网口径一致（如平均比率 ~93%） |
| 6 | 交叉对账 | ADS 新字段 sum = 新 TMP 聚合表 sum，逐项相等 |
| 7 | 越界样本 | ratio>1 计数（跨天出仓场景可少量存在，须知情） |

抽样明细供业务方对账源头报表（如丰景台）。

## 7. 归档（Phase 6）

- Phase5-执行记录.md：时间线 + jobId/版本号/publishId 全留痕
- 交付总报告变更记录表 + 字段数更新
- 知识沉淀（业务规则章节）+ 领域模型 JSON（若影响业务口径）
- 知识库笔记（Obsidian，头部加记录时间）

## 常见坑速查

| 坑 | 对策 |
|----|------|
| 镜像表切换（如 dws→dws_o） | 先逐项对账（行数/工号/指标 sum）确认双写一致，切换后已落分区无需重跑 |
| Windows `--statement-file` 报错 | CLI 校验 `/` 开头，Windows 一律 `--statement "$(cat 文件)"` 内联 |
| hive 引擎结果取不回 | 状态看 `sql-execution-history-list`（SUCCESS=编译通过）；数据验证用 presto 非阻塞模式 |
| 并发提交 execute-sql | 互相触发轮询 bug，必须串行 |
| 多周期表同步 | 日/周/月口径差异（当天/周一~T-1/月初~T-1 累计），比率一律累计总量之比 |
| 任务 SQL 搜不到 | 按产出表名 `data-map code --keywords` 反查，勿按任务名猜 |
