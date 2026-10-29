import type { RunStatus } from "../types";

const LABELS: Record<RunStatus, string> = {
  waiting_confirm: "等待确认",
  running: "运行中",
  completed: "已完成",
  done: "已完成",
  failed: "失败",
  halted: "已停止",
  idle: "空闲",
};

const TONES: Record<RunStatus, string> = {
  waiting_confirm: "warn",
  running: "info",
  completed: "ok",
  done: "ok",
  failed: "err",
  halted: "muted",
  idle: "muted",
};

export const statusLabel = (s: string): string => LABELS[s as RunStatus] ?? s;
export const statusTone = (s: string): string => TONES[s as RunStatus] ?? "muted";
