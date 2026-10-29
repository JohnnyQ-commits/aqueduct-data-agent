import { NavLink, Route, Routes, useNavigate } from "react-router-dom";
import RunList from "./pages/RunList";
import CreateRun from "./pages/CreateRun";
import RunDetail from "./pages/RunDetail";

export default function App() {
  const navigate = useNavigate();
  return (
    <div className="app">
      <aside className="sidebar">
        <div className="s-logo">Aqueduct</div>
        <button className="s-new" onClick={() => navigate("/new")}>＋ 新建运行</button>
        <NavLink to="/" end className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}>
          <span>📋</span><span className="nav-label">运行记录</span>
        </NavLink>
        <div className="s-foot">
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
