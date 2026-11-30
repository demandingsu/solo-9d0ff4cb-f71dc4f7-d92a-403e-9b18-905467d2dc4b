"""核谱 FastAPI 应用入口。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
交互文档：http://localhost:8000/docs
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .database import MAX_CANDIDATES_PER_SLOT, MAX_SLOTS, Database, get_db
from .repository import (
    ConflictError,
    NotFoundError,
    confirm_parent,
    create_parent_record,
    create_person,
    delete_confirmation,
    list_confirmations,
    list_persons,
    list_records,
    reconcile,
)
from .schemas import (
    Confirmation,
    ConfirmationCreate,
    ParentRecord,
    ParentRecordCreate,
    Person,
    PersonCreate,
    ReconcileResult,
    Role,
    TieAlternative,
    UsedRecord,
)

app = FastAPI(
    title="合编族谱核谱 API",
    version=__version__,
    description=(
        "多个家谱对同一人的父母记载可能不同。本 API 分开录入生父/生母候选，"
        "保留带来源编号的原始记载，求一张保留来源记录最多且不成环的谱；"
        "编辑确认的关系在重算时强制保留，冲突确认整体退回。"
    ),
)


@app.exception_handler(ConflictError)
def _conflict_handler(_request: Request, exc: ConflictError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(NotFoundError)
def _not_found_handler(_request: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


def conn(db: Database = Depends(get_db)) -> sqlite3.Connection:
    connection = db.connect()
    try:
        yield connection
    finally:
        connection.close()


def _row(model_cls, row: sqlite3.Row):
    """sqlite3.Row 是映射而非属性对象，转 dict 后交给 Pydantic 校验。"""
    return model_cls.model_validate(dict(row))


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "genealogy-reconcile",
        "version": __version__,
        "docs": "/docs",
        "limits": {
            "max_slots": MAX_SLOTS,
            "max_candidates_per_slot": MAX_CANDIDATES_PER_SLOT,
        },
    }


@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---- 人物 ----------------------------------------------------------------
@app.post("/persons", response_model=Person, status_code=201, tags=["persons"])
def post_person(
    payload: PersonCreate,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> Person:
    with db.write_lock(), db.transaction(connection):
        row = create_person(connection, payload.name, payload.gender)
    return _row(Person, row)


@app.get("/persons", response_model=list[Person], tags=["persons"])
def get_persons(connection: sqlite3.Connection = Depends(conn)) -> list[Person]:
    return [_row(Person, r) for r in list_persons(connection)]


# ---- 父母来源记载 --------------------------------------------------------
@app.post(
    "/parent-records",
    response_model=ParentRecord,
    status_code=201,
    tags=["parent-records"],
    responses={404: {"model": dict}, 409: {"model": dict}},
)
def post_parent_record(
    payload: ParentRecordCreate,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> ParentRecord:
    row = create_parent_record(
        db,
        connection,
        person_id=payload.person_id,
        parent_id=payload.parent_id,
        role=payload.role,
        source_code=payload.source_code,
    )
    return _row(ParentRecord, row)


@app.get(
    "/parent-records", response_model=list[ParentRecord], tags=["parent-records"]
)
def get_parent_records(
    connection: sqlite3.Connection = Depends(conn),
) -> list[ParentRecord]:
    return [_row(ParentRecord, r) for r in list_records(connection)]


# ---- 编辑确认 ------------------------------------------------------------
@app.post(
    "/confirmations",
    response_model=Confirmation,
    status_code=201,
    tags=["confirmations"],
    responses={404: {"model": dict}, 409: {"model": dict}},
)
def post_confirmation(
    payload: ConfirmationCreate,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> Confirmation:
    row = confirm_parent(
        db,
        connection,
        person_id=payload.person_id,
        role=payload.role,
        parent_id=payload.parent_id,
    )
    return _row(Confirmation, row)


@app.get(
    "/confirmations", response_model=list[Confirmation], tags=["confirmations"]
)
def get_confirmations(
    connection: sqlite3.Connection = Depends(conn),
) -> list[Confirmation]:
    return [_row(Confirmation, r) for r in list_confirmations(connection)]


@app.delete(
    "/confirmations/{person_id}/{role}",
    status_code=200,
    tags=["confirmations"],
    responses={404: {"model": dict}},
)
def remove_confirmation(
    person_id: int,
    role: Role,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> dict[str, str]:
    delete_confirmation(db, connection, person_id, role)
    return {"detail": "确认已撤销，下次核谱不再强制保留该关系"}


# ---- 核谱 ----------------------------------------------------------------
@app.get(
    "/reconcile", response_model=ReconcileResult, tags=["reconcile"]
)
def get_reconcile(
    connection: sqlite3.Connection = Depends(conn),
) -> ReconcileResult:
    result, slots = reconcile(connection)

    if not result.feasible:
        return ReconcileResult(
            feasible=False,
            max_total_score=0,
            retained_record_count=0,
            best_tree=[],
            used_record_ids=[],
            tie_slots=[],
            confirmed_edges=[],
            slot_count=len(slots),
            max_slots=MAX_SLOTS,
            max_candidates_per_slot=MAX_CANDIDATES_PER_SLOT,
        )

    confirmed_keys = {
        (s.person_id, s.role)
        for s in slots
        if s.confirmed_parent_id is not None
    }

    best_tree: list[UsedRecord] = []
    used_record_ids: list[int] = []
    for slot, cand in zip(slots, result.choices):
        if cand is None:
            continue
        best_tree.append(
            UsedRecord(
                slot=slot.key,
                parent_id=cand.parent_id,
                record_ids=list(cand.record_ids),
                source_codes=list(cand.source_codes),
                score=cand.score,
                confirmed=slot.key in confirmed_keys,
            )
        )
        used_record_ids.extend(cand.record_ids)

    tie_slots: list[TieAlternative] = []
    for slot, parent_set in zip(slots, result.tie_parent_sets):
        # 所有最优解在该槽位选择一致（且非留空）时无分歧，跳过
        non_empty = sorted(p for p in parent_set if p is not None)
        if len(parent_set) == 1 and None not in parent_set:
            continue
        tie_slots.append(
            TieAlternative(
                slot=slot.key,
                options=non_empty,
                can_leave_empty=None in parent_set,
            )
        )

    confirmed_edges: list[UsedRecord] = []
    for slot in slots:
        if slot.confirmed_parent_id is None:
            continue
        cand = next(
            (c for c in slot.candidates if c.parent_id == slot.confirmed_parent_id),
            None,
        )
        if cand is None:
            continue
        confirmed_edges.append(
            UsedRecord(
                slot=slot.key,
                parent_id=cand.parent_id,
                record_ids=list(cand.record_ids),
                source_codes=list(cand.source_codes),
                score=cand.score,
                confirmed=True,
            )
        )

    return ReconcileResult(
        feasible=True,
        max_total_score=result.max_total_score,
        retained_record_count=len(used_record_ids),
        best_tree=best_tree,
        used_record_ids=sorted(used_record_ids),
        tie_slots=tie_slots,
        confirmed_edges=confirmed_edges,
        slot_count=len(slots),
        max_slots=MAX_SLOTS,
        max_candidates_per_slot=MAX_CANDIDATES_PER_SLOT,
    )
