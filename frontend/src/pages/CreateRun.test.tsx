import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import CreateRun from "./CreateRun";

const createRun = vi.fn().mockResolvedValue({ name: "需求X" });
vi.mock("../api/client", () => ({
  api: { createRun: (...args: unknown[]) => createRun(...args) },
}));

function renderPage() {
  return render(
    <MemoryRouter>
      <CreateRun />
    </MemoryRouter>,
  );
}

describe("CreateRun", () => {
  beforeEach(() => createRun.mockClear());

  it("submits requirement and navigates", async () => {
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("在此粘贴需求文档内容（markdown）…"), {
      target: { value: "# 标题" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始运行" }));
    await waitFor(() => expect(createRun).toHaveBeenCalledWith("# 标题"));
  });

  it("blocks empty submit", async () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "开始运行" }));
    expect(createRun).not.toHaveBeenCalled();
    expect(await screen.findByText("需求内容不能为空")).toBeInTheDocument();
  });

  it("toggles preview mode", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "预览" }));
    expect(screen.getByRole("button", { name: "编辑" })).toBeInTheDocument();
  });
});
