const PHASES = ["需求理解", "设计方案", "表结构", "ETL SQL", "代码审查", "数据质量", "运行报告"];

/** 图形化步骤条（原型 .pipeline 形态）：圆形图标 + 连接线 + 脉冲。 */
export default function Stepper({ idx, status }: { idx: number; status: string }) {
  return (
    <div className="stepper">
      {PHASES.map((label, i) => {
        const n = i + 1;
        const failed = status === "failed" && n === idx;
        const done = n < idx || status === "done" || status === "completed";
        const active = n === idx && !failed && status !== "done" && status !== "completed";
        const icon = failed ? "✕" : active ? "⏸" : done ? "✓" : String(n);
        const cls =
          "stage" + (failed ? " error" : active ? " active" : done ? " done" : "");
        return (
          <div key={label} className={cls}>
            <div className="stage-icon">{icon}</div>
            <div className="stage-name">{label}</div>
          </div>
        );
      })}
    </div>
  );
}
