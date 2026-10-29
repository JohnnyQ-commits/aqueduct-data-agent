import { render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import RunList from "./RunList";

vi.mock("../api/client", () => ({
  api: {
    listRuns: () =>
      Promise.resolve([
        { name: "电商每日统计", status: "completed", created_at: "2026-10-28T02:00:00+00:00",
          artifact_count: 15, artifacts: [], current: false },
        { name: "会员流失预警", status: "waiting_confirm", created_at: "2026-10-28T03:00:00+00:00",
          artifact_count: 1, artifacts: [], current: true },
      ]),
  },
}));

describe("RunList", () => {
  it("renders rows with badges and artifact counts", async () => {
    render(<MemoryRouter><RunList /></MemoryRouter>);
    expect(await screen.findByText("电商每日统计")).toBeInTheDocument();
    expect(screen.getByText("已完成")).toBeInTheDocument();
    expect(screen.getByText("等待确认")).toBeInTheDocument();
    expect(screen.getByText("15 个交付物")).toBeInTheDocument();
  });
});
