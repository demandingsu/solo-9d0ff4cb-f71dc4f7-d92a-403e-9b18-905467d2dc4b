"""API 端到端测试：录入 -> 核谱 -> 确认 -> 重算 -> 冲突退回 -> 并发。"""

from __future__ import annotations

from fastapi.testclient import TestClient


# ---- 基础录入与核谱 ------------------------------------------------------
def test_health_and_docs(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    docs = client.get("/docs")
    assert docs.status_code == 200
    openapi = client.get("/openapi.json").json()
    assert "/reconcile" in openapi["paths"]


def test_gender_validation_on_person(client: TestClient) -> None:
    r = client.post("/persons", json={"name": "X", "gender": "X"})
    assert r.status_code == 422


def test_full_reconcile_flow(
    client: TestClient, make_person, add_record
) -> None:
    # 人物：1 张三（子），2 张甲（男），3 张乙（男），4 李氏（女），5 王氏（女）
    zhang_san = make_person("张三", "M")
    jia = make_person("张甲", "M")
    yi = make_person("张乙", "M")
    li = make_person("李氏", "F")
    wang = make_person("王氏", "F")

    # 生父位：张甲有两份家谱支持，张乙一份 -> 最优选张甲，得分 2
    add_record(zhang_san, jia, "father", "谱A")
    add_record(zhang_san, jia, "father", "谱B")
    add_record(zhang_san, yi, "father", "谱C")
    # 生母位：李氏、王氏各一份 -> 并列
    add_record(zhang_san, li, "mother", "谱A")
    add_record(zhang_san, wang, "mother", "谱B")

    r = client.get("/reconcile")
    assert r.status_code == 200
    body = r.json()
    assert body["feasible"] is True
    assert body["slot_count"] == 2
    assert body["max_total_score"] == 3
    assert body["retained_record_count"] == 3

    tree = {(e["slot"][0], e["slot"][1]): e for e in body["best_tree"]}
    assert tree[(zhang_san, "father")]["parent_id"] == jia
    assert set(tree[(zhang_san, "father")]["source_codes"]) == {"谱A", "谱B"}
    assert tree[(zhang_san, "father")]["score"] == 2

    # 生母位并列：两个候选都列出，且不能留空（留空总分只有 2，不是最优）
    mother_tie = next(t for t in body["tie_slots"] if t["slot"][1] == "mother")
    assert set(mother_tie["options"]) == {li, wang}
    assert mother_tie["can_leave_empty"] is False
    # 生父位无分歧，不出现在 tie_slots
    assert all(t["slot"][1] != "father" for t in body["tie_slots"])

    # 使用记录清单
    records = {x["id"]: x for x in client.get("/parent-records").json()}
    for rid in body["used_record_ids"]:
        assert rid in records


def test_role_gender_mismatch_rejected(
    client: TestClient, make_person, add_record
) -> None:
    child = make_person("子", "M")
    woman = make_person("女", "F")
    r = client.post(
        "/parent-records",
        json={
            "person_id": child,
            "parent_id": woman,
            "role": "father",
            "source_code": "谱A",
        },
    )
    assert r.status_code == 409
    assert "father" in r.json()["detail"]


def test_missing_person_returns_404(client: TestClient) -> None:
    r = client.post(
        "/parent-records",
        json={"person_id": 999, "parent_id": 888, "role": "father", "source_code": "A"},
    )
    assert r.status_code == 404


def test_idempotent_duplicate_source_record(
    client: TestClient, make_person, add_record
) -> None:
    child = make_person("子", "M")
    dad = make_person("父", "M")
    add_record(child, dad, "father", "谱A")
    add_record(child, dad, "father", "谱A")  # 同来源重复，幂等
    rows = client.get("/parent-records").json()
    assert len(rows) == 1
    # 另一来源仍可挂在同一候选下
    add_record(child, dad, "father", "谱B")
    body = client.get("/reconcile").json()
    assert body["max_total_score"] == 2


# ---- 上限 ----------------------------------------------------------------
def test_max_two_candidates_per_slot(
    client: TestClient, make_person, add_record
) -> None:
    child = make_person("子", "M")
    dads = [make_person(f"父{i}", "M") for i in range(3)]
    add_record(child, dads[0], "father", "A")
    add_record(child, dads[1], "father", "B")
    r = client.post(
        "/parent-records",
        json={
            "person_id": child,
            "parent_id": dads[2],
            "role": "father",
            "source_code": "C",
        },
    )
    assert r.status_code == 409
    assert "2 个候选" in r.json()["detail"]


def test_max_twelve_slots(client: TestClient, make_person, add_record) -> None:
    # 6 个人各占 father/mother 两个槽位 = 12
    people = [make_person(f"P{i}", "M") for i in range(6)]
    dad_pool = [make_person(f"D{i}", "M") for i in range(3)]
    mom_pool = [make_person(f"M{i}", "F") for i in range(3)]
    for p in people:
        add_record(p, dad_pool[p % 3], "father", "A")
        add_record(p, mom_pool[p % 3], "mother", "A")
    body = client.get("/reconcile").json()
    assert body["slot_count"] == 12

    # 第 7 个人开新槽位 -> 拒绝
    extra_child = make_person("P6", "M")
    r = client.post(
        "/parent-records",
        json={
            "person_id": extra_child,
            "parent_id": dad_pool[0],
            "role": "father",
            "source_code": "A",
        },
    )
    assert r.status_code == 409
    assert "12" in r.json()["detail"]


# ---- 成环 ----------------------------------------------------------------
def test_reconcile_avoids_cycles(
    client: TestClient, make_person, add_record
) -> None:
    a, b, c = (make_person(n, "M") for n in ("甲", "乙", "丙"))
    add_record(a, b, "father", "谱A")  # 甲 -> 乙
    add_record(b, c, "father", "谱A")  # 乙 -> 丙
    add_record(c, a, "father", "谱A")  # 丙 -> 甲（成环三角）
    body = client.get("/reconcile").json()
    assert body["feasible"] is True
    # 最多保留 2 条，且每条边都是单来源 -> 总分 2
    assert body["max_total_score"] == 2
    assert len(body["best_tree"]) == 2
    # 并列最优：每个槽位都可能被留空
    assert len(body["tie_slots"]) == 3
    assert all(t["can_leave_empty"] for t in body["tie_slots"])


# ---- 编辑确认 ------------------------------------------------------------
def test_confirmation_forced_on_reconcile(
    client: TestClient, make_person, add_record
) -> None:
    child = make_person("子", "M")
    strong = make_person("强势候选", "M")  # 2 来源
    weak = make_person("弱势候选", "M")  # 1 来源
    add_record(child, strong, "father", "A")
    add_record(child, strong, "father", "B")
    add_record(child, weak, "father", "C")

    # 确认弱势候选
    r = client.post(
        "/confirmations",
        json={"person_id": child, "role": "father", "parent_id": weak},
    )
    assert r.status_code == 201
    assert r.json()["source_record_id"]

    body = client.get("/reconcile").json()
    edge = body["best_tree"][0]
    assert edge["parent_id"] == weak
    assert edge["confirmed"] is True
    assert body["max_total_score"] == 1  # 只保留弱候选那 1 条
    assert len(body["confirmed_edges"]) == 1
    assert body["confirmed_edges"][0]["parent_id"] == weak
    # 已确认槽位不允许出现在分歧中
    assert all(t["slot"] != [child, "father"] for t in body["tie_slots"])


def test_confirm_without_record_rejected(
    client: TestClient, make_person
) -> None:
    child = make_person("子", "M")
    dad = make_person("父", "M")
    r = client.post(
        "/confirmations",
        json={"person_id": child, "role": "father", "parent_id": dad},
    )
    assert r.status_code == 409
    assert client.get("/confirmations").json() == []


def test_conflicting_confirmation_rolled_back(
    client: TestClient, make_person, add_record
) -> None:
    child = make_person("子", "M")
    dad1 = make_person("父一", "M")
    dad2 = make_person("父二", "M")
    add_record(child, dad1, "father", "A")
    add_record(child, dad2, "father", "B")

    r1 = client.post(
        "/confirmations",
        json={"person_id": child, "role": "father", "parent_id": dad1},
    )
    assert r1.status_code == 201

    before = client.get("/reconcile").json()
    r2 = client.post(
        "/confirmations",
        json={"person_id": child, "role": "father", "parent_id": dad2},
    )
    assert r2.status_code == 409
    assert "冲突" in r2.json()["detail"]

    # 原确认与核谱结果照旧
    confs = client.get("/confirmations").json()
    assert len(confs) == 1 and confs[0]["parent_id"] == dad1
    after = client.get("/reconcile").json()
    assert after == before


def test_cyclic_confirmation_rolled_back(
    client: TestClient, make_person, add_record
) -> None:
    a, b = (make_person(n, "M") for n in ("甲", "乙"))
    add_record(a, b, "father", "A")
    add_record(b, a, "father", "A")

    r1 = client.post(
        "/confirmations",
        json={"person_id": a, "role": "father", "parent_id": b},
    )
    assert r1.status_code == 201
    # 再确认 b->a 会与 a->b 成环
    r2 = client.post(
        "/confirmations",
        json={"person_id": b, "role": "father", "parent_id": a},
    )
    assert r2.status_code == 409
    assert "环路" in r2.json()["detail"]
    confs = client.get("/confirmations").json()
    assert len(confs) == 1 and confs[0]["person_id"] == a

    # 核谱仍可行：已确认 a->b 保留，b 的槽位留空
    body = client.get("/reconcile").json()
    assert body["feasible"] is True
    assert body["max_total_score"] == 1


def test_delete_confirmation_restores_choice(
    client: TestClient, make_person, add_record
) -> None:
    child = make_person("子", "M")
    strong = make_person("强势", "M")
    weak = make_person("弱势", "M")
    add_record(child, strong, "father", "A")
    add_record(child, strong, "father", "B")
    add_record(child, weak, "father", "C")
    client.post(
        "/confirmations",
        json={"person_id": child, "role": "father", "parent_id": weak},
    )
    assert client.get("/reconcile").json()["max_total_score"] == 1

    r = client.delete(f"/confirmations/{child}/father")
    assert r.status_code == 200
    body = client.get("/reconcile").json()
    assert body["max_total_score"] == 2
    assert body["best_tree"][0]["parent_id"] == strong


# ---- 并发 ----------------------------------------------------------------
# 注意：Starlette TestClient 经单一门户串行执行请求，无法复现真实竞态。
# 以下两个用例直接对同一个数据库文件开多线程、多连接调用仓库层，
# 覆盖进程内 RLock 与 fcntl 文件锁的写串行化路径。
def test_concurrent_conflicting_confirms_only_one_wins(
    tmp_path, make_person, add_record
) -> None:
    from app.database import Database
    from app.repository import ConflictError, confirm_parent, create_parent_record

    db = Database(tmp_path / "concurrent.db")
    setup = db.connect()
    try:
        # 4 个子女、各一个 father 槽位、每槽 2 候选，共 8 个候选
        jobs: list[tuple[int, int]] = []
        for i in range(4):
            child_id = setup.execute(
                "INSERT INTO person(name, gender) VALUES (?, 'M')", (f"子{i}",)
            ).lastrowid
            for j in range(2):
                dad = setup.execute(
                    "INSERT INTO person(name, gender) VALUES (?, 'M')",
                    (f"父{i}-{j}",),
                ).lastrowid
                create_parent_record(
                    db, setup, child_id, dad, "father", f"S{i}-{j}"
                )
                jobs.append((child_id, dad))
    finally:
        setup.close()

    outcomes: list[int] = []

    def worker(job: tuple[int, int]) -> None:
        child_id, parent_id = job
        conn = db.connect()
        try:
            confirm_parent(db, conn, child_id, "father", parent_id)
            outcomes.append(201)
        except ConflictError:
            outcomes.append(409)
        finally:
            conn.close()

    import concurrent.futures as cf

    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, jobs))

    # 每槽位两个线程竞争，恰好一个成功 -> 4 成功 / 4 冲突
    assert outcomes.count(201) == 4
    assert outcomes.count(409) == 4
    check = db.connect()
    try:
        rows = check.execute("SELECT COUNT(*) AS c FROM confirmation").fetchone()
        assert rows["c"] == 4
        # 每个槽位至多一条确认
        dupes = check.execute(
            "SELECT person_id, role, COUNT(*) AS c FROM confirmation "
            "GROUP BY person_id, role HAVING c > 1"
        ).fetchall()
        assert dupes == []
    finally:
        check.close()


def test_concurrent_record_inserts_respect_slot_limit(
    tmp_path,
) -> None:
    from app.database import Database
    from app.repository import ConflictError, create_parent_record

    db = Database(tmp_path / "concurrent2.db")
    setup = db.connect()
    try:
        child = setup.execute(
            "INSERT INTO person(name, gender) VALUES ('子','M')"
        ).lastrowid
        dads = [
            setup.execute(
                "INSERT INTO person(name, gender) VALUES (?, 'M')", (f"父{i}",)
            ).lastrowid
            for i in range(6)
        ]
    finally:
        setup.close()

    outcomes: list[int] = []

    def worker(parent_id: int) -> None:
        conn = db.connect()
        try:
            create_parent_record(db, conn, child, parent_id, "father", f"S{parent_id}")
            outcomes.append(201)
        except ConflictError:
            outcomes.append(409)
        finally:
            conn.close()

    import concurrent.futures as cf

    with cf.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, dads))

    assert outcomes.count(201) == 2
    assert outcomes.count(409) == 4
    check = db.connect()
    try:
        rows = check.execute(
            "SELECT COUNT(*) AS c FROM parent_record"
        ).fetchone()
        assert rows["c"] == 2
    finally:
        check.close()
