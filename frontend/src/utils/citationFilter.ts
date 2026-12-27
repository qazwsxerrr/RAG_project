import type { CitationSource } from '../types';

const SECURITY_BLOCK_REGEX = /【(安全合规拦截|系统安全拦截)】([\s\S]*)/;

const NO_EVIDENCE_PATTERNS: readonly RegExp[] = [
  /未找到.{0,16}(相关|直接)?(依据|信息|内容|规定|记录|说明|数据)/,
  /未包含.{0,12}(相关|任何)?(依据|信息|内容|规定|数据)/,
  /暂无.{0,12}(相关)?(依据|规定|记录|信息|说明)/,
  /无法从.{0,15}(检索|现有|当前).{0,10}(找到|得出|获知|确认)/,
  /没有.{0,10}(找到|提及|涉及|包含).{0,12}(相关)?(依据|规定|内容|条款|信息)/,
  /不在.{0,12}(知识库|参考资料|现有材料).{0,8}(范围|内)/,
];

const EXCLUSION_CITATION_SENTENCE_PATTERN =
  /(材料|文档|资料|片段|切片|文献|内容)[^。！？\n]{0,40}(\[\d+\][\s,，、~～\-]*)+[^。！？\n]{0,28}(均|都|并)?(未|不|无|没有)(包含|提及|涉及|找到|规定|说明|记录)/;

export function isSecurityBlockedContent(content?: string): boolean {
  if (!content) return false;
  return content.includes('【安全合规拦截】') || content.includes('【系统安全拦截】');
}

export function extractSecurityBlockMessage(content?: string): string {
  if (!content) return '';
  const match = content.match(SECURITY_BLOCK_REGEX);
  if (match) {
    return match[2].trim() || match[0].trim();
  }
  return content;
}

export function stripThinkAndSecurityBlocks(content?: string): string {
  if (!content) return '';
  return content
    .replace(/<think>[\s\S]*?<\/think>\s*/g, '')
    .replace(/<think>[\s\S]*$/g, '')
    .replace(/【(安全合规拦截|系统安全拦截)】[\s\S]*/g, '')
    .trim();
}

export function stripCodeSegments(markdownText: string): string {
  if (!markdownText) return '';
  return markdownText
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/~~~[\s\S]*?~~~/g, ' ')
    .replace(/`[^`\n]+`/g, ' ');
}

export function extractValidCitedIds(
  proseText: string,
  validCitationIds: ReadonlySet<number>
): Set<number> {
  const ids = new Set<number>();
  if (!proseText) return ids;

  const stripped = stripCodeSegments(proseText);
  const matches = stripped.matchAll(/\[(\d+)\]/g);
  for (const m of matches) {
    const id = Number(m[1]);
    if (validCitationIds.size === 0 || validCitationIds.has(id)) {
      ids.add(id);
    }
  }
  return ids;
}

export function isNoEvidenceAnswer(
  proseText: string,
  citedIds: ReadonlySet<number>
): boolean {
  const text = stripCodeSegments(proseText).trim();
  if (!text) return false;

  const headMatchesRefusal = NO_EVIDENCE_PATTERNS.some((re) => re.test(text.slice(0, 180)));
  if (!headMatchesRefusal) return false;

  if (citedIds.size === 0) return true;

  const clauses = text
    .split(/[。！？\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  const citedClauses = clauses.filter((clause) => /\[(\d+)\]/.test(clause));
  if (citedClauses.length === 0) return true;

  const hasPositiveCitationClause = citedClauses.some((clause) => {
    if (EXCLUSION_CITATION_SENTENCE_PATTERN.test(clause)) return false;
    if (NO_EVIDENCE_PATTERNS.some((re) => re.test(clause))) return false;
    return true;
  });

  return !hasPositiveCitationClause;
}

export function filterDisplayCitations(
  content: string,
  citations?: readonly CitationSource[]
): CitationSource[] {
  if (!citations || citations.length === 0) return [];
  const cleanText = stripThinkAndSecurityBlocks(content);
  if (!cleanText) return [];

  const validIds = new Set<number>();
  for (const c of citations) {
    if (typeof c.citation_id === 'number') {
      validIds.add(c.citation_id);
    }
  }

  const prose = stripCodeSegments(cleanText);
  const citedIds = extractValidCitedIds(prose, validIds);
  if (citedIds.size === 0) return [];
  if (isNoEvidenceAnswer(prose, citedIds)) return [];

  return citations.filter((c) => citedIds.has(c.citation_id));
}
