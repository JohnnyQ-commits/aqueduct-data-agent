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

/** 知识库域清单条目（GET /api/knowledge，registry.scan_knowledge_domains 派生）。 */
export interface KnowledgeDomainSummary {
  id: string;
  name: string;
  description: string;
  version: string;
  /** sample = 开源示例域（knowledge/domains），run = 管道沉淀域（internal/knowledge/domains） */
  source: "sample" | "run";
  entity_count: number;
  metric_count: number;
  rule_count: number;
  updated_at: string;
  has_er: boolean;
}

/** 知识库域详情（GET /api/knowledge/{id}，domain.json 结构化全量）。 */
export interface KnowledgeDomainDetail extends KnowledgeDomainSummary {
  entities: Record<string, unknown>;
  metrics: Record<string, unknown>;
  business_rules: unknown[];
  axioms: unknown[];
  filter_rules: unknown[];
  hierarchy: Record<string, unknown>;
  relationships: unknown[];
  referenced_by_runs: string[];
  semantic_md_available: boolean;
}
