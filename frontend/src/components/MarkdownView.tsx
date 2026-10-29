import DOMPurify from "dompurify";
import { marked } from "marked";
import { useMemo } from "react";

/** 需求预览/报告渲染：marked 解析 + DOMPurify 消毒（防粘贴内容注入）。 */
export default function MarkdownView({ text }: { text: string }) {
  const html = useMemo(
    () => DOMPurify.sanitize(marked.parse(text, { async: false, gfm: true }).toString()),
    [text],
  );
  return <div className="md-preview" dangerouslySetInnerHTML={{ __html: html }} />;
}
