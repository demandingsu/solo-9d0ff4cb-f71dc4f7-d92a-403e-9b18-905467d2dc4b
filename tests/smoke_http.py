"""对运行中的 uvicorn 做端到端 HTTP 冒烟（与应用代码分离，手动运行）。"""

import json
import urllib.request

BASE = "http://127.0.0.1:8000"


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, object]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def main() -> None:
    # 人物
    _, san = call("POST", "/persons", {"name": "张三", "gender": "M"})
    _, jia = call("POST", "/persons", {"name": "张甲", "gender": "M"})
    _, yi = call("POST", "/persons", {"name": "张乙", "gender": "M"})
    _, li = call("POST", "/persons", {"name": "李氏", "gender": "F"})
    _, wang = call("POST", "/persons", {"name": "王氏", "gender": "F"})
    ids = dict(san=san["id"], jia=jia["id"], yi=yi["id"], li=li["id"], wang=wang["id"])
    print("persons:", ids)

    def rec(child, parent, role, src):
        status, body = call("POST", "/parent-records", {
            "person_id": ids[child], "parent_id": ids[parent],
            "role": role, "source_code": src,
        })
        assert status == 201, body
        return body["id"]

    r1 = rec("san", "jia", "father", "谱A")
    r2 = rec("san", "jia", "father", "谱B")
    r3 = rec("san", "yi", "father", "谱C")
    r4 = rec("san", "li", "mother", "谱A")
    r5 = rec("san", "wang", "mother", "谱B")
    print("records:", [r1, r2, r3, r4, r5])

    status, body = call("GET", "/reconcile")
    assert status == 200
    print("reconcile #1:", json.dumps(body, ensure_ascii=False, indent=2))
    assert body["max_total_score"] == 3
    assert sorted(body["used_record_ids"]) == sorted([r1, r2, r4]) or \
        sorted(body["used_record_ids"]) == sorted([r1, r2, r5])

    # 确认低分候选张乙 -> 重算必须保留
    status, body = call("POST", "/confirmations", {
        "person_id": ids["san"], "role": "father", "parent_id": ids["yi"],
    })
    assert status == 201, body
    status, body = call("GET", "/reconcile")
    father_edge = next(e for e in body["best_tree"] if e["slot"][1] == "father")
    assert father_edge["parent_id"] == ids["yi"] and father_edge["confirmed"]
    assert body["max_total_score"] == 2
    print("reconcile #2 (confirmed 张乙): score =", body["max_total_score"])

    # 冲突确认 -> 409，原确认照旧
    status, body = call("POST", "/confirmations", {
        "person_id": ids["san"], "role": "father", "parent_id": ids["jia"],
    })
    assert status == 409, body
    print("conflicting confirm rejected:", body["detail"])
    status, body = call("GET", "/reconcile")
    assert body["confirmed_edges"][0]["parent_id"] == ids["yi"]

    # 上限：第三候选 409
    _, bing = call("POST", "/persons", {"name": "张丙", "gender": "M"})
    status, body = call("POST", "/parent-records", {
        "person_id": ids["san"], "parent_id": bing["id"],
        "role": "father", "source_code": "谱D",
    })
    assert status == 409, body
    print("third candidate rejected:", body["detail"])

    print("SMOKE OK")


if __name__ == "__main__":
    main()
