"""src/rag_kb/utils/oss.py —— 腾讯云 COS 对象存储统一工具：私有桶上传、流式下载、删除与临时签名。"""

import hashlib
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote, urlparse
from qcloud_cos import CosConfig, CosS3Client
from rag_kb.core.config import settings
from rag_kb.core.resilience import retry_on_transient


class TencentCOSService:
    """腾讯云 COS 真实对象存储管理封装（基于官方 cos-python-sdk-v5）"""

    def __init__(self) -> None:
        self._client: Optional[CosS3Client] = None
        self._client_cfg_key: Optional[Tuple[str, str, str, str]] = None

    @property
    def secret_id(self) -> str:
        return settings.COS_SECRET_ID.strip()

    @property
    def secret_key(self) -> str:
        return settings.COS_SECRET_KEY.strip()

    @property
    def region(self) -> str:
        return settings.COS_REGION.strip()

    @property
    def bucket_name(self) -> str:
        return settings.COS_BUCKET.strip()

    @property
    def endpoint(self) -> str:
        return f"cos.{self.region}.myqcloud.com" if self.region else ""

    def get_client(self) -> CosS3Client:
        """获取或初始化原生 CosS3Client 客户端（凭据缺失 Fail-Fast，严禁本地降级）"""
        cfg_key = (self.secret_id, self.secret_key, self.region, self.bucket_name)
        if self._client is not None and self._client_cfg_key == cfg_key:
            return self._client

        if not self.secret_id or "*" in self.secret_id:
            raise RuntimeError("【腾讯云 COS 错误】未配置有效的 COS_SECRET_ID，严禁本地降级！")
        if not self.secret_key or "*" in self.secret_key:
            raise RuntimeError("【腾讯云 COS 错误】未配置有效的 COS_SECRET_KEY，严禁本地降级！")
        if not self.region or "*" in self.region:
            raise RuntimeError("【腾讯云 COS 错误】未配置有效的 COS_REGION，严禁本地降级！")
        if not self.bucket_name or "*" in self.bucket_name:
            raise RuntimeError("【腾讯云 COS 错误】未配置有效的 COS_BUCKET，严禁本地降级！")

        config = CosConfig(
            Region=self.region,
            SecretId=self.secret_id,
            SecretKey=self.secret_key,
            Scheme="https",
        )
        # 禁用 SDK 内置隐式重试，统一交由 core.resilience.retry_on_transient 执行指数退避与 4xx Fail-Fast
        self._client = CosS3Client(config, retry=0)
        self._client_cfg_key = cfg_key
        return self._client

    @staticmethod
    def calculate_sha256(content: bytes) -> str:
        """计算二进制字节流的 SHA-256 哈希字符串"""
        return hashlib.sha256(content).hexdigest()

    def build_key(self, prefix: str, file_name: str, doc_id: Optional[str] = None) -> str:
        """构造结构化的 COS Object Key"""
        clean_prefix = prefix.strip("/")
        if doc_id:
            return f"{clean_prefix}/{doc_id}/{file_name}"
        return f"{clean_prefix}/{file_name}"

    def build_document_key(self, department: str, sha256: str, file_name: str) -> str:
        """构造原始文档归档 key"""
        dept_clean = department.strip("/").replace("/", "_") or "general"
        return f"{settings.COS_KEY_PREFIX}/raw/{dept_clean}/{sha256[:8]}_{file_name}"

    def _is_own_bucket_url(self, url: str) -> bool:
        """基于当前配置的 bucket 与 region 判断 URL 是否指向本实例私有桶"""
        if not self.bucket_name or not self.region:
            return False
        host = (urlparse(url).hostname or "").lower()
        return host == f"{self.bucket_name.lower()}.cos.{self.region.lower()}.myqcloud.com"

    def normalize_key(self, target_key_or_url: str) -> str:
        """统一剥离本实例 COS 完整域名前缀与查询串，并对 URL 编码路径解码，返回标准 Object Key"""
        raw = (target_key_or_url or "").strip()
        if raw.startswith(("http://", "https://")) and self._is_own_bucket_url(raw):
            return unquote(urlparse(raw).path).lstrip("/")
        return raw.lstrip("/")

    def get_object_url(self, target_key_or_url: str) -> str:
        """通过官方 SDK 生成对象标准 HTTPS 访问地址（不含临时签名）"""
        client = self.get_client()
        clean_key = self.normalize_key(target_key_or_url)
        return client.get_object_url(Bucket=self.bucket_name, Key=clean_key)

    def upload_bytes(self, file_bytes: bytes, target_key: str, content_type: Optional[str] = None) -> str:
        """上传二进制内容到腾讯云 COS，返回标准 Object Key"""
        client = self.get_client()
        clean_key = target_key.lstrip("/")
        kwargs: Dict[str, Any] = {}
        if content_type:
            kwargs["ContentType"] = content_type

        @retry_on_transient(service_name="TencentCOS.upload_bytes")
        def _put():
            return client.put_object(Bucket=self.bucket_name, Body=file_bytes, Key=clean_key, **kwargs)

        _put()
        return clean_key

    def upload_file(self, file_path_or_bytes: Any, target_key: str, content_type: Optional[str] = None) -> str:
        """上传文件（支持本地路径或 bytes）到腾讯云 COS"""
        if isinstance(file_path_or_bytes, bytes):
            return self.upload_bytes(file_path_or_bytes, target_key, content_type)

        path = Path(file_path_or_bytes)
        if not path.exists():
            raise FileNotFoundError(f"【腾讯云 COS 上传错误】待上传本地文件不存在: {path}")
        return self.upload_bytes(path.read_bytes(), target_key, content_type)

    def head_object(self, target_key_or_url: str) -> Dict[str, Any]:
        """获取腾讯云 COS 对象元数据（含 Content-Length、Content-Type、ETag 等）"""
        client = self.get_client()
        clean_key = self.normalize_key(target_key_or_url)

        @retry_on_transient(service_name="TencentCOS.head_object")
        def _head():
            return client.head_object(Bucket=self.bucket_name, Key=clean_key)

        return dict(_head())

    def delete_object(self, target_key_or_url: str) -> None:
        """删除腾讯云 COS 指定对象"""
        client = self.get_client()
        clean_key = self.normalize_key(target_key_or_url)

        @retry_on_transient(service_name="TencentCOS.delete_object")
        def _delete():
            return client.delete_object(Bucket=self.bucket_name, Key=clean_key)

        _delete()

    def signed_url(self, target_key_or_url: str, expires: Optional[int] = None) -> str:
        """通过官方 SDK 为指定 COS Object Key 生成带有效期的预签名下载 URL（默认 2 小时）"""
        client = self.get_client()
        clean_key = self.normalize_key(target_key_or_url)
        exp = int(expires or settings.COS_SIGNED_URL_EXPIRES)
        return client.get_presigned_download_url(Bucket=self.bucket_name, Key=clean_key, Expired=exp)

    def ensure_signed_url(self, target_key_or_url: str, expires: Optional[int] = None) -> str:
        """统一将未签名的本实例私有桶 URL 或相对 Object Key 转换为带有效期的临时 HTTPS 签名链接"""
        raw = (target_key_or_url or "").strip()
        if not raw:
            raise ValueError("【腾讯云 COS 签名错误】待签名的路径或链接不能为空！")
        if raw.startswith("data:"):
            return raw
        if raw.startswith(("http://", "https://")):
            query_lower = (urlparse(raw).query or "").lower()
            already_signed = any(
                k in query_lower
                for k in ("q-signature=", "q-sign-algorithm=", "sign=")
            )
            if self._is_own_bucket_url(raw) and not already_signed:
                return self.signed_url(raw, expires=expires)
            return raw
        return self.signed_url(raw, expires=expires)

    def get_object_stream(
        self,
        target_path_or_url: str,
        chunk_size: int = 65536,
        byte_range: Optional[Tuple[Optional[int], Optional[int]]] = None,
    ):
        """
        从腾讯云 COS 纯内存分块流式拉取对象，返回二进制生成器、Content-Length 与干净 Object Key。
        支持 HTTP Range 分片读取，保障大体积 PDF 原生秒开，零临时落盘。
        """
        client = self.get_client()
        clean_key = self.normalize_key(target_path_or_url)
        kwargs: Dict[str, Any] = {}
        if byte_range is not None:
            start, end = byte_range
            if start is not None and end is not None:
                kwargs["Range"] = f"bytes={start}-{end}"
            elif start is not None:
                kwargs["Range"] = f"bytes={start}-"
            elif end is not None:
                kwargs["Range"] = f"bytes=-{end}"

        @retry_on_transient(service_name="TencentCOS.get_object")
        def _get():
            return client.get_object(Bucket=self.bucket_name, Key=clean_key, **kwargs)

        resp = _get()
        body = resp["Body"]
        raw_len = resp.get("Content-Length")
        content_length = int(raw_len) if raw_len is not None else len(body)

        def stream_generator():
            try:
                for chunk in body.get_stream(chunk_size=chunk_size):
                    if chunk:
                        yield chunk
            finally:
                raw_resp = getattr(body, "_rt", None)
                if raw_resp is not None:
                    raw_resp.close()

        return stream_generator(), content_length, clean_key

    def download_to_path(
        self,
        target_path_or_url: str,
        dest_path: Path | str,
        chunk_size: int = 65536,
    ) -> None:
        """同步分块流式下载 COS 对象到本地路径（供 asyncio.to_thread 整体卸载执行）"""
        stream_gen, _, _ = self.get_object_stream(target_path_or_url, chunk_size=chunk_size)
        try:
            first_chunk = next(stream_gen, None)
            with open(Path(dest_path), "wb") as f:
                if first_chunk:
                    f.write(first_chunk)
                for chunk in stream_gen:
                    f.write(chunk)
        finally:
            stream_gen.close()


oss_service = TencentCOSService()


# 模块顶层函数快捷导出
def get_client() -> CosS3Client:
    return oss_service.get_client()

def build_key(prefix: str, file_name: str, doc_id: Optional[str] = None) -> str:
    return oss_service.build_key(prefix, file_name, doc_id)

def build_document_key(department: str, sha256: str, file_name: str) -> str:
    return oss_service.build_document_key(department, sha256, file_name)

def get_object_url(target_key_or_url: str) -> str:
    return oss_service.get_object_url(target_key_or_url)

def upload_file(file_path_or_bytes: Any, target_key: str, content_type: Optional[str] = None) -> str:
    return oss_service.upload_file(file_path_or_bytes, target_key, content_type)

def upload_bytes(file_bytes: bytes, target_key: str, content_type: Optional[str] = None) -> str:
    return oss_service.upload_bytes(file_bytes, target_key, content_type)

def head_object(target_key_or_url: str) -> Dict[str, Any]:
    return oss_service.head_object(target_key_or_url)

def delete_object(target_key_or_url: str) -> None:
    return oss_service.delete_object(target_key_or_url)

def signed_url(target_key_or_url: str, expires: Optional[int] = None) -> str:
    return oss_service.signed_url(target_key_or_url, expires)

def ensure_signed_url(target_key_or_url: str, expires: Optional[int] = None) -> str:
    return oss_service.ensure_signed_url(target_key_or_url, expires)
