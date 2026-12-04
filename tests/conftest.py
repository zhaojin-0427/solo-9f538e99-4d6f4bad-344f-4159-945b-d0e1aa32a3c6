"""pytest 公共夹具：每个测试一个临时 SQLite 与 FastAPI TestClient。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.demo_data import CONFLICT_ACT, DEMO_ACT, SEED_DECISIONS  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test_shenyin.db'}"
    app = create_app(database_url=db_url)
    with TestClient(app) as c:
        c.db_path = tmp_path / "test_shenyin.db"  # type: ignore[attr-defined]
        yield c


def import_demo(client: TestClient, with_seed_decisions: bool = True) -> None:
    for payload in (DEMO_ACT, CONFLICT_ACT):
        resp = client.post("/api/acts", json=payload.model_dump())
        assert resp.status_code == 200, resp.text
    if with_seed_decisions:
        for sense_code, reading_code in SEED_DECISIONS.items():
            resp = client.post(
                f"/api/senses/{sense_code}/decision",
                json={"reading_code": reading_code, "action": "confirm",
                      "reviewer": "seed-test"},
            )
            assert resp.status_code == 200, resp.text


def reading_code_to_id(client: TestClient, act_code: str) -> dict[str, int]:
    detail = client.get(f"/api/acts/{act_code}").json()
    mapping: dict[str, int] = {}
    for sense in detail["senses"]:
        for rd in sense["readings"]:
            if rd.get("reading_code"):
                mapping[rd["reading_code"]] = rd["reading_id"]
    return mapping


@pytest.fixture()
def demo_client(client: TestClient) -> TestClient:
    import_demo(client)
    return client
