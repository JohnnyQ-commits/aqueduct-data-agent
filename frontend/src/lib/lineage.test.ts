import { describe, expect, it } from "vitest";
import { lineageToFlow } from "./lineage";

const NODE_H = 40;

function overlaps(a: [number, number], b: [number, number]) {
  return a[0] < b[1] && b[0] < a[1];
}

describe("lineageToFlow", () => {
  it("builds nodes and edges from payload", () => {
    const { nodes, edges } = lineageToFlow({
      target_table: "dw.t",
      source_tables: ["ods.a", "ods.b"],
      field_lineage: [
        { target_field: "uid", sources: [{ table: "ods.a", field: "uid" }] },
      ],
    });
    // 表级节点 3 个（2 来源 + 1 目标）+ 字段级节点 2 个（来源字段 + 目标字段）
    expect(nodes).toHaveLength(5);
    expect(edges.filter((e) => e.data?.level === "table")).toHaveLength(2);
    expect(edges.filter((e) => e.data?.level === "field")).toHaveLength(1);
    expect(nodes.every((n) => n.position.x >= 0 && n.position.y >= 0)).toBe(true);
    // 左列节点（来源表 + 来源字段）y 区间两两不相交
    const ys = nodes.filter((n) => n.position.x === 0).map((n) => n.position.y);
    const ivs = ys.map((y) => [y, y + NODE_H] as [number, number]);
    for (let i = 0; i < ivs.length; i++) {
      for (let j = i + 1; j < ivs.length; j++) {
        expect(overlaps(ivs[i]!, ivs[j]!), `left-column nodes #${i}/#${j} overlap`).toBe(false);
      }
    }
  });

  it("handles empty field lineage (table-level only)", () => {
    const { nodes } = lineageToFlow({
      target_table: "dw.t",
      source_tables: ["ods.a"],
      field_lineage: [],
    });
    expect(nodes).toHaveLength(2);
  });

  it("deduplicates repeated source field nodes", () => {
    const { nodes } = lineageToFlow({
      target_table: "dw.t",
      source_tables: ["ods.a"],
      field_lineage: [
        { target_field: "f1", sources: [{ table: "ods.a", field: "uid" }] },
        { target_field: "f2", sources: [{ table: "ods.a", field: "uid" }] },
      ],
    });
    // 同一来源字段只建一个节点（完整 id 断言）
    const fieldNodes = nodes.filter((n) => n.id === "f:ods.a.uid");
    expect(fieldNodes).toHaveLength(1);
  });

  it("spreads multiple sources of one target field onto distinct rows", () => {
    const { nodes } = lineageToFlow({
      target_table: "dw.t",
      source_tables: ["ods.a"],
      field_lineage: [
        {
          target_field: "f1",
          sources: [
            { table: "ods.a", field: "u1" },
            { table: "ods.a", field: "u2" },
          ],
        },
      ],
    });
    const ys = nodes
      .filter((n) => n.id === "f:ods.a.u1" || n.id === "f:ods.a.u2")
      .map((n) => n.position.y);
    expect(ys).toHaveLength(2);
    expect(new Set(ys).size).toBe(2);
  });
});
