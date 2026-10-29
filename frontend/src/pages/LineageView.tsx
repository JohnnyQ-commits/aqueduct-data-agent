import { ReactFlow } from "@xyflow/react";
import { useEffect, useState } from "react";
import "@xyflow/react/dist/style.css";
import { api } from "../api/client";
import { lineageToFlow } from "../lib/lineage";

export default function LineageView({ name }: { name: string }) {
  const [flow, setFlow] = useState<ReturnType<typeof lineageToFlow> | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    setError("");
    setFlow(null);
    api
      .lineage(name)
      .then((p) => {
        if (!cancelled) setFlow(lineageToFlow(p));
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [name]);

  if (error) return <p>{error}</p>;
  if (!flow) return <p>血缘解析中…</p>;
  return (
    <div style={{ height: 480, border: "1px solid var(--border)", borderRadius: 8, marginTop: 12 }}>
      <ReactFlow nodes={flow.nodes} edges={flow.edges} fitView proOptions={{ hideAttribution: true }} />
    </div>
  );
}
