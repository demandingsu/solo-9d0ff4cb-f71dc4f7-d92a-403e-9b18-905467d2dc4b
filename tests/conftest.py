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
    return database.configure(tmp_path / "test.db")


@pytest.fixture()
def client(tmp_db: database.Database) -> TestClient:
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def make_person(client: TestClient):
    def _make(name: str, gender: str = "M") -> int:
        r = client.post("/persons", json={"name": name, "gender": gender})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    return _make


@pytest.fixture()
def confirm_father(client: TestClient):
    def _confirm(person_id: int, father_id: int):
        r = client.post(
            "/birth-fathers", json={"person_id": person_id, "father_id": father_id}
        )
        assert r.status_code == 201, r.text
        return r.json()

    return _confirm
