import MarkdownIt from 'markdown-it';
import DOMPurify, { type Config as DOMPurifyConfig } from 'dompurify';
import hljs from 'highlight.js/lib/core';
import bash from 'highlight.js/lib/languages/bash';
import css from 'highlight.js/lib/languages/css';
import dockerfile from 'highlight.js/lib/languages/dockerfile';
import go from 'highlight.js/lib/languages/go';
import java from 'highlight.js/lib/languages/java';
import javascript from 'highlight.js/lib/languages/javascript';
import json from 'highlight.js/lib/languages/json';
import python from 'highlight.js/lib/languages/python';
import sql from 'highlight.js/lib/languages/sql';
import typescript from 'highlight.js/lib/languages/typescript';
import xml from 'highlight.js/lib/languages/xml';
import yaml from 'highlight.js/lib/languages/yaml';

// 1. 按需注册 12 种常见企业技术语言（同步执行，适配 60fps SSE 流式高亮）
hljs.registerLanguage('bash', bash);
hljs.registerLanguage('sh', bash);
hljs.registerLanguage('css', css);
hljs.registerLanguage('dockerfile', dockerfile);
hljs.registerLanguage('go', go);
hljs.registerLanguage('java', java);
hljs.registerLanguage('javascript', javascript);
hljs.registerLanguage('js', javascript);
hljs.registerLanguage('json', json);
hljs.registerLanguage('python', python);
hljs.registerLanguage('py', python);
hljs.registerLanguage('sql', sql);
hljs.registerLanguage('typescript', typescript);
hljs.registerLanguage('ts', typescript);
hljs.registerLanguage('xml', xml);
hljs.registerLanguage('html', xml);
hljs.registerLanguage('yaml', yaml);
hljs.registerLanguage('yml', yaml);

// 2. 全局外链防 reverse tabnabbing 钩子（仅注册一次）
let purifyHookRegistered = false;
function ensurePurifyHooks(): void {
  if (purifyHookRegistered || typeof window === 'undefined') return;
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName === 'A' && node.getAttribute('target') === '_blank') {
      node.setAttribute('rel', 'noopener noreferrer');
    }
  });
  purifyHookRegistered = true;
}

const BASE_HTML_CONFIG: DOMPurifyConfig = {
  USE_PROFILES: { html: true },
  ALLOW_DATA_ATTR: false,
  ADD_ATTR: ['target', 'rel'],
  FORBID_TAGS: ['style', 'script', 'iframe', 'object', 'embed', 'form', 'input'],
  FORBID_ATTR: ['style'],
};

const CITATION_HTML_CONFIG: DOMPurifyConfig = {
  ...BASE_HTML_CONFIG,
  // 最小特权白名单：仅放行 data-citation-id（禁止任意 data-*）
  ADD_ATTR: ['data-citation-id', 'target', 'rel'],
};

/**
 * 创建禁用模糊域名自动链接且支持 highlight.js 语法高亮的 MarkdownIt 实例。
 * 安全硬约束：保留向后兼容签名，内部恒定禁用裸 HTML 直通（html: false）。
 */
export function createMarkdownRenderer(_options?: { html?: boolean }): MarkdownIt {
  const md = new MarkdownIt({
    html: false,
    linkify: true,
    breaks: true,
    highlight(str: string, lang: string): string {
      const normalized = lang.trim().toLowerCase();
      if (normalized && hljs.getLanguage(normalized)) {
        try {
          return `<pre class="hljs"><code>${hljs.highlight(str, { language: normalized, ignoreIllegals: true }).value}</code></pre>`;
        } catch {
          // fallthrough to escaped plain block
        }
      }
      return '';
    },
  });
  md.linkify.set({ fuzzyLink: false, fuzzyEmail: false });
  return md;
}

const sharedMd = createMarkdownRenderer();

export function sanitizeHtml(dirty: string, config: DOMPurifyConfig = BASE_HTML_CONFIG): string {
  if (!dirty) return '';
  ensurePurifyHooks();
  return DOMPurify.sanitize(dirty, {
    ...config,
    RETURN_DOM: false,
    RETURN_DOM_FRAGMENT: false,
    RETURN_TRUSTED_TYPE: false,
  });
}

/** 净化 Mermaid 产出的原生 SVG（配合 flowchart.htmlLabels = false，杜绝 foreignObject/脚本注入） */
export function sanitizeMermaidSvg(dirtySvg: string): string {
  if (!dirtySvg) return '';
  ensurePurifyHooks();
  return DOMPurify.sanitize(dirtySvg, {
    USE_PROFILES: { svg: true, svgFilters: true },
    FORBID_TAGS: ['script', 'iframe', 'object', 'embed'],
    RETURN_DOM: false,
    RETURN_DOM_FRAGMENT: false,
    RETURN_TRUSTED_TYPE: false,
  });
}

/** 通用安全 Markdown 渲染（切片、流水线说明、Markdown 文档页内预览） */
export function renderSafeMarkdown(text?: string): string {
  if (!text) return '';
  return sanitizeHtml(sharedMd.render(text));
}

/**
 * 问答正文安全渲染：
 * 1) 先以 html:false 渲染 Markdown（高亮仅输出 class="hljs-*"）
 * 2) 跳过 <pre>/<code> 将非代码段有效 [n] 转为 .citation-badge[data-citation-id]
 * 3) 最终统一过 DOMPurify（仅白名单放行 data-citation-id），双重防线
 */
export function renderCitationMarkdown(
  markdownText: string,
  options: { allowCitations: boolean; validCitationIds: ReadonlySet<number> }
): string {
  if (!markdownText) return '';
  let html = sharedMd.render(markdownText);

  if (options.allowCitations) {
    const segments = html.split(/(<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>)/gi);
    html = segments
      .map((seg, idx) => {
        if (idx % 2 === 1) return seg;
        return seg.replace(/\[(\d+)\]/g, (fullMatch, idStr: string) => {
          const idNum = Number(idStr);
          if (options.validCitationIds.size > 0 && !options.validCitationIds.has(idNum)) {
            return fullMatch;
          }
          return `<span class="citation-badge text-xs font-mono font-medium text-blue-600 hover:text-blue-800 hover:underline cursor-pointer align-baseline mx-0.5" data-citation-id="${idNum}">[${idNum}]</span>`;
        });
      })
      .join('');
  }

  return sanitizeHtml(html, CITATION_HTML_CONFIG);
}

/** 安全渲染后端表格 HTML（全量经 DOMPurify 净化 + 单元格内联 Markdown 渲染） */
export function renderTableCellsMarkdown(tableHtml?: string): string {
  if (!tableHtml) return '';
  const cleanFirst = sanitizeHtml(tableHtml);
  if (typeof DOMParser === 'undefined') return cleanFirst;

  const doc = new DOMParser().parseFromString(cleanFirst, 'text/html');
  doc.querySelectorAll('th, td').forEach((cell) => {
    const walker = doc.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
    const textNodes: Text[] = [];
    let current = walker.nextNode();
    while (current) {
      const parentTag = current.parentElement?.tagName.toLowerCase();
      if (
        parentTag !== 'code' &&
        parentTag !== 'pre' &&
        current.nodeValue &&
        /[*_`~[\]]/.test(current.nodeValue)
      ) {
        textNodes.push(current as Text);
      }
      current = walker.nextNode();
    }
    for (const node of textNodes) {
      const raw = node.nodeValue || '';
      const rendered = sharedMd.renderInline(raw);
      if (rendered !== raw) {
        const span = doc.createElement('span');
        span.innerHTML = sanitizeHtml(rendered);
        node.replaceWith(...Array.from(span.childNodes));
      }
    }
  });
  return sanitizeHtml(doc.body.innerHTML);
}

/** 安全高亮独立代码片段，供 ChunkCard / ReviewDialog 等直接绑定 v-html 复用 */
export function highlightCodeBlock(code: string, lang?: string): string {
  if (!code) return '';
  const normalized = (lang || '').trim().toLowerCase();
  if (normalized && hljs.getLanguage(normalized)) {
    try {
      const highlighted = hljs.highlight(code, {
        language: normalized,
        ignoreIllegals: true,
      }).value;
      return sanitizeHtml(highlighted);
    } catch {
      // fallthrough to escaped plain code
    }
  }
  return sharedMd.utils.escapeHtml(code);
}
