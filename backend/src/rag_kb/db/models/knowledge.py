"""src/rag_kb/db/models/knowledge.py —— 知识库、ACL、文档、审核图元与三路混合索引切片 ORM 模型。"""

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional
from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, SmallInteger, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from rag_kb.db.base import Base
from rag_kb.db.models.org_authz import _created_col, _updated_col


class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_knowledge_bases_tenant_id"),
        UniqueConstraint("tenant_id", "name", name="uq_knowledge_bases_tenant_name"),
        ForeignKeyConstraint(["tenant_id", "owner_department_id"], ["sys_departments.tenant_id", "sys_departments.id"], name="fk_kb_owner_dept"),
        CheckConstraint("visibility IN ('PUBLIC', 'DEPARTMENT', 'RESTRICTED')", name="chk_kb_visibility"),
        CheckConstraint("status IN ('ACTIVE', 'ARCHIVED')", name="chk_kb_status"),
        CheckConstraint("min_classification_level BETWEEN 1 AND 4 AND default_doc_level BETWEEN 1 AND 4 AND max_doc_level BETWEEN 1 AND 4 AND min_classification_level <= default_doc_level AND default_doc_level <= max_doc_level", name="chk_kb_classification_range"),
        CheckConstraint("visibility <> 'PUBLIC' OR (min_classification_level = 1 AND default_doc_level = 1 AND max_doc_level = 1)", name="chk_kb_public_only_l1"),
        Index("idx_knowledge_bases_tenant_vis_dept", "tenant_id", "status", "visibility", "owner_dept_path"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant", index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner_department_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    owner_dept_path: Mapped[str] = mapped_column(String(255), nullable=False)
    visibility: Mapped[str] = mapped_column(String(20), nullable=False, default="DEPARTMENT")
    min_classification_level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2)
    default_doc_level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2)
    max_doc_level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=4)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    created_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = _created_col()
    updated_at: Mapped[datetime] = _updated_col()

    grants = relationship("KbGrant", back_populates="knowledge_base", cascade="all, delete-orphan")


class KbGrant(Base):
    __tablename__ = "kb_grants"
    __table_args__ = (
        UniqueConstraint("tenant_id", "kb_id", "subject_type", "subject_id", "action", "effect", name="uq_kb_grants_rule"),
        CheckConstraint("subject_type IN ('USER', 'DEPARTMENT', 'ROLE')", name="chk_kb_grants_subject_type"),
        CheckConstraint(
            "action IN ('kb:retrieve', 'doc:upload', 'doc:review', 'doc:delete', 'kb:manage')",
            name="chk_kb_grants_action",
        ),
        CheckConstraint("effect IN ('ALLOW', 'DENY')", name="chk_kb_grants_effect"),
        ForeignKeyConstraint(["tenant_id", "kb_id"], ["knowledge_bases.tenant_id", "knowledge_bases.id"], ondelete="CASCADE", name="fk_kb_grants_tenant_kb"),
        Index("idx_kb_grants_lookup", "tenant_id", "kb_id", "action", "effect"),
        Index("idx_kb_grants_subject", "tenant_id", "subject_type", "subject_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant")
    kb_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    subject_type: Mapped[str] = mapped_column(String(20), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    subject_dept_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    include_sub_depts: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    effect: Mapped[str] = mapped_column(String(10), nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    granted_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = _created_col()

    knowledge_base = relationship("KnowledgeBase", back_populates="grants")


class Document(Base):
    __tablename__ = "rag_documents"
    __table_args__ = (
        CheckConstraint("classification_level BETWEEN 1 AND 4", name="chk_rag_documents_classification_level"),
        ForeignKeyConstraint(["tenant_id", "kb_id"], ["knowledge_bases.tenant_id", "knowledge_bases.id"], name="fk_rag_documents_tenant_kb"),
        Index("idx_rag_documents_tenant_kb_level", "tenant_id", "kb_id", "classification_level"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant", index=True)
    kb_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    classification_level: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    created_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    raw_oss_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    enhanced_md_oss_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    department_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("sys_departments.id"), nullable=False, index=True)
    department_path: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    tags: Mapped[List[str]] = mapped_column(JSONB, default=list)
    title_embedding: Mapped[Optional[List[float]]] = mapped_column(Vector(1024), nullable=True)
    overall_status: Mapped[str] = mapped_column(String(32), default="running", index=True)
    current_step_index: Mapped[int] = mapped_column(Integer, default=1)
    pipeline_steps: Mapped[List[dict]] = mapped_column(JSONB, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _created_col()
    updated_at: Mapped[datetime] = _updated_col()

    department_rel = relationship("Department", back_populates="documents")
    chunks = relationship("DocumentChunk", back_populates="document", cascade="all, delete-orphan")
    review_items = relationship("DocumentReviewItem", back_populates="document", cascade="all, delete-orphan")


class DocumentReviewItem(Base):
    __tablename__ = "rag_document_reviews"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("rag_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    page_idx: Mapped[int] = mapped_column(Integer, nullable=False)
    display_page: Mapped[int] = mapped_column(Integer, nullable=False)
    line_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    asset_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    raw_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    vlm_description: Mapped[str] = mapped_column(Text, nullable=False)
    user_description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    remark: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    created_at: Mapped[datetime] = _created_col()
    updated_at: Mapped[datetime] = _updated_col()

    document = relationship("Document", back_populates="review_items")


class DocumentChunk(Base):
    __tablename__ = "rag_document_chunks"
    __table_args__ = (Index("idx_chunks_dept_doc", "department_path", "document_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("rag_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_label: Mapped[str] = mapped_column(String(64), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    is_code: Mapped[bool] = mapped_column(Boolean, default=False)
    is_table: Mapped[bool] = mapped_column(Boolean, default=False)
    table_html: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    dense_embedding: Mapped[List[float]] = mapped_column(Vector(1024), nullable=False)
    sparse_vector: Mapped[Dict[str, float]] = mapped_column(JSONB, nullable=False)
    tsv_content: Mapped[Any] = mapped_column(TSVECTOR, nullable=False)
    page_idx: Mapped[int] = mapped_column(Integer, nullable=False)
    bbox: Mapped[List[int]] = mapped_column(JSONB, default=list)
    breadcrumb: Mapped[List[str]] = mapped_column(JSONB, default=list)
    asset_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    department_path: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    created_at: Mapped[datetime] = _created_col()

    document = relationship("Document", back_populates="chunks")
