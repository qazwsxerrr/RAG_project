"""backend/src/rag_kb/api/admin/schemas.py —— 极简权限治理控制面请求模型（extra='forbid' 自动拦截越权字段）。"""

from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field


class UpsertPositionReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    positionCode: str = Field(..., min_length=1, max_length=50)
    positionName: str = Field(..., min_length=1, max_length=100)
    rankOrder: int = Field(default=20, ge=0, le=9999)
    defaultClearanceLevel: int = Field(..., ge=1, le=4)
    description: Optional[str] = None
    reason: Optional[str] = None


class UpsertRoleReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roleCode: str = Field(..., min_length=1, max_length=50)
    roleName: str = Field(..., min_length=1, max_length=100)
    maxScope: str = Field(..., min_length=1, max_length=20)
    permissions: List[str] = Field(default_factory=list)
    allowedPositions: Optional[List[str]] = None
    reason: Optional[str] = None


class CreateUserAssignmentReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roleCode: str = Field(..., min_length=1, max_length=50)
    scope: str = Field(..., min_length=1, max_length=20)  # ACL_ONLY | DEPARTMENT | ORG
    departmentId: Optional[str] = None
    expiresAt: Optional[datetime] = None
    reason: Optional[str] = None


class CreateKbReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = None
    ownerDepartmentId: Optional[str] = None
    ownerDeptPath: Optional[str] = None
    visibility: str = "DEPARTMENT"
    minClassificationLevel: int = Field(default=1, ge=1, le=4)
    defaultDocLevel: int = Field(default=2, ge=1, le=4)
    maxDocLevel: int = Field(default=4, ge=1, le=4)
    reason: Optional[str] = None


class UpdateKbReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = None
    description: Optional[str] = None
    visibility: Optional[str] = None
    minClassificationLevel: Optional[int] = Field(default=None, ge=1, le=4)
    defaultDocLevel: Optional[int] = Field(default=None, ge=1, le=4)
    maxDocLevel: Optional[int] = Field(default=None, ge=1, le=4)
    status: Optional[str] = None
    reason: Optional[str] = None


class CreateKbGrantReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subjectType: str
    subjectId: str = Field(..., min_length=1, max_length=128)
    subjectDepartmentId: Optional[str] = None
    includeSubDepts: bool = False
    action: str
    effect: str = "ALLOW"
    expiresAt: Optional[datetime] = None
    reason: Optional[str] = None


class RevokeUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ttl_seconds: Optional[int] = Field(default=None, ge=600, le=604800)
    reason: Optional[str] = Field(default=None, max_length=200)
