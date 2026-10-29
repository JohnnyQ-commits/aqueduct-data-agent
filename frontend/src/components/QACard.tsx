import { useState } from "react";
import { api } from "../api/client";
import MarkdownView from "./MarkdownView";
import type { ConfirmInfo } from "../types";

/** 逐题输入框 + 三出口。skip 由后端翻译为空答案继续（与 600s 超时降级同语义）。
 *  continue 提交必须保留空串占位（只 trim 不 filter）：后端 pair_answers 按位置对齐，
 *  压缩数组会让跳答 Q1 的 Q2 回答错位到 Q1；空串在后端按「未回答」处理。 */
export default function QACard({ info }: { info: ConfirmInfo }) {
  const [answers, setAnswers] = useState<string[]>(info.questions.map(() => ""));
  const [accepted, setAccepted] = useState<boolean | null>(null);

  const send = async (action: "continue" | "stop" | "skip") => {
    const r = await api.confirm(
      action,
      action === "continue" ? answers.map((a) => a.trim()) : [],
    );
    setAccepted(r.accepted);
  };

  return (
    <div className="card" style={{ marginTop: 16 }}>
      <h3>Phase 1 需求理解确认</h3>
      <MarkdownView text={info.summary} />
      {info.questions.map((q, i) => (
        <div key={i} style={{ marginTop: 12 }}>
          <label style={{ display: "block", color: "var(--text-dim)" }}>Q{i + 1}. {q}</label>
          <input
            value={answers[i] ?? ""}
            onChange={(e) =>
              setAnswers((prev) => prev.map((v, j) => (j === i ? e.target.value : v)))
            }
            style={{ width: "100%", padding: 8, marginTop: 4, borderRadius: 8,
              border: "1px solid var(--border)", background: "var(--panel-2)", color: "var(--text)" }}
          />
        </div>
      ))}
      <div style={{ display: "flex", gap: 12, marginTop: 16 }}>
        <button className="btn primary" onClick={() => send("continue")}>确认继续</button>
        <button className="btn" onClick={() => send("skip")}>跳过（按未作答继续）</button>
        <button className="btn" onClick={() => send("stop")}>停止</button>
      </div>
      {accepted === false && (
        <p style={{ color: "var(--text-dim)", marginTop: 8 }}>
          提交未被接受：确认可能已超时降级或运行已结束，刷新页面查看最新状态。
        </p>
      )}
    </div>
  );
}
