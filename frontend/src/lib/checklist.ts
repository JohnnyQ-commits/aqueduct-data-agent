/** Step checklist 纯函数：把引擎 phase 快照/产物清单转成 UI 状态（不新增引擎概念）。 */

export type StepState = "done" | "active" | "pending" | "error";

export interface StepItem {
  n: number;
  name: string;
  state: StepState;
  /** 该阶段对应的验证产物（悬浮/展开显示，落实「完成即证据」）。 */
  artifacts: string[];
}

export const PHASES = [
  "需求理解",
  "设计方案",
  "表结构",
  "ETL SQL",
  "代码审查",
  "数据质量",
  "运行报告",
] as const;

/** 阶段 n（1-7）→ 产物文件名前缀。审查报告挂在 Phase5，故第 5/6 格共用工号前缀。 */
export function phaseArtifacts(n: number, artifacts: string[]): string[] {
  if (n <= 4) return artifacts.filter((f) => f.startsWith(`Phase${n}-`));
  if (n === 5) return artifacts.filter((f) => f.startsWith("Phase5-") && f.includes("审查报告"));
  if (n === 6) return artifacts.filter((f) => f.startsWith("Phase5-") && !f.includes("审查报告"));
  return artifacts.filter((f) => f.startsWith("Phase6-"));
}

/** 构建 step checklist；idx = 当前阶段（1 基），status = 运行状态。 */
export function buildChecklist(
  idx: number,
  status: string,
  artifacts: string[] = [],
): StepItem[] {
  const completed = status === "completed" || status === "done";
  return PHASES.map((name, i) => {
    const n = i + 1;
    let state: StepState = "pending";
    if (completed || n < idx) state = "done";
    else if (n === idx) {
      state = status === "failed" || status === "halted" ? "error" : "active";
    }
    return { n, name, state, artifacts: phaseArtifacts(n, artifacts) };
  });
}

/** 列表页微型进度：已完成阶段数 / 7。 */
export function microProgress(artifacts: string[], status: string): number {
  if (status === "completed" || status === "done") return 7;
  let n = 0;
  for (let i = 1; i <= 6; i++) {
    if (artifacts.some((f) => f.startsWith(`Phase${i}-`))) n = i + 1;
  }
  return Math.min(Math.max(n, 0), 7);
}
