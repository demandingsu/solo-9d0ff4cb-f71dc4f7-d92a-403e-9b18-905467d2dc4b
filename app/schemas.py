"""请求 / 响应 Pydantic 模型。

年份一律为整数，时段统一采用半开区间 ``[start_year, end_year)``：
起年算在内，止年不算。
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

Gender = Literal["M", "F"]


# ---- 人物 ----------------------------------------------------------------
class PersonCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, examples=["张三"])
    gender: Gender = Field(description="M=男, F=女（嗣父/生父均须为男性）")

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name 不能为空")
        return v


class Person(BaseModel):
    id: int
    name: str
    gender: Gender


# ---- 入嗣记载 ------------------------------------------------------------
class AdoptionCreate(BaseModel):
    person_id: int = Field(description="入嗣者（随嗣父入支的人）ID")
    adoptive_father_id: int = Field(description="嗣父 ID，必须为已存在的男性人物")
    start_year: int = Field(description="入嗣起年（含），半开区间左端")
    end_year: int = Field(description="入嗣止年（不含），半开区间右端")
    note: str = Field(default="", max_length=200, description="备注，可空")

    @model_validator(mode="after")
    def _check_span(self) -> "AdoptionCreate":
        if self.start_year >= self.end_year:
            raise ValueError("起年必须早于止年（[start_year, end_year)，止年不算）")
        return self


class AdoptionUpdate(BaseModel):
    """更正入嗣记载：任一字段缺省则沿用原值。"""

    adoptive_father_id: Optional[int] = Field(default=None, description="新嗣父 ID")
    start_year: Optional[int] = Field(default=None, description="新起年（含）")
    end_year: Optional[int] = Field(default=None, description="新止年（不含）")
    note: Optional[str] = Field(default=None, max_length=200, description="新备注")

    @model_validator(mode="after")
    def _check_span(self) -> "AdoptionUpdate":
        start = self.start_year
        end = self.end_year
        if start is not None and end is not None and start >= end:
            raise ValueError("起年必须早于止年（[start_year, end_year)，止年不算）")
        return self


class Adoption(BaseModel):
    id: int
    person_id: int
    adoptive_father_id: int
    start_year: int
    end_year: int
    note: str


# ---- 生父确认 ------------------------------------------------------------
class BirthFatherCreate(BaseModel):
    person_id: int = Field(description="被记载人 ID")
    father_id: int = Field(description="生父 ID，必须为已存在的男性人物")


class BirthFather(BaseModel):
    id: int
    person_id: int
    father_id: int


# ---- 支祖推溯 ------------------------------------------------------------
class TraceResult(BaseModel):
    person_id: int
    year: int
    branch_ancestor_id: int = Field(
        description="逐代上溯到的最后一人，即该年的支祖；无父系记载时为其本人"
    )
    path: list[int] = Field(description="上溯链（含本人，末位即支祖）")
    has_cycle: bool = Field(description="该年父系关系是否成环（正常写入下恒为 false）")


class BranchChange(BaseModel):
    person_id: int = Field(description="支祖发生变化的人")
    old_branch_ancestor_id: int = Field(description="变更前支祖")
    new_branch_ancestor_id: int = Field(description="变更后支祖")
    year_ranges: list[list[Optional[int]]] = Field(
        description=(
            "同一变化连续发生的年份段，每段为半开 [起, 止)，已合并相邻段；"
            "端点为 null 表示向过去/未来无限延伸（如无任何入嗣边界时）"
        )
    )


class MutationResult(BaseModel):
    action: Literal["adoption_create", "adoption_update", "adoption_revoke",
                    "birth_father_confirm", "birth_father_revoke"]
    affected_span: list[Optional[int]] = Field(
        description="本次比对覆盖的年份范围 [起, 止)（半开）；null 端点表示无限"
    )
    adoption: Optional[Adoption] = Field(
        default=None, description="涉及的入嗣记载（生父确认/撤销时为空）"
    )
    birth_father: Optional[BirthFather] = Field(
        default=None, description="涉及的生父确认（入嗣操作/撤销时为空）"
    )
    changed_persons: list[BranchChange] = Field(
        default_factory=list,
        description="支祖有变的人：变更前后支祖及同一变化连续发生的年份段",
    )


class ErrorBody(BaseModel):
    detail: str


class Message(BaseModel):
    detail: str
