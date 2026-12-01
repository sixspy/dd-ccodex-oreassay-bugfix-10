"""关键路径：扣湿、交割、发运与退样。"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

dbmod.DB_PATH = ROOT / "data" / "test_paths.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def auth(client, user="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_settle_requires_moisture_lock(client):
    h = auth(client, "assayer", "assay123")
    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": f"ST-BAD-{int(time.time())}",
            "lot_id": 1,
            "grade_cert_id": 1,
            "moisture_cut_id": 3,
        },
    )
    assert r.status_code == 409


def test_settle_post_after_lock(client):
    h = auth(client, "assayer", "assay123")
    # 吨账裂事务埋雷案修复后禁双数：已立 posted 吨账的矿批（如矿批3）拒再交割，
    # 故用全新矿批链验证正常过账（pytest-randomly 同模块共享库，码号带随机缀）
    ts = f"{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-P-{ts}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 1200},
    ).json()
    smp = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-P-{ts}", "lot_id": lot["id"], "weight_kg": 2.2},
    ).json()
    client.post(f"/api/samples/{smp['id']}/seal", headers=h)
    asy = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-P-{ts}", "sample_id": smp["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{asy['id']}/complete",
        headers=h,
        json={"cu_pct": 22.0, "fe_pct": 16.5},
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-P-{ts}", "sample_id": smp["id"], "assay_run_id": asy["id"]},
    ).json()
    mcode = f"MC-T-{ts}"
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": mcode, "lot_id": lot["id"], "cut_pct": 7.5},
    ).json()
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    scode = f"ST-OK-{ts}"
    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": scode,
            "lot_id": lot["id"],
            "grade_cert_id": cert["id"],
            "moisture_cut_id": mc["id"],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "posted"


def test_ship_requires_settle(client):
    h = auth(client, "assayer", "assay123")
    r = client.post(
        "/api/ship/release",
        headers=h,
        json={
            "code": f"SH-BAD-{int(time.time())}",
            "lot_id": 2,
            "settle_id": 1,
        },
    )
    assert r.status_code == 409


def test_reject_voids_official(client):
    h = auth(client, "assayer", "assay123")
    r = client.post(
        "/api/rejects",
        headers=h,
        json={
            "code": f"RJ-T-{int(time.time())}",
            "sample_id": 1,
            "reason": "封签破损",
        },
    )
    assert r.status_code == 200, r.text
    cert = client.get("/api/grades/1", headers=h).json()
    assert cert["status"] == "voided"


def test_lock_acquire_contention(client):
    h = auth(client, "assayer", "assay123")
    key = f"bench:test-{int(time.time())}"
    assert client.post(
        "/api/locks/acquire",
        headers=h,
        json={"resource_key": key, "reason": "pytest"},
    ).status_code == 200
    h2 = auth(client, "admin", "admin123")
    r = client.post(
        "/api/locks/acquire",
        headers=h2,
        json={"resource_key": key},
    )
    assert r.status_code == 409