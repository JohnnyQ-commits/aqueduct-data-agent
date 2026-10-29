import { statusLabel, statusTone } from "../lib/status";

export default function Badge({ status }: { status: string }) {
  return <span className={`badge ${statusTone(status)}`}>{statusLabel(status)}</span>;
}
