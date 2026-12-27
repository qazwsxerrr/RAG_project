import html
import logging
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, Field

from rag_kb.core.llm.stream_parser import estimate_tokens

logger = logging.getLogger(__name__)


def count_tokens(text: str) -> int:
    """计算文本 Token 数量（委托 stream_parser.estimate_tokens）。"""
    return estimate_tokens(text)


def _normalize_cell_text(text: str) -> str:
    """规整单元格文本：折叠行内空白并保留 <br> 产生的显式换行。"""
    lines = [re.sub(r'[ \t\r\f\v\xa0]+', ' ', line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


class _HTMLTableParser(HTMLParser):
    """基于标准库 HTMLParser 的表格解析器，支持嵌套标签、嵌套表、<br> 换行与实体解码。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_depth = 0
        self.in_thead = self.in_row = False
        self.current_cell_tag: Optional[str] = None
        self.current_cell_parts: List[str] = []
        self.current_row: List[Tuple[str, str]] = []
        self.parsed_rows: List[Tuple[bool, List[Tuple[str, str]]]] = []

    def _flush_cell(self) -> None:
        if self.current_cell_tag is not None:
            self.current_row.append((self.current_cell_tag, _normalize_cell_text("".join(self.current_cell_parts))))
            self.current_cell_tag = None
            self.current_cell_parts = []

    def _flush_row(self) -> None:
        self._flush_cell()
        if self.in_row:
            if self.current_row:
                self.parsed_rows.append((self.in_thead, self.current_row))
            self.current_row = []
            self.in_row = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "table":
            self.table_depth += 1
        elif self.table_depth == 1:
            if t in ("thead", "tbody"):
                self.in_thead = t == "thead"
            elif t == "tr":
                if self.in_row:
                    self._flush_row()
                self.in_row, self.current_row = True, []
            elif t in ("th", "td"):
                if self.current_cell_tag is not None:
                    self._flush_cell()
                self.current_cell_tag, self.current_cell_parts = t, []
            elif t == "br" and self.current_cell_tag is not None:
                self.current_cell_parts.append("\n")
        elif self.table_depth > 1 and self.current_cell_tag is not None:
            if t in ("br", "tr", "p", "div"):
                self.current_cell_parts.append("\n")
            elif t in ("td", "th"):
                self.current_cell_parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "br" and self.current_cell_tag is not None:
            self.current_cell_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "table" and self.table_depth > 0:
            if self.table_depth == 1:
                self._flush_row()
            self.table_depth -= 1
        elif self.table_depth == 1:
            if t == "thead":
                self.in_thead = False
            elif t in ("th", "td") and self.current_cell_tag == t:
                self._flush_cell()
            elif t == "tr" and self.in_row:
                self._flush_row()

    def handle_data(self, data: str) -> None:
        if self.current_cell_tag is not None:
            self.current_cell_parts.append(re.sub(r'[\r\n\t\f\v ]+', ' ', data))

    def finalize(self) -> None:
        self.close()
        self._flush_row()


class ParsedTableBlock(BaseModel):
    """解析后的表格结构块模型"""
    table_id: str
    doc_id: str
    title: str = ""
    page_idx: int
    display_page: int
    page_range: List[int] = Field(default_factory=list)
    headers: List[str] = Field(default_factory=list)
    rows: List[List[str]] = Field(default_factory=list)
    raw_content: str = ""
    html_content: str = ""
    markdown_content: str = ""
    semantic_summary: str = ""
    bbox: Optional[List[int]] = None
    image_url: Optional[str] = None
    is_cross_page: bool = False
    stitch_confidence: Optional[float] = None
    is_split_part: bool = False
    part_index: int = 1
    total_parts: int = 1


class TableStitchingService:
    """企业级表格跨页缝合与结构规整服务"""

    def process_document_tables(
        self, doc_id: str, raw_tables: List[Dict[str, Any]], doc_name: str = "",
    ) -> List[ParsedTableBlock]:
        """过滤伪表 -> 解析原始 table_body -> 置信度跨页缝合 -> 按 800-Token 预算拆分超长表格"""
        if not raw_tables:
            return []

        parsed_list: List[ParsedTableBlock] = []
        for idx, t in enumerate(raw_tables):
            page_idx = t.get("page_idx", 0)
            table_body = (t.get("table_body") or "").strip()
            caption = t.get("table_caption") or t.get("table_title") or t.get("title") or ""
            title = " ".join(caption).strip() if isinstance(caption, list) else str(caption).strip()
            if not title:
                title = f"{doc_name} 表格 (第{page_idx + 1}页)" if doc_name else f"表格(第{page_idx + 1}页)"

            headers, rows = self._extract_headers_and_rows(table_body)
            if not headers and not rows:
                logger.warning(f"【拦截伪表】未提取到有效表头或数据行，丢弃伪表块 [page={page_idx + 1}, title={title}]")
                continue

            parsed_list.append(ParsedTableBlock(
                table_id=f"{doc_id}_tbl_{idx}", doc_id=doc_id, title=title,
                page_idx=page_idx, display_page=page_idx + 1, page_range=[page_idx + 1],
                headers=headers, rows=rows, raw_content=table_body,
                html_content=self._render_html_table(headers, rows),
                markdown_content=self._render_markdown_table(headers, rows),
                bbox=t.get("bbox"), image_url=t.get("img_url") or t.get("img_path", ""),
            ))

        stitched_list = self._stitch_cross_page_tables(parsed_list)
        final_list: List[ParsedTableBlock] = []
        for tbl in stitched_list:
            final_list.extend(self._split_if_oversized(tbl, max_budget_tokens=800))
        return final_list

    def _extract_headers_and_rows(self, html_or_text: str) -> Tuple[List[str], List[List[str]]]:
        """从 HTML 或 Markdown 文本中提取表头与行列表"""
        headers: List[str] = []
        rows: List[List[str]] = []
        if not html_or_text:
            return headers, rows

        if "<table" in html_or_text.lower():
            parser = _HTMLTableParser()
            parser.feed(html_or_text)
            parser.finalize()
            total_trs = len(parser.parsed_rows)
            for is_thead, cells in parser.parsed_rows:
                row_texts = [text for _, text in cells]
                if not headers and (is_thead or (not rows and any(tag == "th" for tag, _ in cells))):
                    headers = row_texts
                elif not headers and not rows and total_trs > 1:
                    headers = row_texts  # 仅多行表才将首行视作表头，单行续表保持为数据行
                else:
                    rows.append(row_texts)
            return headers, rows

        lines = [l.strip() for l in html_or_text.splitlines() if l.strip().startswith("|")]
        if lines:
            headers = [self._clean_cell(c) for c in lines[0].split("|")[1:-1]]
            for l in lines[1:]:
                if re.match(r'^\s*\|(?:\s*:?-+:?\s*\|)+\s*$', l):
                    continue
                cells = [self._clean_cell(c) for c in l.split("|")[1:-1]]
                if cells:
                    rows.append(cells)
        return headers, rows

    def _clean_cell(self, text: str) -> str:
        """清洗单元格内 HTML 标签、实体与多余空白，保留 <br> 换行。"""
        with_breaks = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
        return _normalize_cell_text(html.unescape(re.sub(r'<[^>]+>', '', with_breaks)))

    def _render_html_table(self, headers: List[str], rows: List[List[str]]) -> str:
        """渲染为高质量前端友好带有 class 的 HTML <table>"""
        if not headers and not rows:
            return ""
        parts = ['<table class="rag-table border border-slate-700 w-full text-sm">']
        if headers:
            parts.append('  <thead>\n    <tr class="bg-slate-800 text-slate-200">')
            parts.extend(f'      <th class="px-4 py-2 border border-slate-700">{html.escape(h).replace(chr(10), "<br>")}</th>' for h in headers)
            parts.append("    </tr>\n  </thead>")
        if rows:
            parts.append("  <tbody>")
            for r in rows:
                parts.append('    <tr class="hover:bg-slate-800/50">')
                parts.extend(f'      <td class="px-4 py-2 border border-slate-700">{html.escape(c).replace(chr(10), "<br>")}</td>' for c in r)
                parts.append("    </tr>")
            parts.append("  </tbody>")
        parts.append("</table>")
        return "\n".join(parts)

    def _render_markdown_table(self, headers: List[str], rows: List[List[str]]) -> str:
        """渲染为标准 Markdown 表格"""
        if not headers and not rows:
            return ""
        col_count = len(headers) if headers else (len(rows[0]) if rows else 0)
        if col_count == 0:
            return ""
        head_cells = headers if headers else [f"列{i + 1}" for i in range(col_count)]
        md = [
            "| " + " | ".join(h.replace("\n", "<br>") for h in head_cells) + " |",
            "| " + " | ".join(["---"] * col_count) + " |",
        ]
        for r in rows:
            padded = r[:col_count] + [""] * max(0, col_count - len(r))
            md.append("| " + " | ".join(c.replace("\n", "<br>") for c in padded) + " |")
        return "\n".join(md)

    def _detect_cell_type(self, val: str) -> str:
        """简单推断单元格数据特征类型"""
        val = val.strip()
        if not val:
            return "empty"
        if re.match(r'^-?\d+(\.\d+)?%?$', val):
            return "numeric"
        if re.match(r'^\d{4}[-/年]\d{1,2}', val):
            return "date"
        return "long_text" if len(val) > 30 else "short_text"

    def _calc_column_fingerprints(self, rows: List[List[str]], col_count: int) -> List[str]:
        """计算各列的主导数据类型指纹"""
        if not rows or col_count <= 0:
            return []
        fingerprints = []
        for col_idx in range(col_count):
            types = [self._detect_cell_type(r[col_idx]) for r in rows if len(r) > col_idx]
            fingerprints.append(max(set(types), key=types.count) if types else "unknown")
        return fingerprints

    def _stitch_cross_page_tables(self, tables: List[ParsedTableBlock]) -> List[ParsedTableBlock]:
        """基于相邻页码、列数、表头相似度、列类型指纹及续表线索计算置信度 (>= 0.80 时缝合)"""
        if len(tables) <= 1:
            return tables

        result: List[ParsedTableBlock] = []
        prev_table: Optional[ParsedTableBlock] = None
        for current in tables:
            if prev_table is not None:
                is_consecutive_page = current.page_idx == prev_table.page_idx + 1
                col_prev = len(prev_table.headers) if prev_table.headers else (len(prev_table.rows[0]) if prev_table.rows else 0)
                col_curr = len(current.headers) if current.headers else (len(current.rows[0]) if current.rows else 0)
                if is_consecutive_page and col_prev > 0 and col_prev == col_curr:
                    s_header = 0.0
                    if current.headers and prev_table.headers:
                        h1_str, h2_str = "".join(prev_table.headers), "".join(current.headers)
                        if h1_str == h2_str:
                            s_header = 1.0
                        else:
                            set1, set2 = set(h1_str), set(h2_str)
                            jaccard = len(set1 & set2) / max(1, len(set1 | set2))
                            s_header = 1.0 if jaccard >= 0.90 else (jaccard * 0.5)
                    elif not current.headers and prev_table.headers:
                        s_header = 0.90

                    if prev_table.rows and current.rows:
                        fp_prev = self._calc_column_fingerprints(prev_table.rows[-3:], col_prev)
                        fp_curr = self._calc_column_fingerprints(current.rows[:3], col_curr)
                        matching = sum(1 for p, c in zip(fp_prev, fp_curr) if p == c or p == "unknown" or c == "unknown")
                        s_type = matching / max(1, col_prev)
                    else:
                        s_type = 0.5

                    s_hint = 0.5
                    raw_combined = (current.raw_content + " " + " ".join(current.headers)).lower()
                    if any(k in raw_combined for k in ("续表", "（续）", "(续)", "continued", "cont.")):
                        s_hint = 1.0
                    elif prev_table.bbox and current.bbox and prev_table.bbox[3] > 700 and current.bbox[1] < 300:
                        s_hint = 0.9

                    confidence = 0.40 * s_header + 0.35 * s_type + 0.25 * s_hint
                    if confidence >= 0.80:
                        current.headers = prev_table.headers
                        current.is_cross_page = True
                        current.stitch_confidence = round(confidence, 2)
                        current.page_range = prev_table.page_range + [current.display_page]
                        current.html_content = self._render_html_table(current.headers, current.rows)
                        current.markdown_content = self._render_markdown_table(current.headers, current.rows)

            result.append(current)
            prev_table = current
        return result

    def _split_if_oversized(self, table: ParsedTableBlock, max_budget_tokens: int = 800) -> List[ParsedTableBlock]:
        """基于 Token 预算自适应切分超长表格，每个子表完整继承主表头与溯源元数据"""
        if not table.rows:
            return [table]
        full_tokens = count_tokens(table.markdown_content or table.html_content)
        if full_tokens <= max_budget_tokens:
            return [table]

        header_tokens = count_tokens(" | ".join(table.headers) + "\n") if table.headers else 0
        parts_rows: List[List[List[str]]] = []
        current_rows: List[List[str]] = []
        current_tokens = header_tokens

        for row in table.rows:
            row_tokens = max(1, count_tokens(" | ".join(row) + "\n"))
            if current_tokens + row_tokens > max_budget_tokens and current_rows:
                parts_rows.append(current_rows)
                current_rows, current_tokens = [row], header_tokens + row_tokens
            else:
                current_rows.append(row)
                current_tokens += row_tokens
        if current_rows:
            parts_rows.append(current_rows)

        total_parts = len(parts_rows)
        return [self._build_sub_block(table, sub_rows, idx, total_parts) for idx, sub_rows in enumerate(parts_rows, start=1)]

    def _build_sub_block(
        self, parent: ParsedTableBlock, sub_rows: List[List[str]], part_idx: int, total_parts: int = 1,
    ) -> ParsedTableBlock:
        return parent.model_copy(update={
            "table_id": f"{parent.table_id}_p{part_idx}",
            "rows": sub_rows,
            "html_content": self._render_html_table(parent.headers, sub_rows),
            "markdown_content": self._render_markdown_table(parent.headers, sub_rows),
            "semantic_summary": "",
            "is_split_part": True,
            "part_index": part_idx,
            "total_parts": total_parts,
        })


table_stitching_service = TableStitchingService()
