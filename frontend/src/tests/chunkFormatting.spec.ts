import { describe, expect, it } from 'vitest';
import {
  buildChunkFilterTabs,
  filterChunksByType,
  getCleanMermaid,
  getCodeDetails,
  isCodeChunk,
  isFlowchartChunk,
  isImageChunk,
  isTableChunk,
} from '@/utils/chunkFormatting';
import type { ChunkItem } from '@/types';

function makeChunk(overrides: Partial<ChunkItem> = {}): ChunkItem {
  return {
    document_id: 'doc-1',
    chunk_index: 1,
    chunk_label: '第 1 片',
    content: '普通段落正文内容',
    is_code: false,
    is_table: false,
    page_idx: 0,
    display_page: 1,
    breadcrumb: [],
    ...overrides,
  };
}

describe('chunkFormatting 分类判别', () => {
  it('isFlowchartChunk 仅在 is_code 为真且含流程图标识或 mermaid 标记时返回 true', () => {
    expect(
      isFlowchartChunk(makeChunk({ is_code: true, chunk_label: '第 2 片 · 流程图' }))
    ).toBe(true);
    expect(
      isFlowchartChunk(
        makeChunk({
          is_code: true,
          table_html: '<pre><code class="language-mermaid">graph TD; A-->B;</code></pre>',
        })
      )
    ).toBe(true);
    expect(
      isFlowchartChunk(makeChunk({ is_code: false, chunk_label: '流程图说明' }))
    ).toBe(false);
    expect(
      isFlowchartChunk(
        makeChunk({
          is_code: true,
          table_html: '<pre><code class="language-python">print(1)</code></pre>',
        })
      )
    ).toBe(false);
  });

  it('isTableChunk 支持 is_table 字段、表格标签与 <table> HTML 检测', () => {
    expect(isTableChunk(makeChunk({ is_table: true }))).toBe(true);
    expect(isTableChunk(makeChunk({ chunk_label: '第 3 片 · 表格' }))).toBe(true);
    expect(
      isTableChunk(makeChunk({ table_html: '<TABLE><tr><td>A</td></tr></TABLE>' }))
    ).toBe(true);
    expect(isTableChunk(makeChunk({ content: '纯文本内容' }))).toBe(false);
  });

  it('isCodeChunk 识别普通代码块并排除流程图切片', () => {
    expect(
      isCodeChunk(
        makeChunk({
          is_code: true,
          table_html: '<pre><code class="language-ts">const x = 1;</code></pre>',
        })
      )
    ).toBe(true);
    expect(
      isCodeChunk(
        makeChunk({
          is_code: true,
          chunk_label: '流程图',
          table_html: '<pre><code class="language-mermaid">graph LR; A-->B</code></pre>',
        })
      )
    ).toBe(false);
    expect(isCodeChunk(makeChunk({ is_code: false }))).toBe(false);
  });

  it('isImageChunk 仅在存在 asset_url 且不属于流程图/表格/代码块时返回 true', () => {
    expect(isImageChunk(makeChunk({ asset_url: '/api/v1/assets/img-1.png' }))).toBe(true);
    expect(
      isImageChunk(makeChunk({ is_table: true, asset_url: '/api/v1/assets/tbl.png' }))
    ).toBe(false);
    expect(
      isImageChunk(
        makeChunk({ is_code: true, chunk_label: '流程图', asset_url: '/api/v1/assets/flow.png' })
      )
    ).toBe(false);
    expect(
      isImageChunk(makeChunk({ is_code: true, asset_url: '/api/v1/assets/code.png' }))
    ).toBe(false);
    expect(isImageChunk(makeChunk({ asset_url: '' }))).toBe(false);
  });
});

describe('getCleanMermaid', () => {
  it('空值返回空字符串', () => {
    expect(getCleanMermaid(undefined)).toBe('');
    expect(getCleanMermaid('')).toBe('');
  });

  it('反转义 HTML 实体并剥离 ```mermaid 围栏', () => {
    const raw =
      '<pre>```mermaid\nflowchart TD\n  A[&quot;开始&quot;] --&gt; B{&apos;校验&apos; &amp; 权限}\n  B --&gt; C[&#39;完成&#39;]\n```</pre>';
    expect(getCleanMermaid(raw)).toBe(
      `flowchart TD\n  A["开始"] --> B{'校验' & 权限}\n  B --> C['完成']`
    );
  });

  it('剥离 HTML 包裹标签时保留反转义后的双向箭头 <--> 等符号', () => {
    const raw =
      '<pre><code class="language-mermaid">graph LR\n  Client &lt;--&gt; Server\n  Server --&gt; DB</code></pre>';
    expect(getCleanMermaid(raw)).toBe('graph LR\n  Client <--> Server\n  Server --> DB');
  });

  it('容错剥离未闭合的 mermaid 围栏', () => {
    const raw = '```mermaid\ngraph TD\n  A --> B';
    expect(getCleanMermaid(raw)).toBe('graph TD\n  A --> B');
  });
});

describe('getCodeDetails', () => {
  it('优先从 HTML language-xxx 类识别语言并保留泛型尖括号', () => {
    const chunk = makeChunk({
      is_code: true,
      table_html:
        '<pre><code class="hljs language-TypeScript">const list: Array&lt;string&gt; = [&quot;a&quot;];</code></pre>',
    });
    expect(getCodeDetails(chunk)).toEqual({
      lang: 'typescript',
      code: 'const list: Array<string> = ["a"];',
    });
  });

  it('支持从 Markdown 代码围栏提取语言与源码', () => {
    const chunk = makeChunk({
      is_code: true,
      table_html: '```sql\nSELECT id, name FROM documents WHERE level &lt;= 2;\n```',
    });
    expect(getCodeDetails(chunk)).toEqual({
      lang: 'sql',
      code: 'SELECT id, name FROM documents WHERE level <= 2;',
    });
  });

  it('无 class 与围栏语言时回退从 chunk_label 括号识别语言', () => {
    const chunk = makeChunk({
      is_code: true,
      chunk_label: '代码块 (Python)',
      table_html: '<pre><code>def greet():\n    return &quot;ok&quot;</code></pre>',
    });
    expect(getCodeDetails(chunk)).toEqual({
      lang: 'python',
      code: 'def greet():\n    return "ok"',
    });
  });

  it('table_html 为空时安全回退至 chunk.content 与默认语言 code', () => {
    const chunk = makeChunk({
      is_code: true,
      chunk_label: '第 8 片',
      content: 'echo "hello"',
      table_html: '',
    });
    expect(getCodeDetails(chunk)).toEqual({
      lang: 'code',
      code: 'echo "hello"',
    });
  });
});

describe('buildChunkFilterTabs & filterChunksByType', () => {
  it('按实际存在的切片类型汇总统计并准确筛选', () => {
    const list = [
      makeChunk({ chunk_index: 1, content: '纯文本' }),
      makeChunk({ chunk_index: 2, is_table: true, chunk_label: '表格 1' }),
      makeChunk({ chunk_index: 3, is_code: true, chunk_label: '流程图', table_html: '```mermaid\nA-->B\n```' }),
      makeChunk({ chunk_index: 4, is_code: true, table_html: '<pre><code class="language-go">package main</code></pre>' }),
      makeChunk({ chunk_index: 5, asset_url: '/api/v1/assets/pic.png' }),
    ];

    expect(buildChunkFilterTabs(list)).toEqual([
      { key: 'all', label: '全部', count: 5 },
      { key: 'table', label: '表格', count: 1 },
      { key: 'flowchart', label: '流程图', count: 1 },
      { key: 'code', label: '代码块', count: 1 },
      { key: 'image', label: '配图', count: 1 },
    ]);

    expect(filterChunksByType(list, 'all')).toHaveLength(5);
    expect(filterChunksByType(list, 'table').map((c) => c.chunk_index)).toEqual([2]);
    expect(filterChunksByType(list, 'flowchart').map((c) => c.chunk_index)).toEqual([3]);
    expect(filterChunksByType(list, 'code').map((c) => c.chunk_index)).toEqual([4]);
    expect(filterChunksByType(list, 'image').map((c) => c.chunk_index)).toEqual([5]);
  });
});
