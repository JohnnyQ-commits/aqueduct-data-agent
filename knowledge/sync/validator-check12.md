# ValidatorTool 同步：检查 12「同表重复扫描性能预警」

> 来源：E:\aqueduct（内部主仓库）2026-10-16，月结客户效益需求 V1.3 实录驱动
> 状态：本文档为可直接照抄的精确补丁，主仓库已落地并经 82 项测试验证

## 1. 背景

内部月结客户效益需求实录：同一 SQL 里同表被重复扫描多次无感知——

- 表B：b1/b2 两个子查询各自内嵌 sc 客户圈定子查询，waybill 大表扫 **5 次**
- 表A：l1/l2 两个 ITP 子查询仅 item_name_2 过滤不同，430 亿行扫 **2 次**（上线后才发现）

静态分析可以完全覆盖：统计 `from/join` 引用的库.表次数，≥2 次输出 WARN，
按场景提示合并手段。写 SQL 后跑 `aqueduct validate` 即报，无需等上线。

## 2. 补丁一：validator.py 正则常量

在 `_RE_DROP_TABLE_DB = ...` 行之后追加：

```python
# 同表重复扫描检测：from/join 引用的库.表（性能预警，月结客户效益 V1.3 实录驱动）
_RE_TABLE_REF = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][\w]*)\.([a-zA-Z_][\w]*)", re.IGNORECASE)
```

## 3. 补丁二：validator.py 新增检查方法

在 `def run(self)` 之前插入：

```python
    def check_repeated_table_scans(self) -> None:
        """检查 12: 同表重复扫描性能预警（WARN，建议性不阻断）。

        静态统计 from/join 的库.表引用次数（跳过注释与字符串字面量），
        同一表 >=2 次输出 WARN，按场景给出合并手段：同过滤同粒度 →
        lateral view stack / grouping sets 合并单次扫描；仅聚合口径不同 →
        一次扫描 + case 拆列；跨语句复用 → TMP 物化。join 键不同或语义
        务必分开时属合理引用，可忽略。
        """
        refs: dict[str, list[int]] = {}
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            stripped = _strip_literals_and_comments(line)
            for m in _RE_TABLE_REF.finditer(stripped):
                full = f"{m.group(1)}.{m.group(2)}".lower()
                refs.setdefault(full, []).append(i)
        for full in sorted(refs):
            lines_ = refs[full]
            if len(lines_) < 2:
                continue
            loc = ",".join(str(x) for x in lines_[:6])
            if len(lines_) > 6:
                loc += "..."
            self._log(
                "WARN",
                f"表 {full} 被引用 {len(lines_)} 次（行 {loc}）——同过滤同粒度建议 "
                f"lateral view stack/grouping sets 合并单次扫描,仅聚合口径不同建议一次扫描+case 拆列,"
                f"跨语句复用建议 TMP 物化;join 键不同或语义务必分开则属合理引用可忽略",
                lines_[0],
            )
```

## 4. 补丁三：run() 注册

```python
        self.check_cross_join()
        self.check_tmp_database()
        self.check_repeated_table_scans()   # ← 新增行
```

## 5. 补丁四：docstring（可选，保持文档一致）

- 模块 docstring：「提供 7 项 SQL 规范性检查」→「提供 12 项 SQL 规范性与性能检查（规范 11 项 + 同表重复扫描性能预警）」
  （若本地版本检查数不同，按实际数改写）
- 类 docstring 检查项清单追加：`12. 同表重复扫描性能预警 (>=2 次 WARN, 建议性)`

## 6. 补丁五：tests/test_validator.py 追加测试类（8 用例）

在测试文件末尾追加（依赖文件顶部的 `Validator` 导入，无其他依赖）：

```python
class TestCheckRepeatedTableScans:
    """检查 12: 同表重复扫描性能预警（性能，实录驱动）。"""

    def _warns(self, sql: str):
        report = Validator("", content=sql).run()
        return [i for i in report["issues"] if "被引用" in i["message"]]

    def test_repeated_scan_warned(self):
        sql = (
            "insert overwrite table dw_demo.t partition (inc_day = '1')\n"
            "select a.x from dw_demo.dwd_order_di a\n"
            "left join (select k from dw_demo.dwd_order_di where inc_day = '1') b\n"
            "on a.k = b.k"
        )
        warns = self._warns(sql)
        assert len(warns) == 1
        assert "dw_demo.dwd_order_di" in warns[0]["message"]
        assert "2 次" in warns[0]["message"]
        assert warns[0]["level"] == "WARN"

    def test_single_scan_ok(self):
        sql = "select a.x from dw_demo.dwd_order_di a where inc_day = '1'"
        assert self._warns(sql) == []

    def test_join_and_from_same_table_counted(self):
        sql = (
            "select a.x from dw_demo.dwd_order_di a\n"
            "inner join dw_demo.dwd_user_di u on a.k = u.k\n"
            "left join dw_demo.dwd_order_di b on a.k2 = b.k2\n"
            "left join (select k from dw_demo.dwd_order_di where inc_day = '1') c\n"
            "on a.k3 = c.k3"
        )
        warns = self._warns(sql)
        assert len(warns) == 1
        assert "3 次" in warns[0]["message"]

    def test_comments_not_counted(self):
        sql = (
            "-- 排查点: 参考 dw_demo.dwd_order_di 的历史口径\n"
            "select a.x from dw_demo.dwd_order_di a where inc_day = '1'"
        )
        assert self._warns(sql) == []

    def test_string_literal_not_counted(self):
        sql = (
            "insert overwrite table dw_demo.t partition (inc_day = '1')\n"
            "select 'dw_demo.dwd_order_di' as src, x from dw_demo.dwd_user_di u"
        )
        assert self._warns(sql) == []

    def test_warning_carries_merge_advice(self):
        sql = (
            "select a.x from dw_demo.dwd_order_di a\n"
            "left join (select k from dw_demo.dwd_order_di where inc_day = '1') b\n"
            "on a.k = b.k"
        )
        msgs = [w["message"] for w in self._warns(sql)]
        assert any("stack" in m and "TMP 物化" in m for m in msgs)

    def test_insert_target_not_counted(self):
        sql = (
            "insert overwrite table dw_demo.t partition (inc_day = '1')\n"
            "select x from dw_demo.dwd_user_di u"
        )
        # 目标表 dw_demo.t 未被 from/join 引用，不告警
        assert self._warns(sql) == []

    def test_run_integrates_check(self):
        sql = (
            "insert overwrite table dw_demo.t partition (inc_day = '1')\n"
            "select a.x from dw_demo.dwd_order_di a\n"
            "left join (select k from dw_demo.dwd_order_di where inc_day = '1') b\n"
            "on a.k = b.k"
        )
        report = Validator("", content=sql).run()
        assert any("被引用" in i["message"] for i in report["issues"])
```

## 7. 验证

```bash
python -m pytest tests/test_validator.py -q
# 预期：全部通过（新增 8 例）
```

对既有交付 SQL 抽验效果（WARN 示例）：

```text
WARN: 表 dwd.dwd_waybill_info_dtl_di 被引用 5 次（行 143,152,172,181,201）
      ——同过滤同粒度建议 lateral view stack/grouping sets 合并单次扫描...
```

## 8. 已知边界

- WARN 是建议性不阻断：join 键不同（如员工底表按收/派工号各 join 一次）、
  语义务必分开的场景属合理引用，检查文案已明示可忽略
- 本规则只做静态引用计数，不做行数量级估算（无表元数据）；大表量级
  靠人工 + 平台成本看板
- 内部主仓库同期还落了：表A ITP 两子查询合并单扫（case 拆两列）、表B
  b1/b2 stack 合并，均为该 WARN 的实际修复案例，可作重构参考
