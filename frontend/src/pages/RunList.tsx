import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import Badge from "../components/Badge";
import { microProgress } from "../lib/checklist";
import type { RunSummary } from "../types";

/** 耗时格式：6m42s / 38s / —。 */
function fmtDuration(sec: number | null | undefined): string {
  if (sec == null) return "—";
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  if (m === 0) return `${s}s`;
  return `${m}m${String(s).padStart(2, "0")}s`;
}

function fmtTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

export default function RunList() {
  const [runs, setRuns] = useState<RunSummary[] | null>(null);

  useEffect(() => {
    api.listRuns().then(setRuns).catch(() => setRuns([]));
  }, []);

  return (
    <div>
      <div className="list-head">
        <h2>运行记录</h2>
        <span className="sub">每次需求开发 = 一条运行记录，点击查看详情</span>
      </div>
      {runs === null ? (
        <p>加载中…</p>
      ) : runs.length === 0 ? (
        <div className="panel" style={{ padding: 24, color: "var(--text-dim)" }}>
          还没有运行记录——点左侧「＋ 新建运行」提交第一份需求文档。
        </div>
      ) : (
        <div className="panel">
          <div className="run-list">
            {runs.map((r) => (
              <Link key={r.name} to={`/run/${encodeURIComponent(r.name)}`} className="run-row">
                <div style={{ minWidth: 0 }}>
                  <div className="rname">{r.title || r.name}</div>
                  {r.digest && <div className="rreq">{r.digest}</div>}
                </div>
                <div><Badge status={r.status} /></div>
                <div className="dots" title={`进度 ${microProgress(r.artifacts, r.status)}/7`}>
                  {Array.from({ length: 7 }).map((_, i) => (
                    <span
                      key={i}
                      className={`dot${i < microProgress(r.artifacts, r.status) ? " on" : ""}`}
                    />
                  ))}
                </div>
                <div className="rmeta">{fmtTime(r.created_at)}</div>
                <div className="rmeta">{fmtDuration(r.duration_seconds)}</div>
                <div className="rmeta">
                  <span className="dots" title={`进度 ${microProgress(r.artifacts ?? [], r.status)}/7`}>
                    {Array.from({ length: 7 }).map((_, i) => (
                      <span key={i} className={`dot${i < microProgress(r.artifacts ?? [], r.status) ? " on" : ""}`} />
                    ))}
                  </span>
                  <span style={{ marginLeft: 8 }}>{r.artifact_count} 个交付物</span>
                </div>
                <div className="rarrow">›</div>
              </Link>
            ))}
          </div>
          <div className="list-footer">
            <span>ⓘ 同时只能有一个运行中的任务（单会话引擎）</span>
            <span style={{ marginLeft: "auto" }}>历史记录来自 output/ 目录，无需额外配置</span>
          </div>
        </div>
      )}
    </div>
  );
}
