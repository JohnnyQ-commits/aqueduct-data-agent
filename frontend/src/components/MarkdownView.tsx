import DOMPurify from "dompurify";
import { marked } from "marked";
import { useEffect, useMemo, useRef } from "react";

let mermaidReady: Promise<typeof import("mermaid").default> | null = null;
let mermaidTheme = "";

function loadMermaid() {
  const theme = document.body.classList.contains("light") ? "neutral" : "dark";
  if (!mermaidReady || mermaidTheme !== theme) {
    // 主题切换后重建实例（initialize 只对后续 render 生效）
    mermaidReady = import("mermaid").then((m) => {
      m.default.initialize({
        startOnLoad: false,
        theme,
        securityLevel: "strict",
        // 渲染失败不把 "Syntax error in text" 炸弹 SVG 插进 DOM——走下方
        // catch 回退分支保留源码文本（2026-11-23 vehicle 域 ER 图实录）。
        suppressErrorRendering: true,
      });
      mermaidTheme = theme;
      return m.default;
    });
  }
  return mermaidReady;
}

/** 需求预览/报告渲染：marked 解析 + DOMPurify 消毒（防粘贴内容注入）+ mermaid 图渲染。 */
export default function MarkdownView({ text }: { text: string }) {
  const html = useMemo(
    () => DOMPurify.sanitize(marked.parse(text, { async: false, gfm: true }).toString()),
    [text],
  );
  const ref = useRef<HTMLDivElement>(null);

  // mermaid 代码块：dangerouslySetInnerHTML 渲染后，把 <pre><code class="language-mermaid">
  // 替换成 <div class="mermaid"> 交给 mermaid 画图（失败回退保留源码文本）
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    // DOMPurify 会剥掉 code 的 class（language-mermaid），只认内容形态识别。
    // marked 对 fence 语言标记也不一定输出 code class——直接按 pre 文本识别。
    const blocks = Array.from(el.querySelectorAll("pre")).filter((pre) => {
      const t = (pre.textContent ?? "").trim();
      // erDiagram：知识库页 semantic-model.md 的 ER 图形态（2026-11-23 实录：
      // 只认 graph/flowchart 系导致 ER 图整块保持原始文本不渲染）
      return /^(graph\s+(lr|tb|td|rl)|flowchart\s|sequencediagram|gantt|subgraph\s|erDiagram\b|classDiagram\b)/i.test(t);
    });
    if (blocks.length === 0) return;
    let cancelled = false;

    /** 清洗 mermaid 节点标签里的解析器杀手：`$`、未配对 `[`/`]`、引号等。
     * converge-20261112b 实录：`TMP[tmp_demo.weekly_$[timeyyyyMMdd,-1d]]`
     * 嵌套方括号直接 Parse error。策略：节点定义行 `X[...]` / `X(...)` 里
     * 的标签内容包上双引号（mermaid 引号内允许这些字符）。 */
    const sanitize = (src: string) =>
      src
        .replace(/\b\w+\[(.+?)\](?=\s*$|;)/gm, (m, label) => {
          if (label.startsWith('"')) return m;
          return m.slice(0, m.indexOf("[")) + '["' + label.replace(/"/g, "'") + '"]';
        })
        .replace(/\b\w+\(([^)\n]*)\)/g, (m, label) => {
          if (label.startsWith('"')) return m;
          return m.slice(0, m.indexOf("(")) + '("' + label.replace(/"/g, "'") + '")';
        });

    void loadMermaid().then(async (mermaid) => {
      for (const pre of blocks) {
        const raw = pre.textContent ?? "";
        const src = sanitize(raw);
        const container = document.createElement("div");
        container.className = "mermaid";
        container.textContent = src;
        pre.replaceWith(container);
        try {
          const { svg } = await mermaid.render(`mmd-${Math.random().toString(36).slice(2)}`, src);
          if (cancelled) return;
          container.innerHTML = svg;
        } catch {
          // 渲染失败（语法不支持/ illicit 文本）：回退显示源码
          if (cancelled) return;
          const preBack = document.createElement("pre");
          preBack.textContent = raw;
          container.replaceWith(preBack);
        }
      }
    });

    return () => {
      cancelled = true;
    };
  }, [html]);

  return <div className="md-preview" ref={ref} dangerouslySetInnerHTML={{ __html: html }} />;
}
