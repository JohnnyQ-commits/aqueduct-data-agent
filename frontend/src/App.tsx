import { useEffect, useState } from "react";
import { NavLink, Route, Routes, useNavigate, useParams } from "react-router-dom";
import { api } from "./api/client";
import RunList from "./pages/RunList";
import CreateRun from "./pages/CreateRun";
import RunDetail from "./pages/RunDetail";
import KnowledgePage, { DomainDetail as KnowledgeDetailInner } from "./pages/Knowledge";

/** 引擎状态点：当前运行状态映射颜色（原型 .s-status 形态）。 */
function EngineStatus() {
  const [status, setStatus] = useState("idle");
  useEffect(() => {
    let cancelled = false;
    const tick = () =>
      api
        .currentRun()
        .then((r) => !cancelled && setStatus(r.status))
        .catch(() => {});
    void tick();
    const timer = setInterval(tick, 3000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);
  const busy = status === "running" || status === "waiting_confirm";
  const err = status === "failed" || status === "halted";
  const cls = "status-dot" + (busy ? " busy" : err ? " err" : "");
  const label = busy ? "引擎运行中" : err ? "上次运行失败" : "引擎就绪 · 单会话模式";
  return (
    <div className="s-status">
      <span className={cls} />
      <span className="nav-label">{label}</span>
    </div>
  );
}

export default function App() {
  const navigate = useNavigate();
  return (
    <div className="app">
      <aside className="sidebar">
        <div className="s-logo">Aqueduct</div>
        <div className="s-sub nav-label">数据开发助手</div>
        <button className="s-new" onClick={() => navigate("/new")}>＋ 新建运行</button>
        <NavLink to="/" end className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}>
          <span>📋</span><span className="nav-label">运行记录</span>
        </NavLink>
        <NavLink to="/knowledge" className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}>
          <span>📚</span><span className="nav-label">知识库</span>
        </NavLink>
        <div className="s-foot">
          <EngineStatus />
          <ThemeToggle />
          <span>v0.7.0</span>
        </div>
      </aside>
      <main className="main">
        <div className="content">
          <Routes>
            <Route path="/" element={<RunList />} />
            <Route path="/new" element={<CreateRun />} />
            <Route path="/run/:name" element={<RunDetail />} />
            <Route path="/knowledge" element={<KnowledgePage />} />
            <Route path="/knowledge/:id" element={<KnowledgeRoute />} />
          </Routes>
        </div>
      </main>
    </div>
  );
}

function ThemeToggle() {
  return (
    <button className="btn" style={{ fontSize: 12 }} onClick={() => document.body.classList.toggle("light")}>
      🌓<span className="nav-label"> 主题</span>
    </button>
  );
}

/** /knowledge/:id 路由解包： useParams id 可能 undefined，内聚处理。 */
function KnowledgeRoute() {
  const { id } = useParams();
  if (!id) return <div className="panel" style={{ padding: 24 }}>缺少域 ID</div>;
  return <KnowledgeDetailInner id={id} />;
}
