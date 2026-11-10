import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api/client";
import Badge from "../components/Badge";
import LogBox from "../components/LogBox";
import MarkdownView from "../components/MarkdownView";
import QACard from "../components/QACard";
import Stepper from "../components/Stepper";
import { useRunStream } from "../hooks/useRunStream";
import type { RunSummary } from "../types";
import LineageView from "./LineageView";

type Tab = "artifacts" | "lineage" | "report";

export default function RunDetail() {
  const { name = "" } = useParams();
  // react-router 已对路由参数做过一次解码；二次解码仅为容错历史链接，
  // 名字含字面量 % 时 decodeURIComponent 会抛 URIError，回退原值
  let decoded = name;
  try {
    decoded = decodeURIComponent(name);
  } catch {
    /* 保留原值 */
  }

  const current = useRunStream();
  const live = current !== null && current.exists && current.name === decoded ? current : null;

  // 历史（或刷新后无内存会话）：交付物/状态来自 /api/runs 列表
  const [history, setHistory] = useState<RunSummary | null>(null);
  useEffect(() => {
    if (live) return;
    api.listRuns()
      .then((rs) => setHistory(rs.find((r) => r.name === decoded) ?? null))
      .catch(() => setHistory(null));
  }, [decoded, live]);

  const [tab, setTab] = useState<Tab>("artifacts");
  const [selected, setSelected] = useState("");
  const [content, setContent] = useState<string | null>(null);

  const status = live?.status ?? history?.status ?? "idle";
  const artifacts = live?.result?.artifacts ?? history?.artifacts ?? [];

  const open = async (file: string) => {
    setSelected(file);
    setContent(null);
    try {
      setContent(await api.artifact(decoded, file));
    } catch (err) {
      setContent(`文件加载失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  return (
    <div>
      <p><Link to="/">← 返回列表</Link></p>
      <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
        <h2 style={{ margin: 0 }}>{history?.title || decoded}</h2>
        <Badge status={status} />
        {live?.duration_seconds != null && (
          <span style={{ color: "var(--text-dim)" }}>{live.duration_seconds.toFixed(1)}s</span>
        )}
      </div>

      {live && (
        <details style={{ margin: "12px 0" }}>
          <summary>需求原文</summary>
          <div className="card" style={{ marginTop: 8 }}>
            <MarkdownView text={live.requirement} />
          </div>
        </details>
      )}

      {live && !live.result && (
        <div style={{ margin: "16px 0" }}>
          <Stepper idx={live.idx} status={live.status} />
          <LogBox name={decoded} live={live.status === "running"} />
        </div>
      )}

      {live?.status === "waiting_confirm" && live.confirm && <QACard info={live.confirm} />}

      {live?.result && (live.result.errors.length > 0 || live.result.halted) && (
        <div className="banner err" style={{ marginTop: 16 }}>
          {live.result.errors.map((e, i) => (
            <div key={i}>{i + 1}. {e}</div>
          ))}
        </div>
      )}

      {live?.result && live.result.degradations.length > 0 && (
        <div className="banner warn" style={{ marginTop: 12 }}>
          <b>存在降级（交付物完整性低于标准）</b>
          {live.result.degradations.map((d, i) => (
            <div key={i}>{d}</div>
          ))}
        </div>
      )}

      {artifacts.length > 0 && (
        <div style={{ marginTop: 16 }}>
          <div className="tabs">
            <button className={`tab${tab === "artifacts" ? " active" : ""}`} onClick={() => setTab("artifacts")}>
              交付物
            </button>
            <button className={`tab${tab === "lineage" ? " active" : ""}`} onClick={() => setTab("lineage")}>
              血缘图
            </button>
            <button className={`tab${tab === "report" ? " active" : ""}`} onClick={() => setTab("report")}>
              运行报告
            </button>
          </div>
          {tab === "artifacts" && (
            <div style={{ display: "flex", gap: 16, marginTop: 12 }}>
              <ul style={{ minWidth: 260, paddingLeft: 16 }}>
                {artifacts.map((f) => (
                  <li key={f}>
                    <a
                      href="#file"
                      onClick={(e) => {
                        e.preventDefault();
                        void open(f);
                      }}
                      style={{ color: selected === f ? "var(--accent)" : undefined }}
                    >
                      {f}
                    </a>
                  </li>
                ))}
              </ul>
              <pre className="code" style={{ flex: 1 }}>{content ?? "点击左侧文件预览"}</pre>
            </div>
          )}
          {tab === "lineage" && <LineageView name={decoded} />}
          {tab === "report" && live?.result && (
            <div className="card" style={{ marginTop: 12, lineHeight: 1.9 }}>
              {live.result.degradations.length > 0 && (
                <div className="banner warn" style={{ marginBottom: 12 }}>
                  <b>⚠ {live.result.degradations.length} 项降级提示</b>
                  {live.result.degradations.map((d, i) => (
                    <div key={i}>{d}</div>
                  ))}
                </div>
              )}
              <h4 style={{ margin: "8px 0 4px" }}>管道耗时</h4>
              <div>
                全程{" "}
                <span style={{ color: "var(--accent)", fontFamily: "monospace" }}>
                  {live.duration_seconds != null ? `${live.duration_seconds.toFixed(1)}s` : "—"}
                </span>
              </div>
              <h4 style={{ margin: "12px 0 4px" }}>校验摘要</h4>
              <div>
                交付物 <span style={{ color: "var(--accent)", fontFamily: "monospace" }}>{live.result.artifacts.length}</span>{" "}
                个 · 错误{" "}
                <span style={{ color: "var(--accent)", fontFamily: "monospace" }}>{live.result.errors.length}</span>{" "}
                条 · 结果{" "}
                <span style={{ color: "var(--accent)", fontFamily: "monospace" }}>
                  {live.result.success && !live.result.halted ? "成功" : "终止"}
                </span>
              </div>
            </div>
          )}
          {tab === "report" && !live?.result && (
            <div className="card" style={{ marginTop: 12, color: "var(--text-dim)" }}>
              运行报告在管道完成后生成；历史运行暂不支持报告 Tab（只读产物预览见「交付物」）。
            </div>
          )}
        </div>
      )}
    </div>
  );
}
