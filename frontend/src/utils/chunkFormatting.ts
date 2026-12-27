import type { ChunkItem } from '@/types';

export type ChunkFilterKey = 'all' | 'table' | 'flowchart' | 'code' | 'image';

export interface ChunkFilterTab {
  key: ChunkFilterKey;
  label: string;
  count: number;
}

const HTML_ENTITIES: Record<string, string> = {
  '&quot;': '"',
  '&amp;': '&',
  '&lt;': '<',
  '&gt;': '>',
  '&#39;': "'",
  '&apos;': "'",
};

function decodeHtmlEntities(raw: string): string {
  return raw.replace(/&(quot|amp|lt|gt|#39|apos);/g, (entity) => HTML_ENTITIES[entity] ?? entity);
}

/** 判别切片是否为 Mermaid 流程图切片 */
export function isFlowchartChunk(chunk: ChunkItem): boolean {
  if (!chunk.is_code) return false;
  const label = chunk.chunk_label || '';
  const html = (chunk.table_html || '').toLowerCase();
  return label.includes('流程图') || html.includes('language-mermaid') || html.includes('mermaid');
}

/** 判别切片是否为结构化表格切片 */
export function isTableChunk(chunk: ChunkItem): boolean {
  if (chunk.is_table) return true;
  const label = chunk.chunk_label || '';
  const html = (chunk.table_html || '').toLowerCase();
  return label.includes('表格') || html.includes('<table');
}

/** 判别切片是否为非流程图代码块切片 */
export function isCodeChunk(chunk: ChunkItem): boolean {
  return Boolean(chunk.is_code && !isFlowchartChunk(chunk));
}

/** 判别切片是否为独立配图切片 */
export function isImageChunk(chunk: ChunkItem): boolean {
  if (isFlowchartChunk(chunk) || isTableChunk(chunk) || isCodeChunk(chunk)) return false;
  return Boolean(chunk.asset_url);
}

/** 汇总各类切片数量并生成筛选页签 */
export function buildChunkFilterTabs(chunks: readonly ChunkItem[]): ChunkFilterTab[] {
  const counts: Record<Exclude<ChunkFilterKey, 'all'>, number> = {
    table: 0,
    flowchart: 0,
    code: 0,
    image: 0,
  };
  for (const c of chunks) {
    if (isFlowchartChunk(c)) counts.flowchart++;
    else if (isTableChunk(c)) counts.table++;
    else if (isCodeChunk(c)) counts.code++;
    else if (isImageChunk(c)) counts.image++;
  }
  const defs: Array<[Exclude<ChunkFilterKey, 'all'>, string]> = [
    ['table', '表格'],
    ['flowchart', '流程图'],
    ['code', '代码块'],
    ['image', '配图'],
  ];
  return [
    { key: 'all', label: '全部', count: chunks.length },
    ...defs
      .filter(([key]) => counts[key] > 0)
      .map(([key, label]) => ({ key, label, count: counts[key] })),
  ];
}

/** 按指定类型筛选切片列表 */
export function filterChunksByType(chunks: readonly ChunkItem[], type: ChunkFilterKey): ChunkItem[] {
  if (type === 'all') return [...chunks];
  const matcher: Record<Exclude<ChunkFilterKey, 'all'>, (c: ChunkItem) => boolean> = {
    flowchart: isFlowchartChunk,
    table: isTableChunk,
    code: isCodeChunk,
    image: isImageChunk,
  };
  return chunks.filter(matcher[type]);
}

/** 提取并清洗 Mermaid 源码（去除 HTML 包裹标签、反转义常见实体、剥离 Markdown 围栏） */
export function getCleanMermaid(html?: string): string {
  if (!html) return '';
  const withoutTags = html.replace(/<\/?[a-zA-Z][^>]*>/g, '');
  const decoded = decodeHtmlEntities(withoutTags);

  const fenceMatch = decoded.match(/```mermaid\s*([\s\S]*?)```/i);
  if (fenceMatch && fenceMatch[1]) {
    return fenceMatch[1].trim();
  }

  return decoded
    .replace(/```mermaid/gi, '')
    .replace(/```/g, '')
    .trim();
}

/** 提取代码块语言与纯净源码（支持 HTML language-xxx 类、Markdown 围栏与 chunk_label 标注） */
export function getCodeDetails(chunk: ChunkItem): { code: string; lang: string } {
  const html = chunk.table_html || '';

  const classLangMatch = html.match(/class=["'][^"']*language-([^"'\s]+)[^"']*["']/i);
  const rawFenceMatch = html.match(/```([a-zA-Z0-9_+#.-]*)[ \t]*\r?\n?([\s\S]*?)```/);
  const labelLangMatch = chunk.chunk_label?.match(/\(([a-zA-Z0-9_+#.-]+)\)/);

  const detectedLang =
    classLangMatch?.[1] ||
    (rawFenceMatch?.[1] ? rawFenceMatch[1] : undefined) ||
    labelLangMatch?.[1];
  const lang = detectedLang ? detectedLang.toLowerCase() : 'code';

  if (rawFenceMatch && rawFenceMatch[2] !== undefined) {
    const code = decodeHtmlEntities(rawFenceMatch[2]).trim();
    return { code: code || chunk.content, lang };
  }

  const withoutTags = html.replace(/<\/?[a-zA-Z][^>]*>/g, '');
  const decoded = decodeHtmlEntities(withoutTags).trim();
  return { code: decoded || chunk.content, lang };
}
