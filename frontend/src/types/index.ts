export type RunStatus =
  | "waiting_confirm"
  | "running"
  | "completed"
  | "failed"
  | "halted"
  | "idle"
  | "done";

export interface RunSummary {
  name: string;
  title?: string;
  digest?: string;
  status: RunStatus;
  created_at: string;
  artifact_count: number;
  artifacts: string[];
  duration_seconds?: number | null;
  phase_durations?: Record<string, number>;
  current: boolean;
}

export interface ConfirmInfo {
  summary: string;
  questions: string[];
}

export interface RunResult {
  success: boolean;
  halted: boolean;
  errors: string[];
  degradations: string[];
  artifacts: string[];
}

export interface LogTail {
  lines: string[];
}

export interface CurrentRun {
  exists: boolean;
  name: string;
  status: RunStatus;
  idx: number;
  duration_seconds: number | null;
  requirement: string;
  confirm: ConfirmInfo | null;
  result: RunResult | null;
}

export interface LineageField {
  target_field: string;
  sources: { table: string; field: string }[];
}

export interface LineagePayload {
  target_table: string;
  source_tables: string[];
  field_lineage: LineageField[];
}
