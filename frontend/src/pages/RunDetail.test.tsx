import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import RunDetail from "./RunDetail";

vi.mock("../hooks/useRunStream", () => ({
  useRunStream: () => ({
    exists: true,
    name: "需求X",
    status: "waiting_confirm",
    idx: 1,
    duration_seconds: 12.3,
    requirement: "# 需求X",
    confirm: { summary: "摘要", questions: ["Q1"] },
    result: null,
  }),
}));
vi.mock("../api/client", () => ({
  api: {
    artifact: () => Promise.resolve("SELECT 1"),
    listRuns: () => Promise.resolve([]),
    logs: () => Promise.resolve({ lines: ["2026-11-10 11:00:00 [INFO] phase1 start"] }),
  },
}));

function renderAt(name: string) {
  return render(
    <MemoryRouter initialEntries={[`/run/${name}`]}>
      <Routes>
        <Route path="/run/:name" element={<RunDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("RunDetail (current, waiting_confirm)", () => {
  it("shows stepper, QA card and requirement panel", async () => {
    renderAt("%E9%9C%80%E6%B1%82X"); // 需求X
    expect(await screen.findByText("Phase 1 需求理解确认")).toBeInTheDocument();
    expect(screen.getByText("Q1. Q1")).toBeInTheDocument(); // label 含编号前缀
    expect(screen.getByText("需求理解")).toBeInTheDocument(); // 图形步骤条 stage-name
    // 需求原文面板：markdown 渲染，"# 需求X" 变为一级标题
    expect(screen.getByRole("heading", { level: 1, name: "需求X" })).toBeInTheDocument();
  });
});
