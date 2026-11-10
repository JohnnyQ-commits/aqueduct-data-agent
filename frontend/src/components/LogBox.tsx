import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";

/** 单行日志着色：级别标签决定颜色，时间戳淡显（原型 .logbox 形态）。 */
function levelClass(line: string): string {
  if (/\[ERROR\]|\[CRITICAL\]/.test(line)) return "lv-ERROR";
  if (/\[WARNING\]/.test(line)) return "lv-WARNING";
  if (/\[INFO\]/.test(line)) return "lv-INFO";
  return "lv-dim";
}

/**
 * 实时日志面板：轮询 /api/runs/{name}/logs tail，运行中每 2s 追加。
 * 仅渲染尾部 `height` 行——LLM 修复环一轮几千行日志，全量渲染会卡死 DOM。
 */
export default function LogBox({ name, live, height = 8 }: { name: string; live: boolean; height?: number }) {
  const [lines, setLines] = useState<string[]>([]);
  const boxRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!live) return;
    let cancelled = false;
    const tick = async () => {
      try {
        const data = await api.logs(name, 300);
        if (!cancelled) setLines(data.lines.slice(-height));
      } catch {
        /* 日志尚未落盘 / 运行名未建目录：静默等待下一轮 */
      }
    };
    void tick();
    const timer = setInterval(tick, 2000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [name, live, height]);

  useEffect(() => {
    const box = boxRef.current;
    if (box) box.scrollTop = box.scrollHeight;
  }, [lines]);

  if (!live) return null;
  return (
    <div className="logbox" ref={boxRef}>
      {lines.length === 0
        ? <span className="lv-dim">等待日志输出…</span>
        : lines.map((ln, i) => (
            <div key={i} className={levelClass(ln)}>{ln}</div>
          ))}
    </div>
  );
}

