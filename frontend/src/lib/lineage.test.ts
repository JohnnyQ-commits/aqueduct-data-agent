import { describe, expect, it } from "vitest";
import { lineageToFlow } from "./lineage";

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
    // 同一来源字段只建一个节点
    const fieldNodes = nodes.filter((n) => n.id.startsWith("f:ods.a.uid"));
    expect(fieldNodes).toHaveLength(1);
  });
});
