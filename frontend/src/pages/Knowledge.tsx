import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { KnowledgeDomainDetail, KnowledgeDomainSummary } from "../types";
import MarkdownView from "../components/MarkdownView";

/** 详情页挂载期间解除全局 1200px 限宽（md 渲染区/ER 图/宽表吃满可用宽度，
 * 2026-11-23 用户实录：宽屏右侧大片空白）；卸载恢复，列表页不受影响。 */
function useWideLayout() {
  useEffect(() => {
    const el = document.querySelector(".content");
    if (el) el.classList.add("content-wide");
    return () => {
      el?.classList.remove("content-wide");
    };
  }, []);
}

/** 来源徽标：sample = 开源示例域，run = 管道沉淀域。 */
function SourceBadge({ source }: { source: "sample" | "run" }) {
  return (
    <span className={`badge ${source === "run" ? "info" : "muted"}`}>
      {source === "run" ? "run 沉淀" : "示例域"}
    </span>
  );
}

function fmtTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

/** 域卡片：结构化摘要（实体/指标/规则计数 + ER 图标记）。 */
function DomainCard({ d }: { d: KnowledgeDomainSummary }) {
  return (
    <Link to={`/knowledge/${encodeURIComponent(d.id)}`} className="kb-card">
      <div className="kb-card-head">
        <span className="rname">{d.name}</span>
        <SourceBadge source={d.source} />
      </div>
      {d.description && <div className="rreq">{d.description}</div>}
      <div className="kb-stats">
        <span>实体 {d.entity_count}</span>
        <span>指标 {d.metric_count}</span>
        <span>规则 {d.rule_count}</span>
        {d.has_er && <span className="kb-er">ER ✓</span>}
        {d.version && <span className="kb-ver">v{d.version}</span>}
      </div>
      <div className="rmeta">更新于 {fmtTime(d.updated_at)}</div>
    </Link>
  );
}

/** 详情页：左元信息 + 右 semantic-model.md 渲染（mermaid ER 直接画）。 */
export function DomainDetail({ id }: { id: string }) {
  const [detail, setDetail] = useState<KnowledgeDomainDetail | null>(null);
  const [md, setMd] = useState<string | null>(null);
  const [err, setErr] = useState("");
  useWideLayout();

  useEffect(() => {
    setDetail(null);
    setMd(null);
    setErr("");
    api
      .knowledgeDetail(id)
      .then((d) => {
        setDetail(d);
        if (d.semantic_md_available) {
          api.knowledgeSemanticMd(id).then((t) => setMd(t)).catch(() => setMd(null));
        }
      })
      .catch((e) => setErr(String(e.message ?? e)));
  }, [id]);

  if (err) return <div className="panel" style={{ padding: 24 }}>加载失败：{err}</div>;
  if (!detail) return <p>加载中…</p>;

  const runs = detail.referenced_by_runs ?? [];
  return (
    <div className="kb-wide">
      <div className="list-head">
        <Link to="/knowledge" className="rmeta">← 知识库</Link>
        <h2>{detail.name}</h2>
        <SourceBadge source={detail.source} />
        {detail.version && <span className="sub">v{detail.version}</span>}
      </div>
      {detail.description && <p className="rreq" style={{ marginTop: 0 }}>{detail.description}</p>}
      <div className="kb-detail-grid">
        <div className="panel" style={{ padding: 16 }}>
          <div className="kb-stats" style={{ marginBottom: 12 }}>
            <span>实体 {detail.entity_count}</span>
            <span>指标 {detail.metric_count}</span>
            <span>规则 {detail.rule_count}</span>
            <span>关系 {detail.relationships.length}</span>
          </div>
          <div className="rmeta" style={{ marginBottom: 4 }}>
            语义模型文档：{detail.semantic_md_available ? "有（右侧渲染）" : "无"}
          </div>
          <div className="rmeta" style={{ marginBottom: 4 }}>
            产生该域的运行：
            {runs.length === 0
              ? "（无同名 run 记录）"
              : runs.map((r) => (
                  <Link key={r} to={`/run/${encodeURIComponent(r)}`} style={{ marginLeft: 8 }}>
                    {r}
                  </Link>
                ))}
          </div>
          <div className="rmeta">更新于 {fmtTime(detail.updated_at)}</div>
        </div>
        <div className="panel md-view" style={{ padding: 16, minHeight: 200 }}>
          {md ? (
            <MarkdownView text={md} />
          ) : (
            <span style={{ color: "var(--text-dim)" }}>
              {detail.semantic_md_available ? "加载中…" : "该域无 semantic-model.md"}
            </span>
          )}
        </div>
      </div>
    </div>
  );
}

export default function KnowledgePage() {
  const [domains, setDomains] = useState<KnowledgeDomainSummary[] | null>(null);

  useEffect(() => {
    api.knowledgeList().then(setDomains).catch(() => setDomains([]));
  }, []);

  return (
    <div>
      <div className="list-head">
        <h2>📚 知识库</h2>
        <span className="sub">管道沉淀的业务域知识（只读），供后续需求开发召回复用</span>
      </div>
      {domains === null ? (
        <p>加载中…</p>
      ) : domains.length === 0 ? (
        <div className="panel" style={{ padding: 24, color: "var(--text-dim)" }}>
          知识库为空——跑一次管道后，Phase 6 会自动沉淀业务域到 internal/knowledge/domains/。
        </div>
      ) : (
        <div className="kb-grid">
          {domains.map((d) => (
            <DomainCard key={d.id} d={d} />
          ))}
        </div>
      )}
    </div>
  );
}
