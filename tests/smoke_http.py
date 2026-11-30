"""对运行中的 uvicorn 做端到端 HTTP 冒烟（与应用代码分离，手动运行）。

用法：
    GENEALOGY_DB=/tmp/smoke.db uvicorn app.main:app --port 8000 &
    python tests/smoke_http.py
"""

import json
import os
import urllib.error
import urllib.request

BASE = os.environ.get("SMOKE_BASE", "http://127.0.0.1:8000")


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, object]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw)
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def main() -> None:
    def person(name: str, gender: str = "M") -> int:
        status, body = call("POST", "/persons", {"name": name, "gender": gender})
        assert status == 201, body
        return body["id"]

    # 两支：A 支 A<-B<-X；C 支 C<-D
    a = person("支祖A")
    b = person("B")
    x = person("X")
    c = person("支祖C")
    d = person("D")
    print("persons:", dict(A=a, B=b, X=x, C=c, D=d))

    for child, father in ((b, a), (x, b), (d, c)):
        status, body = call("POST", "/birth-fathers",
                            {"person_id": child, "father_id": father})
        assert status == 201, body
    print("birth fathers confirmed; X@50 root =",
          call("GET", f"/trace?person_id={x}&year=50")[1]["branch_ancestor_id"])

    # 补记：X 在 [100,110) 随嗣父 D 入支
    status, body = call("POST", "/adoptions", {
        "person_id": x, "adoptive_father_id": d,
        "start_year": 100, "end_year": 110,
    })
    assert status == 201, body
    aid = body["adoption"]["id"]
    print("adoption created:", body["adoption"])
    print("branch changes:", json.dumps(body["changed_persons"], ensure_ascii=False))
    assert body["changed_persons"][0]["old_branch_ancestor_id"] == a
    assert body["changed_persons"][0]["new_branch_ancestor_id"] == c

    # 半开边界：100 算入、110 不算
    assert call("GET", f"/trace?person_id={x}&year=100")[1]["branch_ancestor_id"] == c
    assert call("GET", f"/trace?person_id={x}&year=110")[1]["branch_ancestor_id"] == a

    # 重叠 409；端点相接 201
    status, body = call("POST", "/adoptions", {
        "person_id": x, "adoptive_father_id": d,
        "start_year": 105, "end_year": 108})
    assert status == 409, body
    print("overlap rejected:", body["detail"][:40], "...")
    status, _ = call("POST", "/adoptions", {
        "person_id": x, "adoptive_father_id": d,
        "start_year": 110, "end_year": 120})
    assert status == 201

    # 更正：把首条扩成 [95,110)，新增两段变化
    status, body = call("PATCH", f"/adoptions/{aid}",
                        {"start_year": 95, "end_year": 110})
    assert status == 200, body
    print("after correction ranges:",
          body["changed_persons"][0]["year_ranges"])

    # 条件成环：让 B 入嗣到 X（X 生父链指向 B），任一年成环 -> 409 整次退回
    status, body = call("POST", "/adoptions", {
        "person_id": b, "adoptive_father_id": x,
        "start_year": 300, "end_year": 310})
    assert status == 409, body
    print("conditional cycle rejected:", body["detail"][:40], "...")

    # 撤销：支祖恢复
    status, body = call("DELETE", f"/adoptions/{aid}")
    assert status == 200
    print("revoke changes:", json.dumps(body["changed_persons"], ensure_ascii=False))
    assert call("GET", f"/trace?person_id={x}&year=100")[1]["branch_ancestor_id"] == a

    status, body = call("GET", "/openapi.json")
    paths = body["paths"]
    print("docs status:", call("GET", "/docs")[0])
    print("openapi routes:", len(paths), "->", sorted(paths))
    assert call("GET", "/docs")[0] == 200
    print("SMOKE OK")


if __name__ == "__main__":
    main()
