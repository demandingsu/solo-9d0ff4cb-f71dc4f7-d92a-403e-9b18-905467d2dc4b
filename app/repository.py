"""数据访问与业务规则：人物、来源记载、编辑确认、核谱装载。"""

from __future__ import annotations

import sqlite3
from typing import Optional

from .database import MAX_CANDIDATES_PER_SLOT, MAX_SLOTS, Database
from .schemas import Role
from .solver import Candidate, Slot, SolveResult, solve


class ConflictError(Exception):
    """与既有确认/业务上限冲突（映射为 HTTP 409）。"""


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


# ---- 父母来源记载 --------------------------------------------------------
def list_records(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM parent_record ORDER BY id"))


def _distinct_slots(conn: sqlite3.Connection) -> set[tuple[int, Role]]:
    rows = conn.execute(
        "SELECT DISTINCT person_id, role FROM parent_record"
    ).fetchall()
    return {(r["person_id"], r["role"]) for r in rows}


def _slot_candidate_count(conn: sqlite3.Connection, person_id: int, role: Role) -> int:
    row = conn.execute(
        "SELECT COUNT(DISTINCT parent_id) AS c FROM parent_record "
        "WHERE person_id = ? AND role = ?",
        (person_id, role),
    ).fetchone()
    return int(row["c"])


def create_parent_record(
    db: Database,
    conn: sqlite3.Connection,
    person_id: int,
    parent_id: int,
    role: Role,
    source_code: str,
) -> sqlite3.Row:
    with db.write_lock(), db.transaction(conn):
        child = get_person(conn, person_id)
        if child is None:
            raise NotFoundError(f"person_id={person_id} 不存在")
        parent = get_person(conn, parent_id)
        if parent is None:
            raise NotFoundError(f"parent_id={parent_id} 不存在")
        if person_id == parent_id:
            raise ConflictError("一个人不能是自己的生父/母")

        expected_gender = "M" if role == "father" else "F"
        if parent["gender"] != expected_gender:
            raise ConflictError(
                f"{role} 位只能选性别为 {expected_gender} 的人物，"
                f"parent_id={parent_id} 性别为 {parent['gender']}"
            )

        # 同来源的重复记载直接幂等返回
        existing = conn.execute(
            "SELECT * FROM parent_record WHERE person_id=? AND parent_id=? "
            "AND role=? AND source_code=?",
            (person_id, parent_id, role, source_code),
        ).fetchone()
        if existing is not None:
            return existing

        slots = _distinct_slots(conn)
        is_new_slot = (person_id, role) not in slots
        if is_new_slot and len(slots) >= MAX_SLOTS:
            raise ConflictError(
                f"全谱最多 {MAX_SLOTS} 处（生父/生母槽位合计），当前已达上限"
            )

        candidate_count = _slot_candidate_count(conn, person_id, role)
        is_new_candidate = conn.execute(
            "SELECT 1 FROM parent_record WHERE person_id=? AND role=? AND parent_id=?",
            (person_id, role, parent_id),
        ).fetchone() is None
        if is_new_candidate and candidate_count >= MAX_CANDIDATES_PER_SLOT:
            raise ConflictError(
                f"槽位 (person_id={person_id}, role={role}) 最多 "
                f"{MAX_CANDIDATES_PER_SLOT} 个候选，当前已达上限"
            )

        cur = conn.execute(
            "INSERT INTO parent_record(person_id, parent_id, role, source_code) "
            "VALUES (?, ?, ?, ?)",
            (person_id, parent_id, role, source_code),
        )
        row = conn.execute(
            "SELECT * FROM parent_record WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        assert row is not None
        return row


# ---- 编辑确认 ------------------------------------------------------------
def list_confirmations(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM confirmation ORDER BY id"))


def _existing_confirmation(
    conn: sqlite3.Connection, person_id: int, role: Role
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM confirmation WHERE person_id=? AND role=?",
        (person_id, role),
    ).fetchone()


def confirm_parent(
    db: Database,
    conn: sqlite3.Connection,
    person_id: int,
    role: Role,
    parent_id: int,
) -> sqlite3.Row:
    """确认某槽位的父/母关系。

    冲突时整体退回：同槽位已有不同确认、无来源记载、新确认与全部既有确认
    一起构成环，都抛 ConflictError，不写任何数据。
    """
    with db.write_lock(), db.transaction(conn):
        if get_person(conn, person_id) is None:
            raise NotFoundError(f"person_id={person_id} 不存在")
        if get_person(conn, parent_id) is None:
            raise NotFoundError(f"parent_id={parent_id} 不存在")
        if person_id == parent_id:
            raise ConflictError("一个人不能是自己的生父/母")

        record = conn.execute(
            "SELECT * FROM parent_record WHERE person_id=? AND role=? AND parent_id=?",
            (person_id, role, parent_id),
        ).fetchone()
        if record is None:
            raise ConflictError(
                "只能确认已有来源记载的关系：未找到 "
                f"(person_id={person_id}, role={role}, parent_id={parent_id}) 的记载"
            )

        prior = _existing_confirmation(conn, person_id, role)
        if prior is not None and prior["parent_id"] != parent_id:
            raise ConflictError(
                f"槽位 (person_id={person_id}, role={role}) 已确认 parent_id="
                f"{prior['parent_id']}，新确认 parent_id={parent_id} 与之冲突，"
                "原确认与核谱结果保持不变"
            )
        if prior is not None:
            return prior  # 幂等：重复确认同一条

        # 成环检查：把待确认边加入"既有确认边"图，看 parent 能否到达 child
        if _confirmed_edges_make_cycle(conn, person_id, parent_id):
            raise ConflictError(
                "该确认会与既有确认关系构成环路，已退回；原确认与核谱结果保持不变"
            )

        cur = conn.execute(
            "INSERT INTO confirmation(person_id, role, parent_id, source_record_id) "
            "VALUES (?, ?, ?, ?)",
            (person_id, role, parent_id, record["id"]),
        )
        row = conn.execute(
            "SELECT * FROM confirmation WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        assert row is not None
        return row


def _confirmed_edges_make_cycle(
    conn: sqlite3.Connection, new_child: int, new_parent: int
) -> bool:
    adjacency: dict[int, list[int]] = {}
    for r in conn.execute(
        "SELECT person_id, parent_id FROM confirmation"
    ).fetchall():
        adjacency.setdefault(r["person_id"], []).append(r["parent_id"])
    # 待加入的边 new_child -> new_parent；成环 iff new_parent 可达 new_child
    stack = [new_parent]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if node == new_child:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(adjacency.get(node, ()))
    return False


def delete_confirmation(
    db: Database, conn: sqlite3.Connection, person_id: int, role: Role
) -> None:
    with db.write_lock(), db.transaction(conn):
        prior = _existing_confirmation(conn, person_id, role)
        if prior is None:
            raise NotFoundError(
                f"未找到槽位 (person_id={person_id}, role={role}) 的确认"
            )
        conn.execute(
            "DELETE FROM confirmation WHERE person_id=? AND role=?",
            (person_id, role),
        )


# ---- 核谱装载与求解 ------------------------------------------------------
def load_slots(conn: sqlite3.Connection) -> list[Slot]:
    records = list(
        conn.execute(
            "SELECT * FROM parent_record ORDER BY person_id, role, parent_id, id"
        )
    )
    confirmed = {
        (r["person_id"], r["role"]): r["parent_id"]
        for r in conn.execute("SELECT * FROM confirmation")
    }

    grouped: dict[tuple[int, Role], dict[int, list[sqlite3.Row]]] = {}
    for rec in records:
        key = (rec["person_id"], rec["role"])
        grouped.setdefault(key, {}).setdefault(rec["parent_id"], []).append(rec)

    slots: list[Slot] = []
    for (person_id, role), by_parent in grouped.items():
        candidates = [
            Candidate(
                parent_id=parent_id,
                record_ids=tuple(r["id"] for r in recs),
                source_codes=tuple(r["source_code"] for r in recs),
                score=len(recs),
            )
            for parent_id, recs in sorted(by_parent.items())
        ]
        slots.append(
            Slot(
                person_id=person_id,
                role=role,
                candidates=candidates,
                confirmed_parent_id=confirmed.get((person_id, role)),
            )
        )
    return slots


def reconcile(conn: sqlite3.Connection) -> tuple[SolveResult, list[Slot]]:
    slots = load_slots(conn)
    return solve(slots), slots
