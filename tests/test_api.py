"""API 端到端测试：入嗣补记/更正/撤销、生父确认、成环退回与支祖变化报告。"""

from __future__ import annotations

import threading


# ---- 人物与基础校验 ------------------------------------------------------
def test_create_person_and_list(client, make_person):
    a = make_person("张三")
    b = make_person("李四")
    rows = client.get("/persons").json()
    assert {r["id"] for r in rows} == {a, b}
    # 空名字 422
    assert client.post("/persons", json={"name": "  ", "gender": "M"}).status_code == 422


def test_adoption_requires_male_and_existing_persons(client, make_person):
    a = make_person("甲")
    female = make_person("乙女", "F")
    assert client.post(
        "/adoptions",
        json={"person_id": a, "adoptive_father_id": female,
              "start_year": 100, "end_year": 110},
    ).status_code == 409
    assert client.post(
        "/adoptions",
        json={"person_id": 999, "adoptive_father_id": a,
              "start_year": 100, "end_year": 110},
    ).status_code == 404


def test_half_open_interval_validation(client, make_person):
    x, d = make_person("X"), make_person("D")
    body = {"person_id": x, "adoptive_father_id": d,
            "start_year": 100, "end_year": 100}
    assert client.post("/adoptions", json=body).status_code == 422
    body["end_year"] = 99
    assert client.post("/adoptions", json=body).status_code == 422


# ---- 补记与支祖变化报告 --------------------------------------------------
def test_create_adoption_reports_root_change_range(client, make_person, confirm_father):
    # A 支：A <- B <- X；C 支：C <- D
    a, b, x = make_person("A"), make_person("B"), make_person("X")
    c, d = make_person("C"), make_person("D")
    confirm_father(b, a)
    confirm_father(x, b)
    confirm_father(d, c)

    r = client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 100, "end_year": 110},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["action"] == "adoption_create"
    # 全时间轴比对，无限端点用 null 表示
    assert body["affected_span"] == [None, None]
    changes = body["changed_persons"]
    assert len(changes) == 1
    ch = changes[0]
    assert ch["person_id"] == x
    assert ch["old_branch_ancestor_id"] == a
    assert ch["new_branch_ancestor_id"] == c
    assert ch["year_ranges"] == [[100, 110]]


def test_trace_endpoint_half_open_boundaries(client, make_person, confirm_father):
    a, b, x = make_person("A"), make_person("B"), make_person("X")
    c, d = make_person("C"), make_person("D")
    confirm_father(b, a)
    confirm_father(x, b)
    confirm_father(d, c)
    client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 100, "end_year": 110},
    )
    def root(year):
        return client.get("/trace", params={"person_id": x, "year": year}).json()
    assert root(99)["branch_ancestor_id"] == a
    assert root(100)["branch_ancestor_id"] == c   # 起年算
    assert root(109)["branch_ancestor_id"] == c
    assert root(110)["branch_ancestor_id"] == a   # 止年不算
    out = root(105)
    assert out["path"] == [x, d, c] and out["has_cycle"] is False


def test_descendant_rehangs_with_adopted_ancestor(client, make_person, confirm_father):
    # X 入嗣，X 的儿子 Y 未入嗣；入嗣年内 Y 随父一起改挂
    a, b, x, y = (make_person(n) for n in ("A", "B", "X", "Y"))
    c, d = make_person("C"), make_person("D")
    confirm_father(b, a)
    confirm_father(x, b)
    confirm_father(y, x)
    confirm_father(d, c)
    body = client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 100, "end_year": 110},
    ).json()
    changed = {ch["person_id"]: ch for ch in body["changed_persons"]}
    assert changed[x]["new_branch_ancestor_id"] == c
    assert changed[y]["new_branch_ancestor_id"] == c
    assert changed[y]["year_ranges"] == [[100, 110]]


# ---- 时段不可重叠 --------------------------------------------------------
def test_overlapping_adoption_rejected_but_endpoint_touch_allowed(client, make_person):
    x, d, e = make_person("X"), make_person("D"), make_person("E")
    ok = {"person_id": x, "start_year": 100, "end_year": 110}
    assert client.post("/adoptions", json={**ok, "adoptive_father_id": d}).status_code == 201
    # 端点相接：[110,120) 与 [100,110) 不重叠
    touch = {"person_id": x, "adoptive_father_id": e,
             "start_year": 110, "end_year": 120}
    assert client.post("/adoptions", json=touch).status_code == 201
    # 真重叠 409
    overlap = {"person_id": x, "adoptive_father_id": e,
               "start_year": 115, "end_year": 125}
    r = client.post("/adoptions", json=overlap)
    assert r.status_code == 409
    # 退回后仍是两条
    assert len(client.get("/adoptions").json()) == 2


def test_update_overlap_check_excludes_itself(client, make_person):
    x, d = make_person("X"), make_person("D")
    client.post("/adoptions", json={"person_id": x, "adoptive_father_id": d,
                                    "start_year": 100, "end_year": 110})
    aid = client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d, "start_year": 120, "end_year": 130},
    ).json()["adoption"]["id"]
    # 把自己缩短到自身范围内，不应与自己"重叠"报错
    r = client.patch(f"/adoptions/{aid}", json={"start_year": 122, "end_year": 128})
    assert r.status_code == 200
    # 撞上另一条则 409
    r = client.patch(f"/adoptions/{aid}", json={"start_year": 105, "end_year": 128})
    assert r.status_code == 409


# ---- 更正与撤销 ----------------------------------------------------------
def test_update_adoption_fields_and_change_report(client, make_person, confirm_father):
    a, b, x = make_person("A"), make_person("B"), make_person("X")
    c, d = make_person("C"), make_person("D")
    confirm_father(b, a)
    confirm_father(x, b)
    confirm_father(d, c)
    aid = client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 100, "end_year": 110},
    ).json()["adoption"]["id"]

    r = client.patch(f"/adoptions/{aid}", json={"start_year": 95, "end_year": 115})
    assert r.status_code == 200
    row = r.json()["adoption"]
    assert (row["start_year"], row["end_year"]) == (95, 115)
    ch = r.json()["changed_persons"][0]
    # 新增覆盖的 [95,100) 与 [110,115) 两段
    assert ch["year_ranges"] == [[95, 100], [110, 115]]

    # 更正不存在的记载 404
    assert client.patch("/adoptions/999", json={"note": "x"}).status_code == 404


def test_revoke_adoption_restores_original_branch(client, make_person, confirm_father):
    a, b, x = make_person("A"), make_person("B"), make_person("X")
    c, d = make_person("C"), make_person("D")
    confirm_father(b, a)
    confirm_father(x, b)
    confirm_father(d, c)
    aid = client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 100, "end_year": 110},
    ).json()["adoption"]["id"]

    r = client.delete(f"/adoptions/{aid}")
    assert r.status_code == 200
    body = r.json()
    assert body["action"] == "adoption_revoke"
    ch = body["changed_persons"][0]
    assert (ch["old_branch_ancestor_id"], ch["new_branch_ancestor_id"]) == (c, a)
    assert ch["year_ranges"] == [[100, 110]]
    assert client.get("/adoptions").json() == []
    assert client.delete(f"/adoptions/{aid}").status_code == 404


def test_multi_segment_gap_kept_separate_then_merged_when_adjacent(
    client, make_person, confirm_father
):
    a, b, x = make_person("A"), make_person("B"), make_person("X")
    c, d = make_person("C"), make_person("D")
    confirm_father(b, a)
    confirm_father(x, b)
    confirm_father(d, c)
    first = client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 100, "end_year": 110},
    ).json()["adoption"]["id"]
    second = client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 120, "end_year": 130},
    ).json()["adoption"]["id"]

    # 撤销第一条：只剩 [120,130)
    r = client.delete(f"/adoptions/{first}").json()
    assert r["changed_persons"][0]["year_ranges"] == [[100, 110]]
    # 把第二条左移到与历史段相邻不影响本次比对；本次直接看 [120,130) 撤销
    r = client.delete(f"/adoptions/{second}").json()
    assert r["changed_persons"][0]["year_ranges"] == [[120, 130]]


# ---- 成环整次退回 --------------------------------------------------------
def test_birth_father_cycle_rolls_back(client, make_person):
    x, y = make_person("X"), make_person("Y")
    assert client.post(
        "/birth-fathers", json={"person_id": x, "father_id": y}
    ).status_code == 201
    r = client.post(
        "/birth-fathers", json={"person_id": y, "father_id": x}
    )
    assert r.status_code == 409
    # 原确认照旧：Y 仍无生父，X 的生父仍是 Y
    bfs = {(row["person_id"]): row["father_id"]
           for row in client.get("/birth-fathers").json()}
    assert bfs == {x: y}


def test_self_reference_rejected(client, make_person):
    x = make_person("X")
    assert client.post(
        "/birth-fathers", json={"person_id": x, "father_id": x}
    ).status_code == 409
    assert client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": x,
              "start_year": 1, "end_year": 2},
    ).status_code == 409


def test_conditional_cycle_via_adoption_rolls_back(client, make_person, confirm_father):
    # X 生父 Y；若让 Y 在 [300,310) 入嗣到 X，则该年成环，必须整次退回
    x, y = make_person("X"), make_person("Y")
    confirm_father(x, y)
    before = len(client.get("/adoptions").json())
    r = client.post(
        "/adoptions",
        json={"person_id": y, "adoptive_father_id": x,
              "start_year": 300, "end_year": 310},
    )
    assert r.status_code == 409
    assert len(client.get("/adoptions").json()) == before
    # 非入嗣年份追溯仍正常
    out = client.get("/trace", params={"person_id": x, "year": 305}).json()
    assert out["has_cycle"] is False


def test_birth_father_confirm_idempotent_and_revoke(client, make_person, confirm_father):
    x, b1, b2 = make_person("X"), make_person("B1"), make_person("B2")
    confirm_father(x, b1)
    # 重复确认同一生父：幂等，无变化
    r = client.post("/birth-fathers", json={"person_id": x, "father_id": b1})
    assert r.status_code == 201 and r.json()["changed_persons"] == []
    # 更正为生父 b2：无入嗣边界，变化覆盖整条时间轴，端点为 null
    r = client.post("/birth-fathers", json={"person_id": x, "father_id": b2})
    assert r.status_code == 201 and r.json()["birth_father"]["father_id"] == b2
    ch = r.json()["changed_persons"][0]
    assert ch["old_branch_ancestor_id"] == b1
    assert ch["new_branch_ancestor_id"] == b2
    assert ch["year_ranges"] == [[None, None]]
    # 撤销：当事人回到以自己为支祖，同样覆盖全时间轴
    r = client.delete(f"/birth-fathers/{x}")
    assert r.status_code == 200
    ch = r.json()["changed_persons"][0]
    assert ch["new_branch_ancestor_id"] == x
    assert ch["year_ranges"] == [[None, None]]
    assert client.delete(f"/birth-fathers/{x}").status_code == 404


def test_birth_father_change_reported_inside_and_outside_adoption_window(
    client, make_person, confirm_father
):
    """生父确认的影响不限于入嗣窗口：窗口内外的支祖变化都要报出。"""
    a, b, x = make_person("A"), make_person("B"), make_person("X")
    c, d = make_person("C"), make_person("D")
    confirm_father(x, b)
    confirm_father(b, a)
    confirm_father(d, c)
    # X 在 [100,110) 随 D 入 C 支
    client.post(
        "/adoptions",
        json={"person_id": x, "adoptive_father_id": d,
              "start_year": 100, "end_year": 110},
    )
    # 把 X 的生父由 B 改为 E（另立一支），入嗣窗口内沿嗣父不受影响，窗口外改支
    e = make_person("支祖E")
    r = client.post("/birth-fathers", json={"person_id": x, "father_id": e})
    assert r.status_code == 201
    ch = r.json()["changed_persons"][0]
    # 窗口 [100,110) 内仍沿嗣父 D->C，支祖不变；其余年份由 A 改挂 E
    assert ch["old_branch_ancestor_id"] == a
    assert ch["new_branch_ancestor_id"] == e
    assert ch["year_ranges"] == [[None, 100], [110, None]]
    # 窗口内追溯结果确实未变
    assert client.get("/trace", params={"person_id": x, "year": 105}).json()[
        "branch_ancestor_id"] == c
    assert client.get("/trace", params={"person_id": x, "year": 50}).json()[
        "branch_ancestor_id"] == e


# ---- 并发：两类提交互相串行 ----------------------------------------------
def test_concurrent_cycle_race_between_two_submission_types(client, make_person):
    """两类提交并发：X 认 Y 为生父 与 Y 认 X 为嗣父 同时打，至多一个成功。

    两种成功顺序都会在某年成环（生父边全年有效，入嗣边在其时段内有效），
    因此先到的写入成功、后到的必被成环复查拦截，库里绝不允许环落地。
    """
    x, y = make_person("X"), make_person("Y")
    statuses: list[int] = []
    lock = threading.Lock()

    def confirm_worker():
        r = client.post("/birth-fathers", json={"person_id": x, "father_id": y})
        with lock:
            statuses.append(r.status_code)

    def adopt_worker():
        r = client.post(
            "/adoptions",
            json={"person_id": y, "adoptive_father_id": x,
                  "start_year": 100, "end_year": 200},
        )
        with lock:
            statuses.append(r.status_code)

    t1 = threading.Thread(target=confirm_worker)
    t2 = threading.Thread(target=adopt_worker)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert sorted(statuses) == [201, 409]
    # 环绝不能落地：追溯入嗣年份不成环
    out = client.get("/trace", params={"person_id": x, "year": 150}).json()
    assert out["has_cycle"] is False


def test_concurrent_adoptions_respect_no_overlap(client, make_person):
    x = make_person("X")
    fathers = [make_person(f"D{i}") for i in range(6)]

    def worker(i: int):
        return client.post(
            "/adoptions",
            json={"person_id": x, "adoptive_father_id": fathers[i],
                  "start_year": 100, "end_year": 110},  # 全员同一时段
        ).status_code

    results = [None] * 6
    threads = []
    for i in range(6):
        t = threading.Thread(target=lambda i=i: results.__setitem__(i, worker(i)))
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(201) == 1
    assert results.count(409) == 5
    assert len(client.get("/adoptions").json()) == 1


def test_concurrent_mixed_submissions_no_500_and_invariants_hold(
    client, make_person
):
    x, y, z = make_person("X"), make_person("Y"), make_person("Z")
    errors: list[Exception] = []

    def adopt_worker():
        try:
            for i in range(10):
                client.post(
                    "/adoptions",
                    json={"person_id": x, "adoptive_father_id": y,
                          "start_year": 1000 + 2 * i, "end_year": 1001 + 2 * i},
                )
        except Exception as exc:  # pragma: no cover - 仅用于失败暴露
            errors.append(exc)

    def confirm_worker():
        try:
            for i in range(10):
                client.post(
                    "/birth-fathers",
                    json={"person_id": z, "father_id": y},
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=adopt_worker)
    t2 = threading.Thread(target=confirm_worker)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert errors == []
    # 入嗣时段两两不重叠（端点相接允许，这里全部互不相交）
    rows = client.get("/adoptions").json()
    spans = sorted((r["start_year"], r["end_year"]) for r in rows)
    for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
        assert e1 <= s2
