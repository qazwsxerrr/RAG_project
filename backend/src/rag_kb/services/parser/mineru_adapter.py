import asyncio
import json
import logging
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit
import httpx

from rag_kb.core.config import settings
from rag_kb.core.network.egress import SSRFSecurityError
from rag_kb.core.network.http_pool import format_safe_upstream_meta, request_external
from rag_kb.utils.oss import oss_service
from rag_kb.utils.pdf import get_pdf_page_count

logger = logging.getLogger(__name__)
_PIPE_DELIM_RE = re.compile(r'^\s*\|(?:\s*:?-+:?\s*\|)+\s*$')


def _safe_url(url: str) -> str:
    """剥离查询参数（含签名/令牌），避免敏感信息写入日志或异常消息。"""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.scheme and parts.netloc else "<invalid-url>"


class MinerUParserAdapter:
    """MinerU 版面分析引擎适配器，产出 full.md / layout.json / {doc_id}_content_list.json / images/"""

    MINERU_SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls"}

    def __init__(self, base_parsed_dir: Optional[str] = None):
        self.base_parsed_dir = Path(base_parsed_dir or settings.DATA_PARSED_DIR)
        self.base_parsed_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _ensure_dirs_sync(doc_dir: Path, images_dir: Path) -> None:
        doc_dir.mkdir(parents=True, exist_ok=True)
        images_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _upload_local_file_sync(file_path: str, file_name: str, channel_label: str) -> str:
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"【{channel_label} 失败】未找到待解析文件: {file_path}，且未提供云端 file_url。")
        content_bytes = path.read_bytes()
        sha256 = oss_service.calculate_sha256(content_bytes)
        return oss_service.upload_file(content_bytes, f"rag_storage/temp_parse/{sha256[:8]}_{Path(file_name).name}")

    async def _ensure_signed_file_url(
        self, file_path: str, file_name: str, file_url: Optional[str], channel_label: str,
    ) -> tuple[str, str]:
        if not file_url:
            file_url = await asyncio.to_thread(self._upload_local_file_sync, file_path, file_name, channel_label)
        signed_url = await asyncio.to_thread(oss_service.ensure_signed_url, file_url, expires=7200)
        return file_url, signed_url

    async def _submit_mineru_task(
        self, endpoint: str, headers: Dict[str, str], payload: Dict[str, Any], channel_label: str,
    ) -> str:
        try:
            resp = await request_external("POST", endpoint, headers=headers, json=payload, timeout=30)
        except SSRFSecurityError:
            raise
        except Exception as e:
            raise RuntimeError(f"【{channel_label} 任务提交网络请求失败】: {type(e).__name__}") from None

        if resp.status_code != 200:
            raise RuntimeError(f"【{channel_label} 任务提交失败】HTTP {resp.status_code}{format_safe_upstream_meta(resp)}")
        try:
            res_data = resp.json()
        except ValueError:
            raise RuntimeError(f"【{channel_label} 任务提交失败】HTTP {resp.status_code} 返回非有效 JSON 载荷") from None
        if not isinstance(res_data, dict):
            raise RuntimeError(f"【{channel_label} 任务提交失败】上游返回非对象 JSON 载荷")
        if res_data.get("code") != 0:
            raise RuntimeError(f"【{channel_label} 任务提交失败】业务状态码异常{format_safe_upstream_meta(res_data)}")

        task_id = res_data.get("data", {}).get("task_id") if isinstance(res_data.get("data"), dict) else None
        if not task_id:
            raise RuntimeError(f"【{channel_label} 未返回有效的 task_id】{format_safe_upstream_meta(res_data)}")
        return task_id

    async def _poll_mineru_task(
        self, query_endpoint: str, headers: Dict[str, str], task_id: str, result_url_key: str, *,
        channel_label: str, max_wait_seconds: int, poll_interval: float,
        on_queue_state: Optional[Callable[[str, float], Awaitable[bool]]] = None,
    ) -> Optional[str]:
        start_time = time.monotonic()
        while True:
            if time.monotonic() - start_time > max_wait_seconds:
                raise TimeoutError(f"【{channel_label} 解析任务超时】task_id={task_id} 超过 {max_wait_seconds} 秒未完成。")
            await asyncio.sleep(poll_interval)
            try:
                poll_resp = await request_external("GET", query_endpoint, headers=headers, timeout=20)
            except SSRFSecurityError:
                raise
            except Exception:
                continue

            if poll_resp.status_code in (401, 403):
                raise RuntimeError(
                    f"【{channel_label} 鉴权失败】HTTP {poll_resp.status_code}{format_safe_upstream_meta(poll_resp)}: "
                    "请检查 MINERU_API_KEY 配置与账户额度"
                )
            if poll_resp.status_code == 404:
                raise RuntimeError(f"【{channel_label} 任务不存在】task_id={task_id} HTTP 404{format_safe_upstream_meta(poll_resp)}")
            if poll_resp.status_code != 200:
                continue

            try:
                poll_data = poll_resp.json()
            except ValueError:
                raise RuntimeError(f"【{channel_label} 任务轮询异常】task_id={task_id} 返回非有效 JSON 载荷") from None
            if not isinstance(poll_data, dict):
                raise RuntimeError(f"【{channel_label} 任务轮询异常】task_id={task_id} 返回非对象 JSON 载荷")
            if poll_data.get("code") != 0:
                raise RuntimeError(f"【{channel_label} 任务轮询异常】task_id={task_id}{format_safe_upstream_meta(poll_data)}")

            task_info = poll_data.get("data") if isinstance(poll_data.get("data"), dict) else {}
            state = task_info.get("state")
            if state == "done":
                result_url = task_info.get(result_url_key)
                if not result_url:
                    raise RuntimeError(f"【{channel_label} 任务完成但未返回 {result_url_key}】task_id={task_id}")
                return result_url
            if state == "failed":
                safe_meta = format_safe_upstream_meta({"code": task_info.get("err_code"), "trace_id": poll_data.get("trace_id")})
                raise RuntimeError(f"【{channel_label} 解析失败】task_id={task_id}{safe_meta}")
            if state in ("pending", "running", "converting", "waiting-file") and on_queue_state is not None:
                if await on_queue_state(state, time.monotonic() - start_time):
                    return None

    async def _download_result(self, url: str, timeout: float, label: str) -> httpx.Response:
        try:
            resp = await request_external("GET", url, timeout=timeout, allow_cross_origin_redirects=True)
            resp.raise_for_status()
            return resp
        except SSRFSecurityError:
            raise
        except httpx.HTTPStatusError as e:
            raise RuntimeError(f"【{label}下载失败】URL: {_safe_url(url)}, HTTP {e.response.status_code}") from None
        except Exception as e:
            raise RuntimeError(f"【{label}下载失败】URL: {_safe_url(url)}, 错误: {type(e).__name__}") from None

    @staticmethod
    def _extract_zip_sync(zip_temp_path: Path, doc_dir: Path, zip_bytes: bytes) -> None:
        try:
            zip_temp_path.write_bytes(zip_bytes)
            with zipfile.ZipFile(zip_temp_path, "r") as zf:
                zf.extractall(doc_dir)
        except Exception as e:
            raise RuntimeError(f"【MinerU 结果解压失败】ZIP 文件损坏或不合法: {e}") from e
        finally:
            if zip_temp_path.exists():
                zip_temp_path.unlink()

    @staticmethod
    def _inspect_local_file_sync(file_path: str) -> Optional[tuple[float, str]]:
        p = Path(file_path) if file_path else None
        return (p.stat().st_size / (1024 * 1024), p.suffix.lower()) if (p and p.exists() and p.is_file()) else None

    @staticmethod
    def _read_text_file_sync(file_path: str) -> str:
        try:
            return Path(file_path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return Path(file_path).read_text(encoding="gbk")
        except Exception as e:
            raise RuntimeError(f"【文本文件读取失败】: {e}") from e

    async def parse_document(
        self, doc_id: str, file_path: str, file_name: str, file_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """执行文档深度解析与结构化产出"""
        doc_dir = self.base_parsed_dir / doc_id
        await asyncio.to_thread(self._ensure_dirs_sync, doc_dir, doc_dir / "images")
        ext = Path(file_name).suffix.lower()

        if ext in self.MINERU_SUPPORTED_EXTENSIONS:
            if getattr(settings, "MINERU_PARSER_MODE", "auto").lower() == "agent":
                logger.info(f"[MinerU] 解析模式配置为 agent 极速模式，直接调用 Agent 解析接口 (doc_id={doc_id})")
                return await self._parse_document_via_agent_api(doc_id, file_path, file_name, file_url, doc_dir)
            return await self._parse_document_via_mineru_api(doc_id, file_path, file_name, file_url, doc_dir)
        if ext in (".md", ".markdown", ".txt", ".json"):
            return await self._parse_text_markdown_document(doc_id, file_path, file_name, doc_dir)
        raise ValueError(
            f"【不支持的文件格式】: {ext}。MinerU 官方 API 支持: {', '.join(sorted(self.MINERU_SUPPORTED_EXTENSIONS))}，原生支持: .md, .txt"
        )

    async def _parse_document_via_mineru_api(
        self, doc_id: str, file_path: str, file_name: str, file_url: Optional[str], doc_dir: Path,
    ) -> Dict[str, Any]:
        """调用官方 MinerU v4 云端 API 执行高精版面解析，支持自动降级至 Agent 通道"""
        api_key = settings.MINERU_API_KEY.strip()
        if not api_key:
            raise RuntimeError(
                "【未配置 MINERU_API_KEY】系统严格遵循真实调用原则，禁止 Mock 伪造。"
                "请在根目录 .env 文件中配置有效的 MINERU_API_KEY（前往 https://mineru.net/apiManage/docs 获取）。"
            )

        file_url, signed_file_url = await self._ensure_signed_file_url(file_path, file_name, file_url, "PDF 解析")
        api_base = settings.MINERU_API_URL.rstrip("/")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        payload = {
            "url": signed_file_url, "model_version": settings.MINERU_MODEL_VERSION or "vlm",
            "is_ocr": True, "enable_formula": True, "enable_table": True,
            "language": "ch", "data_id": doc_id,
        }
        task_id = await self._submit_mineru_task(f"{api_base}/extract/task", headers, payload, "MinerU API")

        async def _maybe_downgrade(state: str, elapsed: float) -> bool:
            parser_mode = getattr(settings, "MINERU_PARSER_MODE", "auto").lower()
            timeout_threshold = int(getattr(settings, "MINERU_V4_QUEUE_TIMEOUT_SECONDS", 30))
            if state in ("pending", "waiting-file") and parser_mode == "auto" and elapsed >= timeout_threshold:
                can_downgrade, reason = await self._check_agent_api_eligibility(file_path, file_name)
                if can_downgrade:
                    logger.warning(
                        f"[MinerU] 官方 v4 集群排队已持续 {elapsed:.1f}s (超过阈值 {timeout_threshold}s)，"
                        f"自动无缝降级切换至 Agent 极速解析通道 (task_id={task_id}, doc_id={doc_id})..."
                    )
                    return True
                logger.info(f"[MinerU] v4 集群排队已持续 {elapsed:.1f}s，但文档不满足 Agent 降级条件 ({reason})，继续等待 v4 队列...")
            return False

        full_zip_url = await self._poll_mineru_task(
            f"{api_base}/extract/task/{task_id}", headers, task_id, "full_zip_url",
            channel_label="MinerU API", max_wait_seconds=int(getattr(settings, "MINERU_TIMEOUT_SECONDS", 1200)),
            poll_interval=3, on_queue_state=_maybe_downgrade,
        )
        if full_zip_url is None:
            return await self._parse_document_via_agent_api(doc_id, file_path, file_name, file_url, doc_dir)

        zip_resp = await self._download_result(full_zip_url, timeout=120, label="MinerU 结果压缩包")
        await asyncio.to_thread(self._extract_zip_sync, doc_dir / f"{doc_id}_mineru_result.zip", doc_dir, zip_resp.content)
        normalized = await asyncio.to_thread(self._locate_mineru_outputs, doc_dir, doc_id)
        if not normalized:
            raise RuntimeError(f"【MinerU 产物校验失败】解压后的目录 {doc_dir} 中未能找到有效的 full.md 或 content_list.json。")
        return normalized

    async def _check_agent_api_eligibility(self, file_path: str, file_name: str) -> tuple[bool, str]:
        """检查文档是否满足 Agent 极速接口约束 (<=10MB, PDF <= 20页)"""
        info = await asyncio.to_thread(self._inspect_local_file_sync, file_path)
        if info is None:
            return False, "待解析文件不存在于本地，无法预检大小与页数，保持 v4 调度"
        file_size_mb, ext = info
        if file_size_mb > 10.0:
            return False, f"文件大小 {file_size_mb:.1f}MB > 10MB"
        if ext == ".pdf":
            try:
                page_count = await get_pdf_page_count(file_path)
                if page_count > 20:
                    return False, f"PDF 页数 {page_count}页 > 20页限制"
            except Exception as e:
                logger.debug(f"检查 PDF 页数失败，允许尝试降级: {e}")
        return True, "满足降级条件"

    async def _parse_document_via_agent_api(
        self, doc_id: str, file_path: str, file_name: str, file_url: Optional[str], doc_dir: Path,
    ) -> Dict[str, Any]:
        """调用官方 MinerU Agent 极速解析 API，规整产出 full.md / content_list.json / layout.json"""
        _, signed_file_url = await self._ensure_signed_file_url(file_path, file_name, file_url, "Agent 解析")
        agent_base = getattr(settings, "MINERU_AGENT_BASE_URL", "https://mineru.net/api/v1/agent").rstrip("/")
        headers = {"Content-Type": "application/json"}
        api_key = settings.MINERU_API_KEY.strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = {"url": signed_file_url, "language": "ch", "enable_table": True, "is_ocr": True, "enable_formula": True}
        task_id = await self._submit_mineru_task(f"{agent_base}/parse/url", headers, payload, "MinerU Agent API")
        markdown_url = await self._poll_mineru_task(
            f"{agent_base}/parse/{task_id}", headers, task_id, "markdown_url",
            channel_label="MinerU Agent API", max_wait_seconds=180, poll_interval=2,
        )
        md_resp = await self._download_result(markdown_url, timeout=60, label="MinerU Agent Markdown")
        artifacts = await asyncio.to_thread(self._build_content_list_and_artifacts, md_resp.text, doc_id, file_name, doc_dir)
        artifacts["parse_channel"] = "agent"
        return artifacts

    async def _parse_text_markdown_document(
        self, doc_id: str, file_path: str, file_name: str, doc_dir: Path,
    ) -> Dict[str, Any]:
        """解析 Markdown / 纯文本类原生技术文档（严禁伪造像素坐标与虚构切图路径）"""
        raw_text = await asyncio.to_thread(self._read_text_file_sync, file_path)
        return await asyncio.to_thread(self._build_content_list_and_artifacts, raw_text, doc_id, file_name, doc_dir)

    def _build_content_list_and_artifacts(
        self, raw_text: str, doc_id: str, file_name: str, doc_dir: Path,
    ) -> Dict[str, Any]:
        """结构化提取原生 Markdown/文本图元（流式文本 bbox 与无截图表格 img_path 必须为 None）"""
        content_list: List[Dict[str, Any]] = []
        lines = raw_text.splitlines()
        current_heading = ""
        buffer_text: List[str] = []
        buffer_start_line = 1
        in_html_table = in_pipe_table = in_code = False
        table_lines: List[str] = []
        code_lines: List[str] = []
        table_start_line = code_start_line = 1

        def append_table(body: str, start: int, end: int) -> None:
            content_list.append({
                "type": "table", "table_body": body, "heading": current_heading,
                "page_idx": 0, "line_number": start, "line_range": [start, end],
                "bbox": None, "img_path": None,
            })

        def flush_buffer(end_line: int) -> None:
            nonlocal buffer_text
            if buffer_text:
                full_block = "\n".join(buffer_text).strip()
                if full_block:
                    content_list.append({
                        "type": "text", "text": full_block, "heading": current_heading,
                        "page_idx": 0, "line_number": buffer_start_line,
                        "line_range": [buffer_start_line, end_line], "bbox": None,
                    })
                buffer_text = []

        def flush_pipe_table(end_line: int) -> None:
            nonlocal buffer_text, buffer_start_line, table_lines
            has_delimiter = any(_PIPE_DELIM_RE.match(tl) for tl in table_lines)
            pipe_rows = [tl for tl in table_lines if tl.strip().startswith("|") and not _PIPE_DELIM_RE.match(tl)]
            col_counts = [len(r.split("|")[1:-1]) for r in pipe_rows]
            is_pipe_table = len(col_counts) >= 2 and all(c >= 2 for c in col_counts) and len(set(col_counts)) == 1
            if len(table_lines) >= 2 and (has_delimiter or is_pipe_table):
                append_table("\n".join(table_lines), table_start_line, end_line)
            else:
                if not buffer_text:
                    buffer_start_line = table_start_line
                buffer_text.extend(table_lines)
            table_lines = []

        for l_idx, line in enumerate(lines, start=1):
            if line.strip().startswith("```"):
                if not in_code:
                    flush_buffer(l_idx - 1)
                    in_code, code_start_line, code_lines = True, l_idx, [line]
                else:
                    code_lines.append(line)
                    in_code = False
                    content_list.append({
                        "type": "code", "text": "\n".join(code_lines), "heading": current_heading,
                        "page_idx": 0, "line_number": code_start_line,
                        "line_range": [code_start_line, l_idx], "bbox": None,
                    })
                    code_lines = []
                continue
            if in_code:
                code_lines.append(line)
                continue

            if not in_html_table and not in_pipe_table and re.search(r'^\s*<table\b', line, re.IGNORECASE):
                flush_buffer(l_idx - 1)
                in_html_table, table_start_line, table_lines = True, l_idx, [line]
                if "</table>" in line.lower():
                    in_html_table = False
                    append_table("\n".join(table_lines), table_start_line, l_idx)
                    table_lines = []
                continue
            if in_html_table:
                table_lines.append(line)
                if "</table>" in line.lower():
                    in_html_table = False
                    append_table("\n".join(table_lines), table_start_line, l_idx)
                    table_lines = []
                continue

            if not in_pipe_table and not in_html_table and line.strip().startswith("|") and line.strip().endswith("|"):
                flush_buffer(l_idx - 1)
                in_pipe_table, table_start_line, table_lines = True, l_idx, [line]
                continue
            if in_pipe_table:
                if line.strip().startswith("|"):
                    table_lines.append(line)
                    continue
                in_pipe_table = False
                flush_pipe_table(l_idx - 1)

            if line.strip().startswith("#"):
                flush_buffer(l_idx - 1)
                level = len(line) - len(line.lstrip("#"))
                heading_text = line.lstrip("#").strip()
                current_heading = heading_text
                content_list.append({
                    "type": "heading", "text": heading_text, "text_level": level,
                    "page_idx": 0, "line_number": l_idx, "line_range": [l_idx, l_idx], "bbox": None,
                })
                continue

            img_match = re.search(r'!\[(.*?)\]\((.*?)\)', line)
            html_img_match = re.search(r'<img\b[^>]*>', line, re.IGNORECASE) if not img_match else None
            if img_match or html_img_match:
                if img_match:
                    alt_text, img_src = img_match.group(1), img_match.group(2)
                    img_start, img_end = img_match.span()
                else:
                    tag_str = html_img_match.group(0)
                    src_m = re.search(r'src=["\']([^"\']+)["\']', tag_str, re.IGNORECASE)
                    alt_m = re.search(r'alt=["\']([^"\']*)["\']', tag_str, re.IGNORECASE)
                    img_src, alt_text = (src_m.group(1) if src_m else ""), (alt_m.group(1) if alt_m else "")
                    img_start, img_end = html_img_match.span()

                pre_text, post_text = line[:img_start].strip(), line[img_end:].strip()
                if pre_text:
                    if not buffer_text:
                        buffer_start_line = l_idx
                    buffer_text.append(pre_text)
                flush_buffer(l_idx)
                content_list.append({
                    "type": "image", "alt": alt_text, "img_path": img_src, "heading": current_heading,
                    "page_idx": 0, "line_number": l_idx, "line_range": [l_idx, l_idx], "bbox": None,
                })
                if post_text:
                    buffer_start_line, buffer_text = l_idx, [post_text]
                continue

            if not buffer_text:
                buffer_start_line = l_idx
            buffer_text.append(line)

        if in_pipe_table and table_lines:
            flush_pipe_table(len(lines))
        elif in_html_table and table_lines:
            append_table("\n".join(table_lines), table_start_line, len(lines))
        flush_buffer(len(lines))

        full_md_path = doc_dir / "full.md"
        content_list_path = doc_dir / f"{doc_id}_content_list.json"
        layout_path = doc_dir / "layout.json"
        full_md_path.write_text(raw_text, encoding="utf-8")
        content_list_path.write_text(json.dumps(content_list, ensure_ascii=False, indent=2), encoding="utf-8")
        layout_tree = {
            "doc_id": doc_id, "file_name": file_name, "format": "markdown_text",
            "total_elements": len(content_list), "total_lines": len(lines),
        }
        layout_path.write_text(json.dumps(layout_tree, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "doc_id": doc_id, "doc_dir": str(doc_dir), "full_md_path": str(full_md_path),
            "content_list_path": str(content_list_path), "layout_path": str(layout_path),
            "content_list": content_list,
        }

    def _locate_mineru_outputs(self, doc_dir: Path, doc_id: str) -> Optional[Dict[str, Any]]:
        """定位 MinerU 输出物并规整至 data/parsed/{doc_id}/（full.md / layout.json / content_list.json / images/）"""
        json_candidates = list({p.resolve(): p for p in list(doc_dir.rglob("*_content_list.json")) + list(doc_dir.rglob("content_list.json"))}.values())
        md_candidates = list({m.resolve(): m for m in doc_dir.rglob("*.md") if m.name not in ("full.enhanced.md", "README.md")}.values())
        md_candidates.sort(key=lambda x: 0 if x.name == "full.md" else 1)
        if not json_candidates or not md_candidates:
            return None

        standard_full_md = doc_dir / "full.md"
        standard_content_list = doc_dir / f"{doc_id}_content_list.json"
        standard_images_dir = doc_dir / "images"
        standard_images_dir.mkdir(parents=True, exist_ok=True)
        if md_candidates[0].resolve() != standard_full_md.resolve():
            shutil.copy2(md_candidates[0], standard_full_md)

        cl = json.loads(json_candidates[0].read_text(encoding="utf-8"))
        for img_file in doc_dir.rglob("*.*"):
            if img_file.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") and img_file.parent.resolve() != standard_images_dir.resolve():
                dest = standard_images_dir / img_file.name
                if not dest.exists():
                    shutil.copy2(img_file, dest)
        for item in cl:
            if item.get("type") in ("image", "table"):
                p = item.get("img_path")
                if p and not p.startswith(("http://", "https://")):
                    img_name = Path(p).name
                    if (standard_images_dir / img_name).exists():
                        item["img_path"] = f"images/{img_name}"

        standard_content_list.write_text(json.dumps(cl, ensure_ascii=False, indent=2), encoding="utf-8")
        standard_layout = doc_dir / "layout.json"
        layout_candidates = [
            l for l in (
                list(doc_dir.rglob("layout.json")) + list(doc_dir.rglob("*_middle.json"))
                + list(doc_dir.rglob("middle.json")) + list(doc_dir.rglob("*_model.json"))
            )
            if l.resolve() != standard_layout.resolve()
        ]
        if layout_candidates:
            shutil.copy2(layout_candidates[0], standard_layout)
        elif not standard_layout.exists():
            standard_layout.write_text(json.dumps({"doc_id": doc_id, "total_elements": len(cl), "pages": 1}, indent=2), encoding="utf-8")

        return {
            "doc_id": doc_id, "doc_dir": str(doc_dir), "full_md_path": str(standard_full_md),
            "content_list_path": str(standard_content_list), "layout_path": str(standard_layout),
            "content_list": cl, "parse_channel": "v4",
        }


mineru_adapter = MinerUParserAdapter()
