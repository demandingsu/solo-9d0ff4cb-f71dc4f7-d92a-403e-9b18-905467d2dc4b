"""``app.lineage`` 纯函数单测：半开区间、切段支祖、成环、变更合并。"""

from __future__ import annotations

import pytest

from app.lineage import (
    YEAR_MAX,
    YEAR_MIN,
    AdoptionInterval,
    CycleError,
    Snapshot,
    diff_snapshots,
    father_at,
    has_cycle,
    intervals_overlap,
    merge_changes,
    public_ranges,
    public_year,
    root_map,
    segment_boundaries,
    trace,
)


def snap(birth: dict[int, int], adoptions: list[tuple]) -> Snapshot:
    return Snapshot(
        birth_fathers=dict(birth),
        adoptions=[AdoptionInterval(p, f, s, e) for p, f, s, e in adoptions],
    )


# ---- 半开区间重叠 --------------------------------------------------------
def test_intervals_half_open():
    assert intervals_overlap(100, 110, 105, 115)          # 真重叠
    assert not intervals_overlap(100, 110, 110, 120)      # 端点相接不重叠
    assert not intervals_overlap(100, 110, 90, 100)       # 另一端点相接
    assert intervals_overlap(100, 110, 100, 105)          # 同起点


def test_segment_boundaries_clamped_to_span():
    s = snap({}, [(1, 2, 100, 110), (1, 2, 120, 130)])
    assert segment_boundaries([s]) == [YEAR_MIN, 100, 110, 120, 130, YEAR_MAX]
    assert segment_boundaries([s], 105, 125) == [105, 110, 120, 125]
    # 完全落在 span 外的边界被裁掉
    assert segment_boundaries([s], 200, 300) == [200, 300]


# ---- 父指针：入嗣期沿嗣父，否则沿生父 -----------------------------------
def test_father_at_prefers_adoptive_during_interval():
    s = snap({1: 9}, [(1, 7, 100, 110)])
    idx = s.adoption_index()
    assert father_at(s, idx, 1, 99) == 9
    assert father_at(s, idx, 1, 100) == 7   # 起年算
    assert father_at(s, idx, 1, 109) == 7
    assert father_at(s, idx, 1, 110) == 9   # 止年不算
    assert father_at(s, idx, 2, 50) is None  # 无记载 -> 无父


def test_root_map_chain_and_self_root():
    # 3 -> 2 -> 1，1 无父，支祖均为 1；孤立人 4 以自己为支祖
    s = snap({2: 1, 3: 2}, [])
    roots, cyclic = root_map(s, 100, [1, 2, 3, 4])
    assert not cyclic
    assert roots == {1: 1, 2: 1, 3: 1, 4: 4}


def test_trace_switches_root_by_year():
    # X(3) 生父 B(2)->A(1)；嗣父 D(4)->C(5)，入嗣 [100,110)
    s = snap({2: 1, 3: 2, 4: 5}, [(3, 4, 100, 110)])
    assert trace(s, 3, 99) == (1, [3, 2, 1], False)
    root, path, cyc = trace(s, 3, 105)
    assert (root, cyc) == (5, False) and path == [3, 4, 5]
    assert trace(s, 3, 110)[0] == 1


def test_adoption_redirects_entire_descendant_chain():
    # X 入嗣到 D；X 之子 Y 未入嗣，入嗣年内随父 X 一起走到 D 支
    s = snap({1: 9, 2: 10, 3: 1, 4: 2}, [(3, 4, 100, 110)])
    roots_y99 = root_map(s, 99, [1, 2, 3, 4])[0]
    roots_y105 = root_map(s, 105, [1, 2, 3, 4])[0]
    assert roots_y99[3] == 9 and roots_y99[4] == 10
    assert roots_y105[3] == 10 and roots_y105[4] == 10  # Y 随父改挂


# ---- 成环检测 ------------------------------------------------------------
def test_has_cycle_detects_static_birth_cycle():
    s = snap({1: 2, 2: 1}, [])
    assert has_cycle(s, [1, 2])
    _, cyclic = root_map(s, 0, [1, 2])
    assert cyclic == {1, 2}


def test_has_cycle_detects_year_conditional_cycle():
    # 生父 X->Y；入嗣 Y->X 仅在 [300,310) 成环，其余年份无环
    s = snap({1: 2}, [(2, 1, 300, 310)])
    assert has_cycle(s, [1, 2])
    assert not root_map(s, 299, [1, 2])[1]
    assert root_map(s, 305, [1, 2])[1] == {1, 2}


def test_cycle_entry_node_marked():
    # 3->2, 2->1, 1->2（环 1<->2），3 是入环者，三者都应被标记
    s = snap({1: 2, 2: 1, 3: 2}, [])
    _, cyclic = root_map(s, 0, [1, 2, 3])
    assert cyclic == {1, 2, 3}


# ---- 快照比对与合并 ------------------------------------------------------
def test_diff_snapshots_returns_segment_ranges_not_year_by_year():
    old = snap({2: 1, 3: 2, 4: 5}, [])
    new = snap({2: 1, 3: 2, 4: 5}, [(3, 4, 100, 110)])
    raws = diff_snapshots(old, new, [1, 2, 3, 4, 5], 100, 110)
    # 跨度 10 年但只产生 1 个变化段，不逐年扫描
    assert [(r.person_id, r.old_root, r.new_root, r.start_year, r.end_year)
            for r in raws] == [(3, 1, 5, 100, 110)]


def test_merge_adjacent_segments_with_same_change():
    old = snap({2: 1, 3: 2, 4: 5}, [])
    new = snap({2: 1, 3: 2, 4: 5}, [(3, 4, 100, 110), (3, 4, 110, 130)])
    raws = diff_snapshots(old, new, [1, 2, 3, 4, 5], 100, 130)
    merged = merge_changes(raws)
    assert merged == [
        {
            "person_id": 3,
            "old_branch_ancestor_id": 1,
            "new_branch_ancestor_id": 5,
            "year_ranges": [[100, 130]],  # 相邻且变化相同 -> 合并
        }
    ]


def test_gap_kept_as_separate_ranges():
    old = snap({2: 1, 3: 2, 4: 5}, [])
    new = snap({2: 1, 3: 2, 4: 5},
               [(3, 4, 100, 110), (3, 4, 120, 130)])
    raws = diff_snapshots(old, new, [1, 2, 3, 4, 5], 100, 130)
    merged = merge_changes(raws)
    assert merged[0]["year_ranges"] == [[100, 110], [120, 130]]


def test_diff_no_change_returns_empty():
    s = snap({1: 2}, [(3, 4, 100, 110)])
    assert diff_snapshots(s, s, [1, 2, 3, 4], 100, 110) == []


def test_diff_raises_on_cyclic_snapshot():
    good = snap({1: 2}, [])
    bad = snap({1: 2, 2: 1}, [])
    with pytest.raises(CycleError):
        diff_snapshots(good, bad, [1, 2], YEAR_MIN, YEAR_MAX)


# ---- 无限尾段的对外表示 --------------------------------------------------
def test_public_year_maps_sentinels_to_none():
    assert public_year(YEAR_MIN) is None
    assert public_year(YEAR_MAX) is None
    assert public_year(100) == 100
    assert public_ranges([[YEAR_MIN, 100], [100, YEAR_MAX]]) == [
        [None, 100], [100, None],
    ]
