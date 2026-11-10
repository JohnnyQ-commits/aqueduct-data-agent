import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import Badge from "../components/Badge";
import type { RunSummary } from "../types";

export default function RunList() {
  const [runs, setRuns] = useState<RunSummary[] | null>(null);

  useEffect(() => {
    api.listRuns().then(setRuns).catch(() => setRuns([]));
  }, []);

  return (
    <div>
      <h2>运行记录</h2>
      {runs === null ? (
        <p>加载中…</p>
      ) : runs.length === 0 ? (
        <div className="card">还没有运行记录——点左侧「＋ 新建运行」提交第一份需求文档。</div>
      ) : (
        <table style={{ width: "100%", borderCollapse: "collapse" }}>
          <thead>
            <tr style={{ textAlign: "left", color: "var(--text-dim)" }}>
              <th style={{ padding: 8 }}>需求名</th><th>状态</th>
              <th>时间</th><th>交付物</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.name} style={{ borderTop: "1px solid var(--border)" }}>
                <td style={{ padding: 8 }}>
                  <Link
                    to={`/run/${encodeURIComponent(r.name)}`}
                    style={{ color: "var(--accent)", fontWeight: 600 }}
                  >
                    {r.title || r.name}
                  </Link>
                  {r.digest && (
                    <div style={{ color: "var(--text-dim)", fontSize: 12, maxWidth: 420,
                      whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                      {r.digest}
                    </div>
                  )}
                </td>
                <td><Badge status={r.status} /></td>
                <td style={{ color: "var(--text-dim)" }}>{new Date(r.created_at).toLocaleString()}</td>
                <td style={{ color: "var(--text-dim)" }}>{r.artifact_count} 个交付物</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p style={{ color: "var(--text-dim)", fontSize: 12 }}>
        单会话约束：同时只能有一个运行中任务。
      </p>
    </div>
  );
}
