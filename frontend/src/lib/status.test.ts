import { describe, expect, it } from "vitest";
import { statusLabel, statusTone } from "./status";

describe("statusLabel/statusTone", () => {
  it("maps all API statuses", () => {
    expect(statusLabel("waiting_confirm")).toBe("等待确认");
    expect(statusLabel("running")).toBe("运行中");
    expect(statusLabel("completed")).toBe("已完成");
    expect(statusLabel("done")).toBe("已完成");
    expect(statusLabel("failed")).toBe("失败");
    expect(statusLabel("halted")).toBe("已停止");
  });

  it("maps tones for badge coloring", () => {
    expect(statusTone("waiting_confirm")).toBe("warn");
    expect(statusTone("running")).toBe("info");
    expect(statusTone("completed")).toBe("ok");
    expect(statusTone("failed")).toBe("err");
    expect(statusTone("halted")).toBe("muted");
  });
});
