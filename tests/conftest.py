"""pytest 夹具：每个测试一个临时 SQLite + TestClient。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# 兼容无 venv 环境：本地 .pylibs 依赖目录
ROOT = Path(__file__).resolve().parents[1]
PYLIBS = ROOT / ".pylibs"
if PYLIBS.exists() and str(PYLIBS) not in sys.path:
    sys.path.insert(0, str(PYLIBS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import database  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def tmp_db(tmp_path: Path) -> database.Database:
    db = database.configure(tmp_path / "test.db")
    return db


@pytest.fixture()
def client(tmp_db: database.Database) -> TestClient:
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def make_person(client: TestClient):
    def _make(name: str, gender: str) -> int:
        r = client.post("/persons", json={"name": name, "gender": gender})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    return _make


@pytest.fixture()
def add_record(client: TestClient):
    def _add(person_id: int, parent_id: int, role: str, source_code: str):
        r = client.post(
            "/parent-records",
            json={
                "person_id": person_id,
                "parent_id": parent_id,
                "role": role,
                "source_code": source_code,
            },
        )
        assert r.status_code in (201,), r.text
        return r.json()

    return _add
