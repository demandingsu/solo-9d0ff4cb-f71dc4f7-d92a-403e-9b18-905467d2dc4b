"""纯函数核心：入嗣时段、逐年（按区间段）支祖推溯与变更比对。

关键约定
========
- 年份为整数，时段一律半开 ``[start, end)``：起年算在内，止年不算。
- 同一人的入嗣时段互不重叠（``repository`` 层保证，本模块提供重叠判定）。
- 某人某年的父：若该年落在其某条入嗣时段内，沿**嗣父**；否则沿已确认的**生父**
  （未确认则无父）。从本人逐代上溯，最后一人即当年**支祖**；无任何父系记载者
  以其本人为支祖。

不逐年扫描
==========
入嗣时段只会在有限个边界年（各 ``start_year/end_year``）改变父系图，两个相邻
边界之间任何一年的父指针完全相同。因此把时间轴切成区间段（segment），每段只取
代表年计算一次：N 条入嗣记载至多产生 ``2N+1`` 个段，与年份跨度无关。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 无入嗣边界时，默认父系图向过去/未来无限延伸；用两个哨兵整数表示两个无限尾段。
YEAR_MIN = -10**9
YEAR_MAX = 10**9


@dataclass(frozen=True)
class AdoptionInterval:
    person_id: int
    adoptive_father_id: int
    start_year: int
    end_year: int


@dataclass
class Snapshot:
    """某一时刻全谱的父系记载状态（不可变语义，仅用于计算）。"""

    birth_fathers: dict[int, int] = field(default_factory=dict)
    adoptions: list[AdoptionInterval] = field(default_factory=list)

    def adoption_index(self) -> dict[int, list[AdoptionInterval]]:
        index: dict[int, list[AdoptionInterval]] = {}
        for iv in self.adoptions:
            index.setdefault(iv.person_id, []).append(iv)
        for ivs in index.values():
            ivs.sort(key=lambda iv: (iv.start_year, iv.end_year))
        return index


def intervals_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """两个半开区间是否相交（仅端点相接不算重叠）。"""
    return start_a < end_b and start_b < end_a


def segment_boundaries(
    snapshots: list[Snapshot],
    span_lo: int | None = None,
    span_hi: int | None = None,
) -> list[int]:
    """收集若干快照中全部入嗣边界年，限定在 ``[span_lo, span_hi)`` 内并去重排序。

    自动补上区间两端，保证相邻元素构成完整覆盖 ``[lo, hi)`` 的切段。
    """
    lo = YEAR_MIN if span_lo is None else span_lo
    hi = YEAR_MAX if span_hi is None else span_hi
    bounds: set[int] = {lo, hi}
    for snap in snapshots:
        for iv in snap.adoptions:
            if iv.end_year <= lo or iv.start_year >= hi:
                continue
            bounds.add(max(iv.start_year, lo))
            bounds.add(min(iv.end_year, hi))
    return sorted(bounds)


def father_at(snap: Snapshot, index: dict[int, list[AdoptionInterval]],
              person: int, year: int) -> int | None:
    """某人某年的父：入嗣期间沿嗣父，否则沿已确认生父。"""
    for iv in index.get(person, ()):  # 同一人时段不重叠，命中即止
        if iv.start_year <= year < iv.end_year:
            return iv.adoptive_father_id
        if iv.start_year > year:
            break
    return snap.birth_fathers.get(person)


def _resolve_all(snap: Snapshot, year: int, persons: list[int],
                 index: dict[int, list[AdoptionInterval]]
                 ) -> tuple[dict[int, int], set[int]]:
    """函数式图上的路径记忆化遍历，三色状态保证环上与入环者都被标记。

    返回 ``(支祖表, 成环者集合)``。成环者没有真正的"最后一人"，其支祖占位为
    环上最小 ID（仅用于确定性输出）；调用方应先据集合判失败。
    """
    root: dict[int, int] = {}
    cyclic: set[int] = set()
    # 0=未访问 1=在当前栈上 2=已结算
    state: dict[int, int] = {}

    for start in persons:
        if state.get(start) == 2:
            continue
        path: list[int] = []
        pos: dict[int, int] = {}
        node: int | None = start
        terminal: int
        is_cyclic = False
        while node is not None and state.get(node, 0) != 2 and node not in pos:
            pos[node] = len(path)
            path.append(node)
            node = father_at(snap, index, node, year)

        if node is None:
            terminal = path[-1]  # 链尾无父，链尾本人即支祖
        elif state.get(node, 0) == 2:
            terminal = root[node]
            is_cyclic = node in cyclic
        else:  # node 在当前路径中：发现父系环
            cut = pos[node]
            cycle_nodes = path[cut:]
            cyclic.update(cycle_nodes)
            terminal = min(cycle_nodes)
            is_cyclic = True

        for p in path:
            state[p] = 2
            root[p] = terminal
            if is_cyclic:
                cyclic.add(p)
    return root, cyclic


def root_map(snap: Snapshot, year: int, persons: list[int]
             ) -> tuple[dict[int, int], set[int]]:
    """计算 ``year`` 年给定人群的支祖表与成环者集合，复杂度 O(V+E)。"""
    return _resolve_all(snap, year, persons, snap.adoption_index())


def has_cycle(snap: Snapshot, all_persons: list[int]) -> bool:
    """任一年形成父系环即返回 True。按边界切段，绝不逐年扫描。"""
    boundaries = segment_boundaries([snap])
    ordered = sorted(all_persons)
    for lo, _hi in zip(boundaries, boundaries[1:]):
        _roots, cyclic = root_map(snap, lo, ordered)
        if cyclic:
            return True
    return False


def trace(snap: Snapshot, person: int, year: int) -> tuple[int, list[int], bool]:
    """单人单年上溯，返回 ``(支祖, 上溯链(含本人), 是否成环)``。"""
    index = snap.adoption_index()
    path: list[int] = []
    node: int | None = person
    while node is not None and node not in path:
        path.append(node)
        node = father_at(snap, index, node, year)
    if node is None:
        return path[-1], path, False
    cut = path.index(node)  # 走入环：支祖未定义，占位为环上最小 ID
    return min(path[cut:]), path, True


@dataclass
class RawChange:
    person_id: int
    old_root: int
    new_root: int
    start_year: int
    end_year: int


def diff_snapshots(
    old: Snapshot,
    new: Snapshot,
    all_persons: list[int],
    span_lo: int,
    span_hi: int,
) -> list[RawChange]:
    """比对两个快照在 ``[span_lo, span_hi)`` 内各区间段的支祖变化。

    每段只算一次（代表年 = 段首），输出按 ``(person, start)`` 排序的原始变化段，
    相邻且新旧支祖相同的段由 ``merge_changes`` 合并。
    """
    boundaries = segment_boundaries([old, new], span_lo, span_hi)
    ordered = sorted(all_persons)
    raws: list[RawChange] = []
    for lo, hi in zip(boundaries, boundaries[1:]):
        old_roots, old_cyc = root_map(old, lo, ordered)
        new_roots, new_cyc = root_map(new, lo, ordered)
        if old_cyc or new_cyc:  # 防御：写入前已拦截，正常流程不会发生
            raise CycleError(f"年份段 [{lo}, {hi}) 存在父系环，拒绝比对")
        for p in ordered:
            if old_roots[p] != new_roots[p]:
                raws.append(RawChange(p, old_roots[p], new_roots[p], lo, hi))
    raws.sort(key=lambda c: (c.person_id, c.start_year))
    return raws


def merge_changes(raws: list[RawChange]) -> list[dict]:
    """把同一人、同一新旧支祖的相邻变化段合并为连续年份段。"""
    grouped: dict[int, list[RawChange]] = {}
    for c in raws:
        grouped.setdefault(c.person_id, []).append(c)

    result: list[dict] = []
    for person_id in sorted(grouped):
        items = grouped[person_id]
        ranges: list[list[int]] = []
        block_old = block_new = None
        block_hi = None
        for c in items:
            if (block_old is not None and c.old_root == block_old
                    and c.new_root == block_new and c.start_year == block_hi):
                # 相邻且变化相同 -> 并入当前块
                ranges[-1][1] = c.end_year
            else:  # 开新块
                ranges.append([c.start_year, c.end_year])
                block_old, block_new = c.old_root, c.new_root
            block_hi = c.end_year
        result.append(
            {
                "person_id": person_id,
                "old_branch_ancestor_id": items[0].old_root,
                "new_branch_ancestor_id": items[0].new_root,
                "year_ranges": ranges,
            }
        )
    return result


def public_year(value: int) -> int | None:
    """内部哨兵年份转对外表示：无限尾段端点输出 ``None``（JSON null）。"""
    if value <= YEAR_MIN:
        return None
    if value >= YEAR_MAX:
        return None
    return value


def public_ranges(ranges: list[list[int]]) -> list[list[int | None]]:
    return [[public_year(lo), public_year(hi)] for lo, hi in ranges]


class CycleError(Exception):
    """计算中发现父系环（正常写入路径已前置拦截，此为防御性异常）。"""
