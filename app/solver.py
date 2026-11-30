"""核谱求解器（纯函数，不碰数据库，便于单测）。

问题模型
--------
- 槽位 slot = (person_id, role)，即某个人的生父位或生母位，二者分开。
- 每个槽位有至多 2 个候选 parent；选择某候选即保留支持这条"子女->父母"边的
  全部来源记载，得分 = 支持记载条数；也可以留空（得分 0）。
- 约束：每个槽位至多留一人；整张谱（所有选中的边组成的有向图）不能成环；
  已确认的槽位只能取确认值，不能留空。
- 目标：最大化保留来源记载总条数，并对并列最优做分歧分析。

求解
----
槽位按 (person_id, role) 固定排序，候选按 (得分降序, parent_id 升序) 排序，
留空项永远在最后。DFS 回溯枚举，带：
1. 后缀得分上界剪枝；
2. 增量成环检查：加入边 child->parent 时，只检查 parent 能否沿已有边到达 child；
3. 并列最优分析：收集所有达到最优分的解在每个槽位上取到的候选。
槽位上限 12、每槽至多 2 候选，最坏 3^12 ≈ 53 万组合，剪枝后规模可控。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .schemas import Role


@dataclass(frozen=True)
class Candidate:
    parent_id: int
    record_ids: tuple[int, ...]
    source_codes: tuple[str, ...]
    score: int


@dataclass
class Slot:
    person_id: int
    role: Role
    candidates: list[Candidate]
    confirmed_parent_id: Optional[int] = None

    @property
    def key(self) -> tuple[int, Role]:
        return (self.person_id, self.role)


@dataclass
class SolveResult:
    feasible: bool
    max_total_score: int
    # 每个槽位选中的 Candidate；留空为 None。槽位顺序与入参 slots 一致
    choices: list[Optional[Candidate]] = field(default_factory=list)
    # 并列最优解在每个槽位出现过的 parent_id；含 None 表示存在留空的最优解
    tie_parent_sets: list[set[Optional[int]]] = field(default_factory=list)


def _would_make_cycle(
    child: int, parent: int, adjacency: dict[int, list[int]]
) -> bool:
    """加入 child -> parent 后是否成环。

    成环当且仅当 parent 已能沿现有边到达 child（自身环同理：parent==child）。
    """
    if child == parent:
        return True
    stack = [parent]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if node == child:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(adjacency.get(node, ()))
    return False


def solve(slots: list[Slot]) -> SolveResult:
    """求最优谱及并列分歧。slots 会在函数内按固定顺序重排。"""
    ordered = sorted(slots, key=lambda s: (s.person_id, s.role))
    n = len(ordered)

    # 每个槽位的可选项：候选按 (得分降序, parent_id 升序)，留空（None）放最后
    options_per_slot: list[list[Optional[Candidate]]] = []
    for slot in ordered:
        cands = sorted(slot.candidates, key=lambda c: (-c.score, c.parent_id))
        if slot.confirmed_parent_id is not None:
            chosen = next(
                (c for c in cands if c.parent_id == slot.confirmed_parent_id), None
            )
            # 已确认槽位：只允许确认值（无留空项）
            options_per_slot.append([chosen] if chosen is not None else [])
        else:
            options_per_slot.append(cands + [None])

    # 后缀得分上界：suffix_max[i] = 第 i 个及之后槽位能拿到的满分之和
    suffix_max = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        best_here = max(
            (c.score for c in options_per_slot[i] if c is not None), default=0
        )
        suffix_max[i] = suffix_max[i + 1] + best_here

    best_score = -1
    best_choice_idx: list[int] = []
    # tie_idx[i]：达到最优分的解在槽位 i 取过的选项下标集合
    tie_idx: list[set[int]] = [set() for _ in range(n)]

    choice_idx: list[int] = [-1] * n
    # 邻接表 child -> parents，只保存当前 DFS 路径上选中的边
    adjacency: dict[int, list[int]] = {}

    def dfs(i: int, score: int) -> None:
        nonlocal best_score, best_choice_idx
        if score + suffix_max[i] < best_score:
            return  # 上界剪枝：剩下全拿满分也追不上当前最优
        if i == n:
            if score > best_score:
                best_score = score
                best_choice_idx = choice_idx.copy()
                for k in range(n):
                    tie_idx[k] = {choice_idx[k]}
            elif score == best_score:
                for k in range(n):
                    tie_idx[k].add(choice_idx[k])
            return

        slot = ordered[i]
        options = options_per_slot[i]
        if not options:
            # 已确认候选在数据中缺失（理论上路由层已拦截），直接不可行分支
            return

        for opt_index, cand in enumerate(options):
            choice_idx[i] = opt_index
            if cand is None:
                dfs(i + 1, score)
                continue
            if _would_make_cycle(slot.person_id, cand.parent_id, adjacency):
                continue
            adjacency.setdefault(slot.person_id, []).append(cand.parent_id)
            dfs(i + 1, score + cand.score)
            adjacency[slot.person_id].pop()

        choice_idx[i] = -1

    dfs(0, 0)

    if best_score < 0:
        return SolveResult(feasible=False, max_total_score=0)

    choices: list[Optional[Candidate]] = [
        options_per_slot[i][best_choice_idx[i]] for i in range(n)
    ]
    tie_parent_sets: list[set[Optional[int]]] = []
    for i, idxs in enumerate(tie_idx):
        tie_parent_sets.append(
            {
                (options_per_slot[i][k].parent_id if options_per_slot[i][k] else None)
                for k in idxs
            }
        )
    return SolveResult(
        feasible=True,
        max_total_score=best_score,
        choices=choices,
        tie_parent_sets=tie_parent_sets,
    )
