import type { Edge, Node } from "@xyflow/react";
import type { LineagePayload } from "../types";

const COL_W = 280;
const ROW_H = 48;

/** 表级 + 字段级两层布局：左列=来源表/字段，右列=目标表/目标字段。 */
export function lineageToFlow(p: LineagePayload): { nodes: Node[]; edges: Edge[] } {
  const nodes: Node[] = [];
  const edges: Edge[] = [];
  const targetId = `t:${p.target_table}`;

  nodes.push({
    id: targetId,
    data: { label: p.target_table, level: "table" },
    position: { x: COL_W * 2, y: 0 },
  });

  p.source_tables.forEach((src, i) => {
    const id = `t:${src}`;
    nodes.push({ id, data: { label: src, level: "table" }, position: { x: 0, y: i * ROW_H * 2 } });
    edges.push({
      id: `${id}->${targetId}`,
      source: id,
      target: targetId,
      data: { level: "table" },
      animated: true,
    });
  });

  // 字段带起始 y 从来源表数量推导，保证与表级行不相交
  const FIELD_Y0 = Math.max(120, p.source_tables.length * ROW_H * 2 + 24);
  // 每个目标字段占 sources.length 行（至少 1 行），来源字段逐行下移不叠同一坐标
  let fy = FIELD_Y0;
  p.field_lineage.forEach((f) => {
    const tid = `f:${p.target_table}.${f.target_field}`;
    nodes.push({
      id: tid,
      data: { label: `${p.target_table}.${f.target_field}`, level: "field" },
      position: { x: COL_W * 2, y: fy },
    });
    f.sources.forEach((s, si) => {
      const sid = `f:${s.table}.${s.field}`;
      if (!nodes.some((n) => n.id === sid)) {
        nodes.push({
          id: sid,
          data: { label: `${s.table}.${s.field}`, level: "field" },
          position: { x: 0, y: fy + si * ROW_H },
        });
      }
      edges.push({ id: `${sid}->${tid}`, source: sid, target: tid, data: { level: "field" } });
    });
    fy += Math.max(1, f.sources.length) * ROW_H;
  });

  return { nodes, edges };
}
