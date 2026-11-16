import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api/client";
import { buildChecklist } from "../lib/checklist";
import Badge from "../components/Badge";
import LogBox from "../components/LogBox";
import MarkdownView from "../components/MarkdownView";
import QACard from "../components/QACard";
import Stepper from "../components/Stepper";
import { useRunStream } from "../hooks/useRunStream";
import { statusLabel } from "../lib/status";
import type { RunSummary } from "../types";
import LineageView from "./LineageView";

type Tab = "artifacts" | "lineage" | "report";

/** 主题观察：body.light 切换时递增 key，强制 md 视图重渲染（mermaid 按主题重画）。 */
function useThemeKey() {
  const [key, setKey] = useState(0);
  useEffect(() => {
    const ob = new MutationObserver(() => setKey((k) => k + 1));
    ob.observe(document.body, { attributes: true, attributeFilter: ["class"] });
    return () => ob.disconnect();
  }, []);
  return key;
}

function fmtDuration(sec: number | null | undefined): string {
  if (sec == null) return "—";
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return m === 0 ? `${s}s` : `${m}m${String(s).padStart(2, "0")}s`;
}

/** 历史运行：按已落盘 Phase 产物推断当前阶段（失败运行也要有进度形态）。 */
function phaseIdxFromArtifacts(arts: string[], status: string): number {
  if (status === "completed" || status === "done") return 7;
  for (let n = 6; n >= 1; n--) {
    if (arts.some((f) => f.startsWith(`Phase${n}-`))) return Math.min(n + 1, 7);
  }
  return 1;
}

/** 日志 phase=N → 步骤条格子序号（4.5 审查 → 5，5 DQC → 6，6 报告 → 7）。 */
function toStepperDurations(pd: Record<string, number> | undefined): Record<number, number> {
  const map: Record<string, number> = { "1": 1, "2": 2, "3": 3, "4": 4, "4.5": 5, "5": 6, "6": 7 };
  const out: Record<number, number> = {};
  for (const [k, v] of Object.entries(pd ?? {})) {
    if (map[k] != null) out[map[k]] = v;
  }
  return out;
}

/** 管道状态文案（原型 panel-title 右侧）。 */
function pipeStateText(status: string, sec: number | null | undefined): string {
  if (status === "waiting_confirm") return "⏸ 已暂停 · 等待你的回答";
  if (status === "running") return "▶ 运行中";
  if (status === "failed") return "❌ 失败";
  if (status === "halted") return "⏹ 已停止";
  if (status === "completed" || status === "done") return `✅ 完成 · ${fmtDuration(sec)}`;
  return "";
}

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
    let cancelled = false;
    const tick = () =>
      api
        .listRuns()
        .then((rs) => {
          if (cancelled) return;
          const found = rs.find((r) => r.name === decoded);
          if (found) setHistory(found);
        })
        .catch(() => {});
    void tick();
    // 运行中产物边跑边写：3s 刷新一次列表，checklist 的「验证产物」证据
    // 才能随阶段推进出现（2026-11-16 实录：只拉一次 → 证据恒为空）
    if (!live) return;
    const timer = setInterval(tick, 3000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [decoded, live]);

  const [tab, setTab] = useState<Tab>("artifacts");
  const [selected, setSelected] = useState("");
  const [content, setContent] = useState<string | null>(null);
  const [view, setView] = useState<"read" | "edit">("read");
  const [draft, setDraft] = useState("");
  const [saving, setSaving] = useState(false);
  const themeKey = useThemeKey();

  const status = live?.status ?? history?.status ?? "idle";
  const artifacts = live?.result?.artifacts ?? history?.artifacts ?? [];
  const duration = live?.duration_seconds ?? history?.duration_seconds ?? null;
  const result = live?.result ?? null;
  const listArtifacts = history?.artifacts ?? [];

  const open = async (file: string) => {
    setSelected(file);
    setContent(null);
    setView("read");
    try {
      setContent(await api.artifact(decoded, file));
    } catch (err) {
      setContent(`文件加载失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const isMd = (f: string) => f.toLowerCase().endsWith(".md");

  const save = async () => {
    if (!selected) return;
    setSaving(true);
    try {
      await api.saveArtifact(decoded, selected, draft);
      setContent(draft);
      setView("read");
    } catch (err) {
      setContent(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div>
      <div className="crumb">
        <Link to="/" className="back">← 返回列表</Link>
        <h2>{history?.title || decoded}</h2>
        <Badge status={status} />
        <span className="meta">
          {history ? new Date(history.created_at).toLocaleString() : "刚刚"} 开始
          {duration != null ? ` · 全程 ${fmtDuration(duration)}` : ""}
        </span>
      </div>

      {live && (
        <details className="req-src">
          <summary>需求原文（点击展开查看，运行中不可修改）</summary>
          <div className="req-src-body">
            <MarkdownView text={live.requirement} />
          </div>
        </details>
      )}

      {(live || history) && (
        <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-title">
            🛠 开发管道
            <span className="right">{pipeStateText(status, duration)}</span>
          </div>
          <Stepper
            idx={live?.idx ?? phaseIdxFromArtifacts(artifacts, status)}
            status={status}
            durations={toStepperDurations(history?.phase_durations)}
          />
          {(live || history) && (
            <ul className="checklist">
              {buildChecklist(
                live?.idx ?? phaseIdxFromArtifacts(listArtifacts, status),
                status,
                listArtifacts,
              ).map((it) => (
                <li key={it.n} className={`chk ${it.state}`}>
                  <span className="chk-icon">
                    {it.state === "done" ? "✅" : it.state === "active" ? "🔄" : it.state === "error" ? "❌" : "○"}
                  </span>
                  <span className="chk-name">
                    Phase {it.n} · {it.name}
                  </span>
                  {it.artifacts.length > 0 && (
                    <span className="chk-ev" title={it.artifacts.join("、")}>
                      📄 {it.artifacts.length} 个验证产物
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
          <LogBox name={decoded} live={live?.status === "running"} height={10} />
        </div>
      )}

      {live?.status === "waiting_confirm" && live.confirm && (
        <>
          <div className="banner warn" style={{ marginBottom: 12 }}>
            ⏸ 当前卡在 <b>Phase {live.idx}</b> · 需要你确认后继续
          </div>
          <QACard info={live.confirm} />
        </>
      )}

      {result && (result.errors.length > 0 || result.halted) && (
        <div className="banner err" style={{ marginBottom: 16 }}>
          {result.errors.map((e, i) => (
            <div key={i}>{i + 1}. {e}</div>
          ))}
        </div>
      )}

      {result && result.degradations.length > 0 && (
        <div className="banner warn" style={{ marginBottom: 16 }}>
          <b>⚠ {result.degradations.length} 项降级</b>
          {result.degradations.map((d, i) => (
            <div key={i}>{d}</div>
          ))}
        </div>
      )}

      {artifacts.length > 0 && (
        <div className="panel">
          <div className="tabs">
            <button className={`tab${tab === "artifacts" ? " active" : ""}`} onClick={() => setTab("artifacts")}>
              📦 交付物 <span className="count">{artifacts.length}</span>
            </button>
            <button className={`tab${tab === "lineage" ? " active" : ""}`} onClick={() => setTab("lineage")}>
              🔗 血缘图
            </button>
            <button className={`tab${tab === "report" ? " active" : ""}`} onClick={() => setTab("report")}>
              📊 运行报告
            </button>
          </div>
          {tab === "artifacts" && (
            <div style={{ display: "flex", gap: 16, padding: 16 }}>
              <ul className="artifact-list" style={{ minWidth: 280, paddingLeft: 16, margin: 0 }}>
                {artifacts.map((f) => (
                  <li key={f} style={{ padding: "4px 0" }}>
                    <a
                      href="#file"
                      onClick={(e) => {
                        e.preventDefault();
                        void open(f);
                      }}
                      style={{
                        color: selected === f ? "var(--accent)" : "var(--text)",
                        fontWeight: 600,
                      }}
                    >
                      {f}
                    </a>
                  </li>
                ))}
              </ul>
              <div style={{ flex: 1, minWidth: 0 }}>
                {content !== null && isMd(selected) && (
                  <div style={{ display: "flex", gap: 8, marginBottom: 8 }}>
                    {(["read", "edit"] as const).map((m) => (
                      <button
                        key={m}
                        className={`tab${view === m ? " active" : ""}`}
                        onClick={() => {
                          setView(m);
                          if (m === "edit") setDraft(content);
                        }}
                      >
                        {m === "read" ? "📖 阅读" : "✏️ 编辑"}
                      </button>
                    ))}
                    {view === "edit" && (
                      <button className="btn primary" disabled={saving} onClick={save} style={{ marginLeft: "auto" }}>
                        {saving ? "保存中…" : "💾 保存"}
                      </button>
                    )}
                  </div>
                )}
                {content === null ? (
                  <pre className="code">点击左侧文件预览</pre>
                ) : !isMd(selected) ? (
                  <pre className="code">{content}</pre>
                ) : view === "edit" ? (
                  <textarea
                    value={draft}
                    onChange={(e) => setDraft(e.target.value)}
                    spellCheck={false}
                    style={{
                      width: "100%", minHeight: "56vh", background: "var(--bg)",
                      border: "1px solid var(--border)", borderRadius: "var(--radius)",
                      color: "var(--text)", padding: 14, outline: "none",
                      fontFamily: "Consolas, monospace", fontSize: 13, lineHeight: 1.7,
                      resize: "vertical",
                    }}
                  />
                ) : (
                  <div className="md-view" key={themeKey}>
                    <MarkdownView text={content} />
                  </div>
                )}
              </div>
            </div>
          )}
          {tab === "lineage" && <LineageView name={decoded} />}
          {tab === "report" && (
            <div style={{ padding: 16, lineHeight: 1.9 }}>
              {result ? (
                <>
                  <h4 style={{ margin: "0 0 4px" }}>管道耗时</h4>
                  <div>全程 <span className="metric">{fmtDuration(duration)}</span></div>
                  <h4 style={{ margin: "12px 0 4px" }}>校验摘要</h4>
                  <div>
                    交付物 <span className="metric">{result.artifacts.length}</span> 个 · 错误{" "}
                    <span className="metric">{result.errors.length}</span> 条 · 结果{" "}
                    <span className="metric">
                      {result.success && !result.halted ? "成功" : "终止"}
                    </span>
                  </div>
                </>
              ) : (
                <span style={{ color: "var(--text-dim)" }}>
                  历史运行：完整报告见「交付物」中的「Phase6-交付总报告.md」。
                  {` 当前状态：${statusLabel(status)}`}
                  {duration != null ? ` · 全程 ${fmtDuration(duration)}` : ""}
                </span>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
