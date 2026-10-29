const PHASES = ["需求理解", "设计方案", "表结构", "ETL SQL", "代码审查", "数据质量", "运行报告"];

export default function Stepper({ idx, status }: { idx: number; status: string }) {
  return (
    <div className="stepper">
      {PHASES.map((label, i) => {
        const n = i + 1;
        const cls =
          status === "failed" && n === idx ? "step error"
          : n < idx || status === "done" || status === "completed" ? "step done"
          : n === idx ? "step active"
          : "step";
        return <div key={label} className={cls}>{n}. {label}</div>;
      })}
    </div>
  );
}
