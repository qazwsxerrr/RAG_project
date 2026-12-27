"""src/rag_kb/utils/pdf.py —— PDFium 进程级全局互斥、页数探测与 Pillow PNG 渲染工具。

PDFium C 底层严禁跨线程并发调用：所有打开、读取、渲染与句柄释放均在
PDF_GLOBAL_LOCK 保护下同步完成，异步接口通过 asyncio.to_thread 卸载。
"""

import asyncio
import io
import threading
from pathlib import Path
from typing import Any, Tuple, Union

import pypdfium2 as pdfium

PDF_GLOBAL_LOCK = threading.Lock()


def _safe_close(resource: Any) -> None:
    if resource is not None:
        try:
            resource.close()
        except Exception:
            pass


def get_pdf_page_count_sync(pdf_source: Union[str, Path, bytes]) -> int:
    """在全局互斥锁内打开 PDF 并返回总页数，确保句柄安全释放。"""
    source: Union[str, bytes] = str(pdf_source) if isinstance(pdf_source, Path) else pdf_source
    with PDF_GLOBAL_LOCK:
        pdf_doc = None
        try:
            pdf_doc = pdfium.PdfDocument(source)
            return len(pdf_doc)
        finally:
            _safe_close(pdf_doc)


def render_pdf_page_png_sync(
    pdf_bytes: bytes,
    page_number_1based: int,
    scale: float = 2.0,
) -> Tuple[bytes, int]:
    """在全局互斥锁内渲染指定 PDF 页（1-based）并经 Pillow 编码为 PNG 字节流。"""
    with PDF_GLOBAL_LOCK:
        pdf_doc = None
        page = None
        bitmap = None
        pil_img = None
        try:
            pdf_doc = pdfium.PdfDocument(pdf_bytes)
            total_pages = len(pdf_doc)
            if page_number_1based < 1 or page_number_1based > total_pages:
                raise ValueError(f"页码超出范围 (1..{total_pages})")
            page = pdf_doc[page_number_1based - 1]
            bitmap = page.render(scale=scale)
            pil_img = bitmap.to_pil()
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG")
            return buf.getvalue(), total_pages
        finally:
            _safe_close(pil_img)
            _safe_close(bitmap)
            _safe_close(page)
            _safe_close(pdf_doc)


async def get_pdf_page_count(pdf_source: Union[str, Path, bytes]) -> int:
    """异步获取 PDF 总页数。"""
    return await asyncio.to_thread(get_pdf_page_count_sync, pdf_source)


async def render_pdf_page_png(
    pdf_bytes: bytes,
    page_number_1based: int,
    scale: float = 2.0,
) -> Tuple[bytes, int]:
    """异步渲染指定 PDF 页（1-based）为 PNG 字节流，返回 (png_bytes, total_pages)。"""
    return await asyncio.to_thread(render_pdf_page_png_sync, pdf_bytes, page_number_1based, scale)
