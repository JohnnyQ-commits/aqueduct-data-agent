import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import Stepper from "./Stepper";

describe("Stepper（图形化步骤条）", () => {
  it("running: 当前阶段圆形图标 ⏸ + active 脉冲", () => {
    render(<Stepper idx={2} status="running" />);
    expect(screen.getByText("设计方案")).toBeInTheDocument();
    expect(screen.getByText("⏸")).toBeInTheDocument();
    expect(document.querySelector(".stage.active")).not.toBeNull();
    expect(document.querySelector(".stage.done")).not.toBeNull();
  });

  it("completed: 全部 ✓", () => {
    render(<Stepper idx={7} status="completed" />);
    expect(document.querySelectorAll(".stage.done").length).toBe(7);
  });

  it("failed: 当前阶段 ✕ + error", () => {
    render(<Stepper idx={4} status="failed" />);
    expect(screen.getByText("✕")).toBeInTheDocument();
    expect(document.querySelector(".stage.error")).not.toBeNull();
  });
});
