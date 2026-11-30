"""数据访问与业务规则：人物、入嗣记载（补记/更正/撤销）、生父确认、支祖推溯。

所有写操作都在 ``write_lock + BEGIN IMMEDIATE`` 单个事务内完成
"校验 -> 写入 -> 全时段成环复查"，任一年形成父系环即整体回滚，原记载和确认照旧；
两类提交（入嗣记载 / 生父确认）并发时走同一把锁，规则完全一致。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from . import lineage
from .database import Database
from .lineage import (
    YEAR_MAX,
    YEAR_MIN,
    AdoptionInterval,
    Snapshot,
    intervals_overlap,
    public_ranges,
)


class ConflictError(Exception):
    """与既有记载冲突或成环（映射为 HTTP 409），整次退回。"""


class NotFoundError(Exception):
    """引用的实体不存在（映射为 HTTP 404）。"""


# ---- 人物 ----------------------------------------------------------------
def create_person(conn: sqlite3.Connection, name: str, gender: str) -> sqlite3.Row:
    cur = conn.execute(
        "INSERT INTO person(name, gender) VALUES (?, ?)", (name, gender)
    )
    row = conn.execute("SELECT * FROM person WHERE id = ?", (cur.lastrowid,)).fetchone()
    assert row is not None
    return row


def get_person(conn: sqlite3.Connection, person_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM person WHERE id = ?", (person_id,)).fetchone()


def list_persons(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM person ORDER BY id"))


def _all_person_ids(conn: sqlite3.Connection) -> list[int]:
    return [r["id"] for r in conn.execute("SELECT id FROM person ORDER BY id")]


def _require_person(conn: sqlite3.Connection, person_id: int, label: str) -> sqlite3.Row:
    row = get_person(conn, person_id)
    if row is None:
        raise NotFoundError(f"{label} person_id={person_id} 不存在")
    return row


def _require_male(conn: sqlite3.Connection, person_id: int, label: str) -> None:
    row = _require_person(conn, person_id, label)
    if row["gender"] != "M":
        raise ConflictError(f"{label} person_id={person_id} 不是男性，不能作为父系")


# ---- 快照装载 ------------------------------------------------------------
def load_snapshot(conn: sqlite3.Connection) -> Snapshot:
    birth = {
        r["person_id"]: r["father_id"]
        for r in conn.execute("SELECT person_id, father_id FROM birth_father")
    }
    adoptions = [
        AdoptionInterval(
            person_id=r["person_id"],
            adoptive_father_id=r["adoptive_father_id"],
            start_year=r["start_year"],
            end_year=r["end_year"],
        )
        for r in conn.execute(
            "SELECT person_id, adoptive_father_id, start_year, end_year "
            "FROM adoption ORDER BY person_id, start_year, end_year"
        )
    ]
    return Snapshot(birth_fathers=birth, adoptions=adoptions)


def list_adoptions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM adoption ORDER BY id"))


def get_adoption(conn: sqlite3.Connection, adoption_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM adoption WHERE id = ?", (adoption_id,)).fetchone()


def list_birth_fathers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM birth_father ORDER BY id"))


# ---- 校验原语 ------------------------------------------------------------
def _check_no_overlap(
    conn: sqlite3.Connection,
    person_id: int,
    start_year: int,
    end_year: int,
    exclude_id: Optional[int] = None,
) -> None:
    """同一人的入嗣时段不能重叠（半开区间，端点相接允许）。"""
    rows = conn.execute(
        "SELECT id, start_year, end_year FROM adoption WHERE person_id = ?",
        (person_id,),
    ).fetchall()
    for r in rows:
        if exclude_id is not None and r["id"] == exclude_id:
            continue
        if intervals_overlap(start_year, end_year, r["start_year"], r["end_year"]):
            raise ConflictError(
                f"person_id={person_id} 已有入嗣时段 "
                f"[{r['start_year']}, {r['end_year']})，与新时段 "
                f"[{start_year}, {end_year}) 重叠；同一人的入嗣时段不能重叠"
            )


def _validate_father_targets(
    conn: sqlite3.Connection, person_id: int, father_id: int, father_label: str
) -> None:
    _require_person(conn, person_id, "入嗣者")
    _require_male(conn, father_id, father_label)
    if person_id == father_id:
        raise ConflictError("一个人不能以自己为嗣父/生父（自身环）")


def _ensure_acyclic(conn: sqlite3.Connection) -> None:
    """对全部区间段做父系成环复查；任一年成环即拒绝（由事务回滚兜底）。"""
    snapshot = load_snapshot(conn)
    persons = _all_person_ids(conn)
    if lineage.has_cycle(snapshot, persons):
        raise ConflictError(
            "本次写入会在某个年份形成父系环，整次退回；原记载和确认照旧"
        )


def _diff_against(
    old: Snapshot, conn: sqlite3.Connection, span_lo: int, span_hi: int
) -> list[dict]:
    """在 ``[span_lo, span_hi)`` 上比对两快照的支祖变化并合并相邻段。

    覆盖全时间轴（哨兵端点），保证生父确认这类"入嗣窗口外也改支祖"的变化不漏报；
    无限尾段在输出层转为 ``null`` 端点。
    """
    new = load_snapshot(conn)
    persons = sorted(set(_all_person_ids(conn)) | set(old.birth_fathers)
                     | {iv.person_id for iv in old.adoptions}
                     | set(old.birth_fathers.values())
                     | {iv.adoptive_father_id for iv in old.adoptions})
    raws = lineage.diff_snapshots(old, new, persons, span_lo, span_hi)
    changes = lineage.merge_changes(raws)
    for ch in changes:
        ch["year_ranges"] = public_ranges(ch["year_ranges"])
    return changes


def _full_span() -> tuple[int, int]:
    """比对范围恒为全时间轴：切段数只取决于入嗣边界数，与年份跨度无关。"""
    return YEAR_MIN, YEAR_MAX


# ---- 入嗣：补记 ----------------------------------------------------------
def create_adoption(
    db: Database,
    conn: sqlite3.Connection,
    person_id: int,
    adoptive_father_id: int,
    start_year: int,
    end_year: int,
    note: str = "",
) -> tuple[sqlite3.Row, list[dict], tuple[int, int]]:
    with db.write_lock(), db.transaction(conn):
        old = load_snapshot(conn)
        _validate_father_targets(conn, person_id, adoptive_father_id, "嗣父")
        _check_no_overlap(conn, person_id, start_year, end_year)

        cur = conn.execute(
            "INSERT INTO adoption(person_id, adoptive_father_id, start_year, end_year, note) "
            "VALUES (?, ?, ?, ?, ?)",
            (person_id, adoptive_father_id, start_year, end_year, note),
        )
        _ensure_acyclic(conn)
        row = get_adoption(conn, cur.lastrowid)
        assert row is not None
        span = _full_span()
        changes = _diff_against(old, conn, *span)
        return row, changes, span


# ---- 入嗣：更正 ----------------------------------------------------------
def update_adoption(
    db: Database,
    conn: sqlite3.Connection,
    adoption_id: int,
    adoptive_father_id: Optional[int],
    start_year: Optional[int],
    end_year: Optional[int],
    note: Optional[str],
) -> tuple[sqlite3.Row, list[dict], tuple[int, int]]:
    with db.write_lock(), db.transaction(conn):
        old = load_snapshot(conn)
        existing = get_adoption(conn, adoption_id)
        if existing is None:
            raise NotFoundError(f"adoption_id={adoption_id} 的入嗣记载不存在")

        person_id = existing["person_id"]
        new_father = (
            existing["adoptive_father_id"]
            if adoptive_father_id is None
            else adoptive_father_id
        )
        new_start = existing["start_year"] if start_year is None else start_year
        new_end = existing["end_year"] if end_year is None else end_year
        new_note = existing["note"] if note is None else note
        if new_start >= new_end:
            raise ConflictError(
                f"更正后时段 [{new_start}, {new_end}) 非法：起年必须早于止年"
            )

        _validate_father_targets(conn, person_id, new_father, "嗣父")
        _check_no_overlap(conn, person_id, new_start, new_end, exclude_id=adoption_id)

        conn.execute(
            "UPDATE adoption SET adoptive_father_id=?, start_year=?, end_year=?, note=? "
            "WHERE id=?",
            (new_father, new_start, new_end, new_note, adoption_id),
        )
        _ensure_acyclic(conn)
        row = get_adoption(conn, adoption_id)
        assert row is not None
        span = _full_span()
        changes = _diff_against(old, conn, *span)
        return row, changes, span


# ---- 入嗣：撤销 ----------------------------------------------------------
def delete_adoption(
    db: Database, conn: sqlite3.Connection, adoption_id: int
) -> tuple[list[dict], tuple[int, int]]:
    with db.write_lock(), db.transaction(conn):
        old = load_snapshot(conn)
        existing = get_adoption(conn, adoption_id)
        if existing is None:
            raise NotFoundError(f"adoption_id={adoption_id} 的入嗣记载不存在")

        conn.execute("DELETE FROM adoption WHERE id=?", (adoption_id,))
        # 删除只可能解开环，不会引入环；仍统一走快照比对输出支祖变化
        load_snapshot(conn)
        span = _full_span()
        changes = _diff_against(old, conn, *span)
        return changes, span


# ---- 生父确认（新增 / 更正 / 撤销）---------------------------------------
def confirm_birth_father(
    db: Database,
    conn: sqlite3.Connection,
    person_id: int,
    father_id: int,
) -> tuple[sqlite3.Row, list[dict], tuple[int, int], bool]:
    """新增或更正已确认生父。

    返回 ``(行, 支祖变化, 覆盖年份段, 是否原本已有确认)``。重复确认同一生父幂等。
    任一年成环则整次退回，原确认照旧。
    """
    with db.write_lock(), db.transaction(conn):
        old = load_snapshot(conn)
        _validate_father_targets(conn, person_id, father_id, "生父")

        prior = conn.execute(
            "SELECT * FROM birth_father WHERE person_id=?", (person_id,)
        ).fetchone()
        if prior is not None and prior["father_id"] == father_id:
            row = prior  # 幂等：重复确认同一生父
            return row, [], _full_span(), True

        conn.execute(
            "INSERT INTO birth_father(person_id, father_id) VALUES (?, ?) "
            "ON CONFLICT(person_id) DO UPDATE SET father_id=excluded.father_id",
            (person_id, father_id),
        )
        _ensure_acyclic(conn)
        row = conn.execute(
            "SELECT * FROM birth_father WHERE person_id=?", (person_id,)
        ).fetchone()
        assert row is not None
        span = _full_span()
        changes = _diff_against(old, conn, *span)
        return row, changes, span, prior is not None


def delete_birth_father(
    db: Database, conn: sqlite3.Connection, person_id: int
) -> tuple[list[dict], tuple[int, int]]:
    with db.write_lock(), db.transaction(conn):
        old = load_snapshot(conn)
        prior = conn.execute(
            "SELECT * FROM birth_father WHERE person_id=?", (person_id,)
        ).fetchone()
        if prior is None:
            raise NotFoundError(f"person_id={person_id} 尚无已确认生父")
        conn.execute("DELETE FROM birth_father WHERE person_id=?", (person_id,))
        load_snapshot(conn)
        span = _full_span()
        changes = _diff_against(old, conn, *span)
        return changes, span


# ---- 支祖推溯（只读）-----------------------------------------------------
def trace_person(conn: sqlite3.Connection, person_id: int, year: int):
    _require_person(conn, person_id, "被推溯人")
    snapshot = load_snapshot(conn)
    ancestor, path, has_cycle = lineage.trace(snapshot, person_id, year)
    return ancestor, path, has_cycle
