"""失败测乙（吨账裂事务埋雷案）：总览把裂账当齐套假绿。

埋雷后果：裂事务崩电残留「吨有边无 / 边有吨无」裂账，总览无对账口，
把裂账当齐套假绿。本测直接向库内注入两种裂账残留（模拟埋雷期崩电），
验收总览轮询的吨账对账口必须逐笔点破，不得假绿。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_FILE = ROOT / "data" / "bug_settle_tx_fake.db"

from app import app  # noqa: E402


@pytest.fixture(scope="module")
def isolated_db():
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    yield DB_FILE


@pytest.fixture(scope="module")
def client(isolated_db):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _auth(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_overview_never_fake_green_on_split_ledger(client):
    """裂账残留必须被对账口点破：主有边无、边有主无各一笔。"""
    h = _auth(client)

    # 基线：种子账齐套，对账口须报无裂
    r0 = client.get("/api/audit/settle-ledger-check", headers=h)
    assert r0.status_code == 200, "总览缺吨账对账口，裂账只能被当齐套假绿"
    base = r0.json()
    assert base["ok"] is True and base["split_count"] == 0, f"种子账应齐套：{base}"

    # 注入裂账残留（模拟埋雷期两次崩电）：
    # 1) 主有边无——吨账 posted 落库、矿批态未同窗（lot 6 仍 assaying）
    # 2) 边有主无——矿批态先行 settling、吨账主表缺失（lot 5）
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO settle_tonnes(code,lot_id,grade_cert_id,moisture_cut_id,dry_tonnes,"
            "payable_cu_t,status,posted_at,posted_by,note) "
            "VALUES('ST-SPLIT-MAIN',6,1,1,1000,10,'posted',?,'assayer','裂事务崩电残留')",
            (time.time(),),
        )
        conn.execute("UPDATE ore_lots SET status='settling' WHERE id=5")
        conn.commit()

    r = client.get("/api/audit/settle-ledger-check", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False, f"裂账被当齐套假绿：{body}"
    assert body["split_count"] == 2, f"两笔裂账须全数点破：{body}"
    assert any(row["code"] == "ST-SPLIT-MAIN" for row in body["main_without_edge"]), (
        f"主有边无未点破：{body['main_without_edge']}"
    )
    assert any(row["lot_id"] == 5 for row in body["edge_without_main"]), (
        f"边有主无未点破：{body['edge_without_main']}"
    )

    # 总览接口本身仍在，但假绿已被对账口戳破（总览页轮询该口示红）
    dash = client.get("/api/dashboard", headers=h)
    assert dash.status_code == 200, dash.text
