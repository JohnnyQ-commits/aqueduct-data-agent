import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useRunStream } from "./useRunStream";

const idle = {
  exists: false,
  status: "idle",
  idx: 0,
  duration_seconds: null,
  requirement: "",
  confirm: null,
  result: null,
};

class FakeES {
  static last: FakeES | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  constructor() {
    FakeES.last = this;
  }
  close() {
    this.closed = true;
  }
}

describe("useRunStream", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    FakeES.last = null;
  });

  it("fetches snapshot immediately and opens EventSource", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve(idle) }),
    );
    vi.stubGlobal("EventSource", FakeES as unknown as typeof EventSource);
    const { result } = renderHook(() => useRunStream());
    await waitFor(() => expect(result.current).toEqual(idle));
    expect(FakeES.last).not.toBeNull();
  });

  it("falls back to polling after SSE error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve(idle) }),
    );
    vi.useFakeTimers();
    vi.stubGlobal("EventSource", FakeES as unknown as typeof EventSource);
    renderHook(() => useRunStream());
    FakeES.last!.onerror?.(); // SSE 断开
    await vi.advanceTimersByTimeAsync(2100); // 轮询间隔 2s → 至少再拉一次快照
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThanOrEqual(2);
    vi.useRealTimers();
  });
});
