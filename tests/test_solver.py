"""求解器纯函数单测：最优、留空、成环、确认、并列分歧、上界剪枝。"""

from __future__ import annotations

from app.solver import Candidate, Slot, solve


def cand(parent_id: int, score: int, rid: int | None = None) -> Candidate:
    rid = rid if rid is not None else parent_id * 10 + score
    return Candidate(
        parent_id=parent_id,
        record_ids=(rid,),
        source_codes=(f"S{rid}",),
        score=score,
    )


def test_empty_spectrum() -> None:
    r = solve([])
    assert r.feasible
    assert r.max_total_score == 0
    assert r.choices == []


def test_maximize_score_and_keep_all_supporting_records() -> None:
    # 1 号人的生父位：2 号（2 条来源）vs 3 号（1 条）
    slots = [
        Slot(
            person_id=1,
            role="father",
            candidates=[cand(2, 2, rid=11), cand(3, 1, rid=12)],
        )
    ]
    r = solve(slots)
    assert r.feasible
    assert r.max_total_score == 2
    assert r.choices[0] is not None and r.choices[0].parent_id == 2
    assert r.choices[0].record_ids == (11,)
    # 无分歧
    assert r.tie_parent_sets[0] == {2}


def test_empty_option_available_when_all_candidates_cycle() -> None:
    # 1 的父亲候选只有 2；2 的父亲候选只有 1 -> 同时选会成环，
    # 最优解必须留空其中一个槽位
    slots = [
        Slot(person_id=1, role="father", candidates=[cand(2, 1)]),
        Slot(person_id=2, role="father", candidates=[cand(1, 1)]),
    ]
    r = solve(slots)
    assert r.feasible
    assert r.max_total_score == 1
    chosen_parents = {c.parent_id for c in r.choices if c is not None}
    assert chosen_parents in ({2}, {1})
    # 两个槽位在并列最优中都可以留空
    assert r.tie_parent_sets[0] == {2, None}
    assert r.tie_parent_sets[1] == {1, None}


def test_self_loop_is_rejected() -> None:
    slots = [Slot(person_id=1, role="father", candidates=[cand(1, 5)])]
    r = solve(slots)
    assert r.feasible
    assert r.max_total_score == 0
    assert r.choices[0] is None
    assert r.tie_parent_sets[0] == {None}


def test_longer_cycle_detected() -> None:
    # 1->2, 2->3, 3->1 三条边，全选成环，最优保留 2 条
    slots = [
        Slot(person_id=1, role="father", candidates=[cand(2, 1)]),
        Slot(person_id=2, role="father", candidates=[cand(3, 1)]),
        Slot(person_id=3, role="father", candidates=[cand(1, 1)]),
    ]
    r = solve(slots)
    assert r.max_total_score == 2
    assert sum(1 for c in r.choices if c is not None) == 2
    # 每个槽位都可能成为被留空的那个
    for parent_set, expected in zip(r.tie_parent_sets, ({2, None}, {3, None}, {1, None})):
        assert parent_set == expected


def test_confirmed_slot_is_forced() -> None:
    slots = [
        # 高分候选 2 与低分候选 3，确认 3 后必须选 3
        Slot(
            person_id=1,
            role="father",
            candidates=[cand(2, 5), cand(3, 1)],
            confirmed_parent_id=3,
        ),
        Slot(person_id=3, role="father", candidates=[cand(1, 4)]),
    ]
    r = solve(slots)
    assert r.choices[0] is not None and r.choices[0].parent_id == 3
    # 已确认槽位的并列集合里不允许出现留空
    assert r.tie_parent_sets[0] == {3}
    # 3->1 与已确认的 1->3 成环，槽位 2 必须留空
    assert r.choices[1] is None
    assert r.max_total_score == 1


def test_confirmed_only_cycle_makes_infeasible() -> None:
    # 两个槽位都被确认且互相成环 -> 无可行解
    slots = [
        Slot(
            person_id=1, role="father", candidates=[cand(2, 1)],
            confirmed_parent_id=2,
        ),
        Slot(
            person_id=2, role="father", candidates=[cand(1, 1)],
            confirmed_parent_id=1,
        ),
    ]
    r = solve(slots)
    assert r.feasible is False


def test_tie_alternatives_listed() -> None:
    # 同一槽位两个候选同分 -> 两个都应出现在并列集合，且不能留空
    slots = [
        Slot(
            person_id=1,
            role="mother",
            candidates=[cand(4, 3), cand(5, 3)],
        )
    ]
    r = solve(slots)
    assert r.max_total_score == 3
    assert r.tie_parent_sets[0] == {4, 5}
    # 确定性：选 parent_id 较小者
    assert r.choices[0] is not None and r.choices[0].parent_id == 4


def test_deterministic_ordering_across_runs() -> None:
    slots = [
        Slot(person_id=7, role="mother", candidates=[cand(9, 2), cand(8, 2)]),
        Slot(person_id=2, role="father", candidates=[cand(5, 1)]),
    ]
    first = solve(slots)
    second = solve(slots)
    assert [
        (c.parent_id if c else None) for c in first.choices
    ] == [
        (c.parent_id if c else None) for c in second.choices
    ]
    # 槽位按 (person_id, role) 排序：person 2 在 person 7 前
    assert first.max_total_score == 3


def test_bound_pruning_still_finds_optimum() -> None:
    # 12 槽位、每槽 2 候选的压力场景，验证上界剪枝不影响最优值
    slots = []
    for person_id in range(1, 13):
        slots.append(
            Slot(
                person_id=person_id,
                role="father",
                candidates=[
                    cand(100 + person_id, person_id % 3 + 1, rid=person_id * 10),
                    cand(200 + person_id, 2, rid=person_id * 10 + 1),
                ],
            )
        )
    r = solve(slots)
    # 无环（候选 ID 都 > 12，不可能反向指回），每槽取最高分
    expected = sum(max(person_id % 3 + 1, 2) for person_id in range(1, 13))
    assert r.max_total_score == expected
    assert all(c is not None for c in r.choices)
