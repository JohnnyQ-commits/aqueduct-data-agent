import { useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api/client";
import MarkdownView from "../components/MarkdownView";

export default function CreateRun() {
  const [text, setText] = useState("");
  const [mode, setMode] = useState<"edit" | "preview">("edit");
  const [error, setError] = useState("");
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const navigate = useNavigate();

  const submit = async () => {
    if (!text.trim()) {
      setError("需求内容不能为空");
      return;
    }
    setError("");
    setBusy(true);
    try {
      const { name } = await api.createRun(text);
      navigate(`/run/${encodeURIComponent(name)}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };

  return (
    <div>
      <h2>新建运行</h2>
      <div className="card" style={{ padding: 0 }}>
        <div style={{ display: "flex", gap: 8, padding: "8px 12px", borderBottom: "1px solid var(--border)" }}>
          {(["edit", "preview"] as const).map((m) => (
            <button key={m} className={`tab${mode === m ? " active" : ""}`} onClick={() => setMode(m)}>
              {m === "edit" ? "编辑" : "预览"}
            </button>
          ))}
          <span style={{ flex: 1 }} />
          <button className="btn" onClick={() => fileRef.current?.click()}>上传 .md</button>
          <input
            ref={fileRef}
            type="file"
            accept=".md,.txt"
            hidden
            onChange={async (e) => {
              const f = e.target.files?.[0];
              if (f) setText(await f.text());
            }}
          />
        </div>
        {mode === "edit" ? (
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            placeholder="在此粘贴需求文档内容（markdown）…"
            style={{ width: "100%", minHeight: "46vh", border: "none", resize: "vertical",
              background: "transparent", color: "var(--text)", padding: 16, outline: "none",
              fontFamily: "inherit", fontSize: 14 }}
          />
        ) : (
          <div
            className="md-view"
            style={{ minHeight: "46vh", maxHeight: "none", padding: 16,
              background: "transparent", border: "none" }}
          >
            <MarkdownView text={text || "*（空）*"} />
          </div>
        )}
      </div>
      <div
        className={`dropzone${drag ? " drag" : ""}`}
        onClick={() => fileRef.current?.click()}
        onDragOver={(e) => {
          e.preventDefault();
          setDrag(true);
        }}
        onDragLeave={() => setDrag(false)}
        onDrop={async (e) => {
          e.preventDefault();
          setDrag(false);
          const f = e.dataTransfer.files?.[0];
          if (f) setText(await f.text());
        }}
      >
        ⬆ 拖拽 .md / .txt 需求文档到此处，或点击选择文件
      </div>
      {error && <div className="banner err" style={{ marginTop: 12 }}>{error}</div>}
      <div style={{ marginTop: 16, display: "flex", gap: 12, alignItems: "center" }}>
        <span style={{ fontSize: 11, color: "var(--text-dim)" }}>
          预计 5–10 分钟 · 7 阶段管道 · 15 个交付物
        </span>
        <button className="btn primary" disabled={busy} onClick={submit} style={{ marginLeft: "auto" }}>
          {busy ? "提交中…" : "⚡ 开始运行"}
        </button>
      </div>
    </div>
  );
}
