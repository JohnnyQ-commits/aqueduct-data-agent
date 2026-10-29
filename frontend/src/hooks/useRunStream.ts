import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { CurrentRun } from "../types";

/**
 * 当前运行状态流：SSE 只当「变更哨兵」，状态一律以 /api/runs/current
 * 快照为准（与后端快照根治契约同构——事件不携带全量状态，避免双份类型漂移）。
 * SSE 断开（onerror）→ 降级 2s 轮询快照，天然覆盖浏览器重连。
 */
const POLL_MS = 2000;

export function useRunStream(): CurrentRun | null {
  const [snap, setSnap] = useState<CurrentRun | null>(null);

  useEffect(() => {
    let stopped = false;
    let es: EventSource | null = null;
    let poll: number | undefined;

    const fetchOnce = async () => {
      try {
        const next = await api.currentRun();
        if (!stopped) setSnap(next);
      } catch {
        /* 网络抖动：保留上一份快照，等待下一轮 */
      }
    };
    const startPolling = () => {
      if (poll === undefined) poll = window.setInterval(fetchOnce, POLL_MS);
    };

    void fetchOnce();
    es = new EventSource("/api/events");
    es.onmessage = () => void fetchOnce();
    es.onerror = () => {
      es?.close();
      es = null;
      startPolling(); // 降级轮询
    };

    return () => {
      stopped = true;
      es?.close();
      if (poll !== undefined) clearInterval(poll);
    };
  }, []);

  return snap;
}
