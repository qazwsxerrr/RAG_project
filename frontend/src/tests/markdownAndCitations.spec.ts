import { describe, expect, it } from 'vitest';
import {
  renderCitationMarkdown,
  renderSafeMarkdown,
  sanitizeHtml,
  sanitizeMermaidSvg,
} from '../utils/markdown';
import {
  extractSecurityBlockMessage,
  extractValidCitedIds,
  filterDisplayCitations,
  isNoEvidenceAnswer,
  isSecurityBlockedContent,
  stripCodeSegments,
  stripThinkAndSecurityBlocks,
} from '../utils/citationFilter';
import type { CitationSource } from '../types';

function makeCitation(id: number, title = `doc-${id}.pdf`): CitationSource {
  return {
    citation_id: id,
    chunk_id: `chunk-${id}`,
    document_id: `doc-${id}`,
    document_title: title,
    chunk_label: `第 ${id} 段`,
    page_idx: 0,
    snippet: `原文片段 ${id}`,
  };
}

describe('markdown XSS defense, highlighting & anti-hallucination citations', () => {
  it('strips XSS payloads (script, img onerror, javascript: links, SVG onload) via DOMPurify', () => {
    const dirtyHtml =
      '<script>alert(1)</script><img src="x" onerror="alert(2)"><svg onload="alert(3)"></svg><a href="javascript:alert(4)">bad</a><p style="color:red">safe</p>';
    const clean = sanitizeHtml(dirtyHtml);

    expect(clean).not.toContain('<script');
    expect(clean).not.toContain('onerror');
    expect(clean).not.toContain('onload');
    expect(clean).not.toContain('javascript:');
    expect(clean).not.toContain('style=');
    expect(clean).toContain('safe');

    const renderedMd = renderSafeMarkdown(
      '普通文本 [点击](javascript:alert(1)) <img src=x onerror=alert(1)>'
    );
    const mdContainer = document.createElement('div');
    mdContainer.innerHTML = renderedMd;
    expect(mdContainer.querySelector('a')).toBeNull();
    expect(mdContainer.querySelector('img')).toBeNull();
    expect(mdContainer.querySelector('script')).toBeNull();
    expect(renderedMd).not.toContain('<img');
    expect(renderedMd).not.toContain('<a ');
  });

  it('highlights fenced code blocks with hljs-* classes and zero inline styles', () => {
    const md = '```ts\nconst limit: number = 42;\nexport function ok() { return limit; }\n```';
    const html = renderCitationMarkdown(md, {
      allowCitations: true,
      validCitationIds: new Set([1]),
    });

    expect(html).toContain('class="hljs"');
    expect(html).toMatch(/class="hljs-[a-z-]+"/);
    expect(html).not.toContain('style=');
  });

  it('converts prose [1] to citation-badge while protecting inline code and fenced code arr[1]', () => {
    const md = [
      '根据差旅规范[1]，数组下标示例为 `arr[1]`，非法引文 [99] 保持原样。',
      '',
      '```js',
      'const first = arr[1];',
      '```',
    ].join('\n');

    const html = renderCitationMarkdown(md, {
      allowCitations: true,
      validCitationIds: new Set([1]),
    });

    expect(html).toContain('class="citation-badge');
    expect(html).toContain('data-citation-id="1"');
    expect(html).not.toContain('data-citation-id="99"');
    expect(html).toContain('[99]');

    const container = document.createElement('div');
    container.innerHTML = html;
    const badges = container.querySelectorAll('.citation-badge');
    expect(badges).toHaveLength(1);
    expect(badges[0].getAttribute('data-citation-id')).toBe('1');
    expect(container.querySelectorAll('code .citation-badge')).toHaveLength(0);
    expect(container.querySelectorAll('pre .citation-badge')).toHaveLength(0);

    const stripped = stripCodeSegments(md);
    const extracted = extractValidCitedIds(stripped, new Set([1, 2]));
    expect(Array.from(extracted)).toEqual([1]);
  });

  it('blocks citations on pure refusal answers but preserves citations on compound answers with valid evidence', () => {
    const citations = [makeCitation(1), makeCitation(2)];

    const pureRefusal = '根据当前检索材料，未找到相关依据。材料[1]均未包含该预算审批标准。';
    const pureCitedIds = extractValidCitedIds(pureRefusal, new Set([1, 2]));
    expect(isNoEvidenceAnswer(pureRefusal, pureCitedIds)).toBe(true);
    expect(filterDisplayCitations(pureRefusal, citations)).toEqual([]);

    const compoundAnswer =
      '未找到关于海外差旅补助的相关依据，材料[1]均未包含海外补贴条款。关于一线城市住宿标准，公司规定每日上限为 600 元[2]。';
    const compoundCitedIds = extractValidCitedIds(compoundAnswer, new Set([1, 2]));
    expect(isNoEvidenceAnswer(compoundAnswer, compoundCitedIds)).toBe(false);
    const filtered = filterDisplayCitations(compoundAnswer, citations);
    expect(filtered.map((c) => c.citation_id)).toEqual([1, 2]);
  });

  it('identifies and strips security compliance blocks and think tags', () => {
    const blocked = '<think>internal reasoning</think>【安全合规拦截】触发敏感密级拦截策略';
    expect(isSecurityBlockedContent(blocked)).toBe(true);
    expect(extractSecurityBlockMessage(blocked)).toBe('触发敏感密级拦截策略');
    expect(stripThinkAndSecurityBlocks(blocked)).toBe('');

    const normalWithThink = '<think>step 1</think>正式回答内容[1]';
    expect(isSecurityBlockedContent(normalWithThink)).toBe(false);
    expect(stripThinkAndSecurityBlocks(normalWithThink)).toBe('正式回答内容[1]');
  });

  it('preserves SVG text labels in sanitizeMermaidSvg while stripping scripts and event handlers', () => {
    const dirtySvg =
      '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><g><text x="10" y="20">审批节点</text></g><script>alert(2)</script></svg>';
    const cleanSvg = sanitizeMermaidSvg(dirtySvg);

    expect(cleanSvg).toContain('<svg');
    expect(cleanSvg).toContain('<text');
    expect(cleanSvg).toContain('审批节点');
    expect(cleanSvg).not.toContain('<script');
    expect(cleanSvg).not.toContain('onload');
  });
});
