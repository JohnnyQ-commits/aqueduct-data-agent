import { ReactFlow } from "@xyflow/react";
import { useEffect, useState } from "react";
import "@xyflow/react/dist/style.css";
import { api } from "../api/client";
import { lineageToFlow, lineageToTableFlow } from "../lib/lineage";

/** 表级节点（原型 .lineage-node 形态）：表名 + 字段列表。 */
function LineageNode({ data }: { data: { kind: string; name: string; fields: string[] } }) {
  const cls = `lineage-node ${data.kind}`;
  const shown = data.fields.slice(0, 8);
  return (
    <div className={cls}>
      <div className="tbl">{data.name}</div>
      {shown.length > 0 && (
        <div className="fields">
          {shown.join(" · ")}
          {data.fields.length > shown.length ? ` … +${data.fields.length - shown.length}` : ""}
        </div>
      )}
    </div>
  );
}

const nodeTypes = { lineage: LineageNode };

type Level = "table" | "field";

export default function LineageView({ name }: { name: string }) {
  const [payload, setPayload] = useState<Awaited<ReturnType<typeof api.lineage>> | null>(null);
  const [error, setError] = useState("");
  const [level, setLevel] = useState<Level>("table");

  useEffect(() => {
    let cancelled = false;
    setError("");
    setPayload(null);
    api
      .lineage(name)
      .then((p) => {
        if (!cancelled) setPayload(p);
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [name]);

  if (error) return <p>{error}</p>;
  if (!payload) return <p>血缘解析中…</p>;

  const flow = level === "table" ? lineageToTableFlow(payload) : lineageToFlow(payload);
  return (
    <div style={{ position: "relative", height: 480, borderTop: "1px solid var(--border)" }}>
      <div style={{ position: "absolute", top: 10, right: 12, zIndex: 4, display: "flex", gap: 6 }}>
        {(["table", "field"] as const).map((lv) => (
          <button
            key={lv}
            className={`lvl-btn${level === lv ? " active" : ""}`}
            onClick={() => setLevel(lv)}
          >
            {lv === "table" ? "表级" : "字段级"}
          </button>
        ))}
      </div>
      <ReactFlow
        nodes={flow.nodes}
        edges={flow.edges}
        nodeTypes={nodeTypes}
        fitView
        proOptions={{ hideAttribution: true }}
      />
    </div>
  );
}
