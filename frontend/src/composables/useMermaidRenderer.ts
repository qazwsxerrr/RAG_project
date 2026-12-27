import { sanitizeMermaidSvg } from '../utils/markdown';

type MermaidModule = typeof import('mermaid')['default'];

let mermaidInstancePromise: Promise<MermaidModule> | null = null;
let renderSeq = 0;

async function getMermaid(): Promise<MermaidModule> {
  if (!mermaidInstancePromise) {
    mermaidInstancePromise = import('mermaid')
      .then((mod) => {
        const mermaid = mod.default;
        mermaid.initialize({
          startOnLoad: false,
          theme: 'neutral',
          securityLevel: 'strict',
          suppressErrorRendering: true,
          htmlLabels: false,
          flowchart: { htmlLabels: false },
          secure: [
            'secure',
            'securityLevel',
            'startOnLoad',
            'maxTextSize',
            'suppressErrorRendering',
            'maxEdges',
            'htmlLabels',
            'flowchart',
          ],
          fontFamily: 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
        });
        return mermaid;
      })
      .catch((err) => {
        mermaidInstancePromise = null;
        throw err;
      });
  }
  return mermaidInstancePromise;
}

/**
 * 按需动态加载 Mermaid 并以 securityLevel='strict' + 全局 htmlLabels=false 渲染，
 * 阻止图文配置覆盖、抑制错误 DOM 渲染并在 finally 中清理临时节点。
 */
export async function renderMermaid(code: string, keyPrefix = 'mermaid'): Promise<string> {
  const source = code.trim();
  if (!source) return '';
  const mermaid = await getMermaid();
  const safePrefix = keyPrefix.replace(/[^a-zA-Z0-9_-]/g, '_') || 'mermaid';
  const elementId = `${safePrefix}_${++renderSeq}_${Date.now()}`;
  try {
    const { svg } = await mermaid.render(elementId, source);
    return sanitizeMermaidSvg(svg);
  } finally {
    if (typeof document !== 'undefined') {
      document.getElementById(elementId)?.remove();
      document.getElementById(`d${elementId}`)?.remove();
    }
  }
}

export function useMermaidRenderer() {
  return {
    renderMermaid,
  };
}
