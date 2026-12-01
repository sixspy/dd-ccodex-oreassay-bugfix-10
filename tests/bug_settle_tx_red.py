"""失败测甲（吨账裂事务埋雷案）：settle 主边不同 tx。

埋雷点：settle_svc 吨主表先提交、边表（矿批态/改痕/审计）另事务，崩电即裂账。
本测模拟主表落库后、边表写入时崩电，按甲路径口径验收：
裂事务写入整笔拒写回滚，吨正式主边零增，对账联查账实无裂。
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

DB_FILE = ROOT / "data" / "bug_settle_tx_red.db"

import settle_svc  # noqa: E402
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


def _fresh_settleable(client, h):
    """全新矿批链：矿批→封样→化验→正式品位证→扣湿锁定。"""
    ts = f"{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-R-{ts}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 900},
    ).json()
    smp = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-R-{ts}", "lot_id": lot["id"], "weight_kg": 2.0},
    ).json()
    client.post(f"/api/samples/{smp['id']}/seal", headers=h)
    asy = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-R-{ts}", "sample_id": smp["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{asy['id']}/complete",
        headers=h,
        json={"cu_pct": 21.5, "fe_pct": 17.0},
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-R-{ts}", "sample_id": smp["id"], "assay_run_id": asy["id"]},
    ).json()
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-R-{ts}", "lot_id": lot["id"], "cut_pct": 8.0},
    ).json()
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    return lot["id"], cert["id"], mc["id"]


def test_settle_split_tx_rejected_zero_increment(client, monkeypatch):
    """主表落库后边表崩电：整笔拒写回滚，吨正式主边零增，对账无裂。"""
    h = _auth(client)
    lot_id, cert_id, mc_id = _fresh_settleable(client, h)
    code = f"ST-RED-{int(time.time() * 1000)}"

    settles_before = client.get("/api/settle", headers=h).json()
    lot_before = client.get(f"/api/lots/{lot_id}", headers=h).json()
    audits_before = client.get("/api/audit", headers=h, params={"action": "settle.post"}).json()

    def _boom(*args, **kwargs):
        raise RuntimeError("模拟边表写入时崩电")

    # 主表已 commit、边表（改痕）写入瞬间崩电
    monkeypatch.setattr(settle_svc, "record_change", _boom)
    r = client.post(
        "/api/settle/post",
        headers=h,
        json={"code": code, "lot_id": lot_id, "grade_cert_id": cert_id, "moisture_cut_id": mc_id},
    )
    assert r.status_code >= 400, f"裂事务写入须整笔拒写：{r.status_code} {r.text}"

    # 甲路径：吨正式主表零增——不得「吨有边无」落库
    settles_after = client.get("/api/settle", headers=h).json()
    assert [s["id"] for s in settles_after] == [s["id"] for s in settles_before], (
        f"吨主表须零增，却落库残行：{[s['code'] for s in settles_after if s['code'] == code]}"
    )
    assert all(s["code"] != code for s in settles_after)

    # 边表零增：矿批态不得改、审计不得留痕（禁边表孤儿行反向）
    lot_after = client.get(f"/api/lots/{lot_id}", headers=h).json()
    assert lot_after["status"] == lot_before["status"], "矿批态须同窗回滚"
    audits_after = client.get("/api/audit", headers=h, params={"action": "settle.post"}).json()
    assert [a["id"] for a in audits_after] == [a["id"] for a in audits_before], "审计边表须零增"
    assert all(a["target"] != code for a in audits_after)

    # 同窗回滚对账联查账实：不得留下裂账
    check = client.get("/api/audit/settle-ledger-check", headers=h)
    assert check.status_code == 200, "总览须有吨账对账口"
    body = check.json()
    assert body["ok"] is True, f"崩电残留裂账：{body}"
    assert all(row["code"] != code for row in body["main_without_edge"])
