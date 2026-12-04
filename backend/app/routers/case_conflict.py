"""案例冲突复核接口：相似参考检索、发起复核、历史查询、重选与人工受理。

这些接口承载跨模块业务逻辑（相似案例 + 咨询登记 + 案例冲突复核单），
通用的列表/登记/动作仍走资源路由。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.case_conflict import CaseConflictService
from app.services.similar_case import SOURCE_CASE, SOURCE_INQUIRY

router = APIRouter(prefix="/api/feature/case-conflict", tags=["案例冲突复核"])

_VALID_SOURCE_TYPES = {SOURCE_INQUIRY, SOURCE_CASE}


class SearchPayload(BaseModel):
    inquiry_text: str = Field(min_length=2, max_length=1500)
    source_types: list[str] | None = None
    page: int = Field(default=1, ge=1)
    size: int = Field(default=10, ge=1, le=200)


class SubmitPayload(BaseModel):
    inquiry_text: str = Field(min_length=2, max_length=1500)
    selected_keys: list[str] = Field(min_length=2, max_length=2)
    owner: str = ""


class ReselectPayload(BaseModel):
    slot: str
    new_result_key: str


class ReviewPayload(BaseModel):
    conclusion: str = Field(min_length=1)


def _service() -> CaseConflictService:
    return CaseConflictService()


def _normalize_sources(source_types: list[str] | None) -> list[str] | None:
    if not source_types:
        return None
    invalid = [item for item in source_types if item not in _VALID_SOURCE_TYPES]
    if invalid:
        raise HTTPException(
            status_code=422,
            detail=f"来源类型只能是 {SOURCE_INQUIRY} 或 {SOURCE_CASE}，收到：{'、'.join(invalid)}",
        )
    return source_types


@router.post("/search")
def search_candidates(payload: SearchPayload) -> dict[str, Any]:
    """检索当前咨询的相似参考；只返回已确认证据，带稳定 result_key 与排名。"""
    source_types = _normalize_sources(payload.source_types)
    return _service().search_conflicts(
        payload.inquiry_text.strip(),
        source_types=source_types,
        page=payload.page,
        size=payload.size,
    )


@router.post("/submit")
def submit_conflict(payload: SubmitPayload) -> dict[str, Any]:
    """按客服选中的两份依据发起复核；同选择重复提交返回同一份复核单。"""
    source_types = None  # 选中键自带来源前缀，无需额外过滤
    entry, message = _service().submit_conflict(
        payload.inquiry_text.strip(),
        payload.selected_keys,
        owner=payload.owner,
    )
    if entry is None:
        raise HTTPException(status_code=422, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.get("/{conflict_id}")
def get_conflict(conflict_id: int) -> dict[str, Any]:
    """取已受理的历史冲突：当时依据快照、重选状态与当前可继续情况。"""
    detail = _service().get_conflict(conflict_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"案例冲突复核单 {conflict_id} 不存在或已归档")
    return detail


@router.post("/{conflict_id}/reselect")
def reselect_source(conflict_id: int, payload: ReselectPayload) -> dict[str, Any]:
    """对某一槽位按客服显式选择重选来源，不按最新排名自动替换。"""
    entry, message = _service().reselect_source(conflict_id, payload.slot, payload.new_result_key)
    if entry is None:
        raise HTTPException(status_code=422, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.post("/{conflict_id}/accept-review")
def accept_manual_review(conflict_id: int, payload: ReviewPayload) -> dict[str, Any]:
    """人工复核凭受理编号接单，核对两个主题与实际可继续的选中来源。"""
    entry, message = _service().accept_manual_review(conflict_id, payload.conclusion)
    if entry is None:
        raise HTTPException(status_code=422, detail=message)
    return {"ok": True, "message": message, "entry": entry, "来源核验": entry.get("来源核验")}
