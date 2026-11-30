"""请求 / 响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

Role = Literal["father", "mother"]
Gender = Literal["M", "F"]


# ---- 人物 ----------------------------------------------------------------
class PersonCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, examples=["张三"])
    gender: Gender = Field(description="M=男, F=女")


class Person(BaseModel):
    id: int
    name: str
    gender: Gender


# ---- 父母来源记载 --------------------------------------------------------
class ParentRecordCreate(BaseModel):
    person_id: int = Field(description="子女（被记载人）ID")
    parent_id: int = Field(description="候选父/母 ID")
    role: Role = Field(description="father=生父位, mother=生母位，分开录入")
    source_code: str = Field(min_length=1, max_length=100, description="来源编号，如 谱A/档案号")

    @field_validator("source_code")
    @classmethod
    def _strip_source(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("source_code 不能为空")
        return v


class ParentRecord(BaseModel):
    id: int
    person_id: int
    parent_id: int
    role: Role
    source_code: str


# ---- 编辑确认 ------------------------------------------------------------
class ConfirmationCreate(BaseModel):
    person_id: int = Field(description="子女 ID")
    role: Role
    parent_id: int = Field(description="要确认的父/母 ID（必须已有来源记载）")


class Confirmation(BaseModel):
    id: int
    person_id: int
    role: Role
    parent_id: int
    source_record_id: int


# ---- 核谱结果 ------------------------------------------------------------
class UsedRecord(BaseModel):
    slot: tuple[int, Role] = Field(description="槽位：(子女ID, 角色)")
    parent_id: int
    record_ids: list[int] = Field(description="该边保留的全部来源记载 ID")
    source_codes: list[str]
    score: int = Field(description="支持该边的来源记载条数")
    confirmed: bool


class TieAlternative(BaseModel):
    slot: tuple[int, Role]
    options: list[int] = Field(description="并列最优解在该槽位出现过的 parent_id")
    can_leave_empty: bool = Field(description="并列最优解中是否存在该槽位留空的情况")


class ReconcileResult(BaseModel):
    feasible: bool = Field(description="是否存在合法谱（含已确认项的约束）")
    max_total_score: int = Field(description="保留来源记载总条数（目标值）")
    retained_record_count: int
    best_tree: list[UsedRecord] = Field(description="一张保留来源记录最多的谱")
    used_record_ids: list[int] = Field(description="该谱实际使用的全部来源记载 ID")
    tie_slots: list[TieAlternative] = Field(
        description="并列最优谱存在分歧的槽位及可能人选"
    )
    confirmed_edges: list[UsedRecord] = Field(description="重算时被强制保留的已确认项")
    slot_count: int = Field(description="全谱当前槽位总数（上限 12）")
    max_slots: int
    max_candidates_per_slot: int


class ErrorBody(BaseModel):
    detail: str


class Message(BaseModel):
    detail: str
