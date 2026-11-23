import type {
  CurrentRun,
  KnowledgeDomainDetail,
  KnowledgeDomainSummary,
  LineagePayload,
  LogTail,
  RunSummary,
} from "../types";

async function j<T>(resp: Response): Promise<T> {
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({ detail: resp.statusText }));
    throw new Error(body.detail ?? `HTTP ${resp.status}`);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  listRuns: () => fetch("/api/runs").then((r) => j<RunSummary[]>(r)),
  currentRun: () => fetch("/api/runs/current").then((r) => j<CurrentRun>(r)),
  createRun: (requirement: string, name?: string) =>
    fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ requirement, name }),
    }).then((r) => j<{ name: string }>(r)),
  confirm: (action: "continue" | "stop" | "skip", answers: string[]) =>
    fetch("/api/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, answers }),
    }).then((r) => j<{ accepted: boolean }>(r)),
  lineage: (name: string) =>
    fetch(`/api/runs/${encodeURIComponent(name)}/lineage`).then((r) => j<LineagePayload>(r)),
  logs: (name: string, tail = 200) =>
    fetch(`/api/runs/${encodeURIComponent(name)}/logs?tail=${tail}`).then((r) =>
      j<LogTail>(r),
    ),
  saveArtifact: (name: string, file: string, content: string) =>
    fetch(
      `/api/runs/${encodeURIComponent(name)}/artifacts/${file
        .split("/")
        .map(encodeURIComponent)
        .join("/")}`,
      {
        method: "PUT",
        headers: { "Content-Type": "text/markdown" },
        body: content,
      },
    ).then((r) => {
      if (!r.ok) throw new Error(`保存失败 HTTP ${r.status}`);
      return true;
    }),
  artifact: (name: string, file: string) =>
    fetch(
      `/api/runs/${encodeURIComponent(name)}/artifacts/${file
        .split("/")
        .map(encodeURIComponent)
        .join("/")}`,
    ).then((r) => r.text()),
  knowledgeList: () => fetch("/api/knowledge").then((r) => j<KnowledgeDomainSummary[]>(r)),
  knowledgeDetail: (id: string) =>
    fetch(`/api/knowledge/${encodeURIComponent(id)}`).then((r) => j<KnowledgeDomainDetail>(r)),
  knowledgeSemanticMd: (id: string) =>
    fetch(`/api/knowledge/${encodeURIComponent(id)}/semantic-model.md`).then((r) => {
      if (!r.ok) return null; // 无 md 是常态（404），不是错误
      return r.text();
    }),
};
