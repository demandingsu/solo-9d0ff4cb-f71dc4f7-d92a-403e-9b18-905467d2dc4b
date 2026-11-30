"""族谱入嗣与支祖推溯 FastAPI 应用入口。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
交互文档：http://localhost:8000/docs
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .database import Database, get_db
from .repository import (
    ConflictError,
    NotFoundError,
    confirm_birth_father,
    create_adoption,
    create_person,
    delete_adoption,
    delete_birth_father,
    list_adoptions,
    list_birth_fathers,
    list_persons,
    trace_person,
    update_adoption,
)
from .lineage import public_year
from .schemas import (
    Adoption,
    AdoptionCreate,
    AdoptionUpdate,
    BirthFather,
    BirthFatherCreate,
    BranchChange,
    MutationResult,
    Person,
    PersonCreate,
    TraceResult,
)

app = FastAPI(
    title="族谱入嗣与支祖推溯 API",
    version=__version__,
    description=(
        "族谱补改入嗣记载：录入、更正、撤销人物随嗣父入支的记载，以及生父确认。"
        "年份时段为半开区间 [起年, 止年)（起年算、止年不算），同一人的入嗣时段"
        "不得重叠；逐代上溯时入嗣期间沿嗣父、其余年份沿已确认生父，上溯的最后"
        "一人即当年支祖。每次成功写入都返回支祖有变的人、变更前后支祖及同一变化"
        "连续发生的年份段；任一年形成父系环则整次退回。"
    ),
)


@app.exception_handler(ConflictError)
def _conflict_handler(_request: Request, exc: ConflictError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(NotFoundError)
def _not_found_handler(_request: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


def conn(db: Database = Depends(get_db)):
    connection = db.connect()
    try:
        yield connection
    finally:
        connection.close()


def _row(model_cls, row: sqlite3.Row):
    """sqlite3.Row 是映射而非属性对象，转 dict 后交给 Pydantic 校验。"""
    return model_cls.model_validate(dict(row))


def _mutation(action: str, span: tuple[int, int], changes: list[dict],
              adoption_row: sqlite3.Row | None = None,
              birth_father_row: sqlite3.Row | None = None) -> MutationResult:
    return MutationResult(
        action=action,  # type: ignore[arg-type]
        affected_span=[public_year(span[0]), public_year(span[1])],
        adoption=_row(Adoption, adoption_row) if adoption_row is not None else None,
        birth_father=(
            _row(BirthFather, birth_father_row)
            if birth_father_row is not None
            else None
        ),
        changed_persons=[BranchChange.model_validate(c) for c in changes],
    )


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "genealogy-adoption-lineage",
        "version": __version__,
        "docs": "/docs",
        "interval_rule": "半开 [start_year, end_year)：起年算在内，止年不算",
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


# ---- 入嗣记载 ------------------------------------------------------------
@app.post(
    "/adoptions",
    response_model=MutationResult,
    status_code=201,
    tags=["adoptions"],
    responses={404: {"model": dict}, 409: {"model": dict}},
)
def post_adoption(
    payload: AdoptionCreate,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> MutationResult:
    row, changes, span = create_adoption(
        db,
        connection,
        person_id=payload.person_id,
        adoptive_father_id=payload.adoptive_father_id,
        start_year=payload.start_year,
        end_year=payload.end_year,
        note=payload.note,
    )
    return _mutation("adoption_create", span, changes, row)


@app.get(
    "/adoptions", response_model=list[Adoption], tags=["adoptions"]
)
def get_adoptions(connection: sqlite3.Connection = Depends(conn)) -> list[Adoption]:
    return [_row(Adoption, r) for r in list_adoptions(connection)]


@app.patch(
    "/adoptions/{adoption_id}",
    response_model=MutationResult,
    tags=["adoptions"],
    responses={404: {"model": dict}, 409: {"model": dict}},
)
def patch_adoption(
    adoption_id: int,
    payload: AdoptionUpdate,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> MutationResult:
    row, changes, span = update_adoption(
        db,
        connection,
        adoption_id=adoption_id,
        adoptive_father_id=payload.adoptive_father_id,
        start_year=payload.start_year,
        end_year=payload.end_year,
        note=payload.note,
    )
    return _mutation("adoption_update", span, changes, row)


@app.delete(
    "/adoptions/{adoption_id}",
    response_model=MutationResult,
    tags=["adoptions"],
    responses={404: {"model": dict}},
)
def remove_adoption(
    adoption_id: int,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> MutationResult:
    changes, span = delete_adoption(db, connection, adoption_id)
    return _mutation("adoption_revoke", span, changes, None)


# ---- 生父确认 ------------------------------------------------------------
@app.post(
    "/birth-fathers",
    response_model=MutationResult,
    status_code=201,
    tags=["birth-fathers"],
    responses={404: {"model": dict}, 409: {"model": dict}},
)
def post_birth_father(
    payload: BirthFatherCreate,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> MutationResult:
    row, changes, span, _idempotent = confirm_birth_father(
        db,
        connection,
        person_id=payload.person_id,
        father_id=payload.father_id,
    )
    return _mutation("birth_father_confirm", span, changes, None, row)


@app.get(
    "/birth-fathers", response_model=list[BirthFather], tags=["birth-fathers"]
)
def get_birth_fathers(
    connection: sqlite3.Connection = Depends(conn),
) -> list[BirthFather]:
    return [_row(BirthFather, r) for r in list_birth_fathers(connection)]


@app.delete(
    "/birth-fathers/{person_id}",
    response_model=MutationResult,
    tags=["birth-fathers"],
    responses={404: {"model": dict}},
)
def remove_birth_father(
    person_id: int,
    db: Database = Depends(get_db),
    connection: sqlite3.Connection = Depends(conn),
) -> MutationResult:
    changes, span = delete_birth_father(db, connection, person_id)
    return _mutation("birth_father_revoke", span, changes, None)


# ---- 支祖推溯（只读）-----------------------------------------------------
@app.get(
    "/trace",
    response_model=TraceResult,
    tags=["trace"],
    responses={404: {"model": dict}},
)
def get_trace(
    person_id: int,
    year: int,
    connection: sqlite3.Connection = Depends(conn),
) -> TraceResult:
    ancestor, path, has_cycle = trace_person(connection, person_id, year)
    return TraceResult(
        person_id=person_id,
        year=year,
        branch_ancestor_id=ancestor,
        path=path,
        has_cycle=has_cycle,
    )
