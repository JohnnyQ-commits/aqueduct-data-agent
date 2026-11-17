# 平台通道适配映射 —— skill 层能力表（默认平台：BDP）

> 本文件是 skill 正文的平台专有内容承载点：skill 正文（SKILL.md / workflow.md /
> verification_checklist.md）保持**通道无关**，执行通道、专有工具、平台坑与本表对接。
> 与代码层 `src/aqueduct/platform/`（PlatformAdapter 六动词协议 + bdp_manifest.json
> capability→transport 清单）同构——**接新平台只改映射文件与 manifest，skill 正文零改动**。

## 一、六动词 ↔ BDP 通道映射

| 动词 | 用途 | BDP 通道 | 说明 |
|------|------|----------|------|
| `table_metadata` | 查表结构/分区/血缘元数据 | 资产 MCP（skill allowed-tools 实例名 `dp-asset-mcp`；代码层 manifest 键名 `bdp-asset-mcp`——同一通道两种配置口径，命名待统一） | 插件模式直接调 MCP 工具，勿写脚本绕路 |
| `sql_execute` | 提交 SQL 并取回结果 | cookie-HTTP 适配器（external-controller；`select 1` 走 health_check，试跑/DQC 实测同通道） | 人工通道 = 平台查询 IDE（单语句限制，见验证坑清单） |
| `dqc_execute` | 执行 DQC 用例 | 同 `sql_execute` | 用例调度接入见第三节 |
| `lineage` | 查血缘 | **未接**（不声明能力） | 管道内血缘由 SQL 解析本地生成 |
| `task_ops` | 任务部署运维 | **未接**（不声明能力） | — |
| `artifact_search` | 检索历史交付物 | **未接**（不声明能力） | — |

能力探测与 L0~L2 降级判据见 data-developer skill《数据验证 Checklist》**第〇节**——先探测通道，再定门禁强度。

## 二、V8 编译验证命令示例（BDP）

宏用字面值替换后，对新增/改动的 SQL 段先编译一遍（只验证编译通过，不要求出结果）：

```bash
bdp-cli ide execute-sql --statement "<SQL，宏已替换为字面值>" --engineName hive --block false
```

其他平台用等价通道（spark-submit 干跑、`EXPLAIN`、CI 语法门禁均可）；L0 无任何通道时降级为静态自检（见 Checklist V8 节）。

**平台坑（BDP 实测沉淀，完整清单见 Checklist 第三节）**：
- bash 双引号传参时 SQL 的 `$[0]` 被算术展开——含 `$` 的 SQL 一律写文件 + `--statement "$(cat 文件)"`
- `bdp-cli` 每次调用有 2-3 分钟启动税，且取结果通道不稳——管道执行走 cookie-HTTP 适配器，bdp-cli 只作登录态获取（`bdp-cli login` → `scripts/sync_bdp_session.py`）与人工抽查

## 三、DQC 用例上线后调度（BDP）

交付时提醒：将 DQC 用例接入**平台数据质量模块的调度**。未接入调度的用例只是文档，不构成持续监控。

## 四、下游链路警告（BDP）

哑替换版临时表数据**不可导入生产下游（如 Doris 正式表）**——哑替换字段为空，会污染线上；仅供结构/新字段验证。


---

### 11.5 环境适配与公共层建议（BDP 平台实践，2026-11-11）

**C 是事实默认，但不是被逼的**——多语句限制有多条 workaround，C 胜出的真正原因是契合"分段编译、分段验证、分段排查"的运维纪律。

**多语句 workaround（按场景选）**：

| 场景 | 路径 |
|---|---|
| 开发期 | 多语句 + tmp_ 表分段测试：每段逻辑单独建 tmp 验证通过后再合并 |
| 发布期（三选一） | ① 人工合并为单条 INSERT；② 拆成多个任务用调度依赖串接；③ 建 FLOW 工作流把多个节点串接 |

**公共层建议（检测到跨任务复用时的主动动作）**：

- 判定：候选逻辑与**既有任务重复加工**——用 `knowledge/domains/task_registry/domain.json` 查引用频率与命中任务（如人员快照被 11 个任务各自加工）
- 动作：在 Phase 2 关键决策点清单中**主动建议"起公共层任务"**，附引用频率、口径差异度数据；由用户决策——**不擅自新建，也不沉默不提**
- 层定位：公共层只做清洗与轻聚合（抽象"事实"），业务口径留在下游 ADS（不抽象"指标"）
- 已立项实例：人员任务重构 dw_emp_daily_snapshot_di（11 个任务各自加工人员快照的抽升，2026-11 规划，见知识库《人员任务重构-DW公共层抽升规划》）

## 12. 结构与可读性规范（资深手写风格）

> 核心: 机器生成的 SQL 追求"一次算对", 资深手写追求"半年后自己能看懂、业务方敢签字、出问题 10 分钟能定位"。
> 来源: 2026-09 盘点需求 CR-001~003 多轮业务方代码评审实录沉淀。
