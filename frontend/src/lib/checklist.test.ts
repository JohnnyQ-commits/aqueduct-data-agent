import { describe, expect, it } from "vitest";
import { buildChecklist, microProgress, phaseArtifacts } from "./checklist";

const ARTS = [
  "Phase1-需求理解摘要.md",
  "Phase2-设计方案.md",
  "Phase3-表结构.sql",
  "Phase4-demo.sql",
  "Phase5-demo_审查报告.md",
  "Phase5-数据质量测试.sql",
  "Phase6-Design.md",
];

describe("checklist", () => {
  it("running: 已完成 ✅ / 当前 🔄 / 未开始 ○", () => {
    const items = buildChecklist(3, "running", ARTS);
    expect(items.map((i) => i.state)).toEqual([
      "done", "done", "active", "pending", "pending", "pending", "pending",
    ]);
  });

  it("waiting_confirm: 当前阶段 active（卡在 Phase 1）", () => {
    const items = buildChecklist(1, "waiting_confirm", ARTS);
    expect(items[0].state).toBe("active");
  });

  it("halted: 当前阶段 error，之前的 done", () => {
    const items = buildChecklist(5, "halted", ARTS);
    expect(items[4].state).toBe("error");
    expect(items[0].state).toBe("done");
  });

  it("completed: 全部 done", () => {
    expect(buildChecklist(7, "completed", ARTS).every((i) => i.state === "done")).toBe(true);
  });

  it("阶段产物匹配：审查报告归第 5 格，DQC 归第 6 格", () => {
    expect(phaseArtifacts(5, ARTS)).toEqual(["Phase5-demo_审查报告.md"]);
    expect(phaseArtifacts(6, ARTS)).toEqual(["Phase5-数据质量测试.sql"]);
    expect(phaseArtifacts(7, ARTS)).toEqual(["Phase6-Design.md"]);
  });

  it("microProgress: 有到 Phase3 产物 = 4/7；completed = 7", () => {
    expect(microProgress(ARTS.slice(0, 3), "failed")).toBe(4);
    expect(microProgress(ARTS, "completed")).toBe(7);
  });
});
