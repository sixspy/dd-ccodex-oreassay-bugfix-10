"""争用失败测（吨账裂事务埋雷案）：双会话互斥压测「吨账事务修锁」。

并发位定为「吨账事务修锁」：同矿批双抢交割写入，互斥落败禁成功位，
落败方只写争用占位（lock_events action='contend'），不得写正式账；
胜方主边同窗单事务落库，交割吨页禁双数。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_FILE = ROOT / "data" / "bug_settle_tx_race.db"

from app import app  # noqa: E402


@pytest.fixture(scope="module")
def isolated_db():
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    yield DB_FILE


def _auth(client, user, password):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _fresh_settleable(client, h):
    """全新矿批链：矿批→封样→化验→正式品位证→扣湿锁定。"""
    ts = f"{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-C-{ts}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 900},
    ).json()
    smp = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-C-{ts}", "lot_id": lot["id"], "weight_kg": 2.0},
    ).json()
    client.post(f"/api/samples/{smp['id']}/seal", headers=h)
    asy = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-C-{ts}", "sample_id": smp["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{asy['id']}/complete",
        headers=h,
        json={"cu_pct": 21.5, "fe_pct": 17.0},
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-C-{ts}", "sample_id": smp["id"], "assay_run_id": asy["id"]},
    ).json()
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-C-{ts}", "lot_id": lot["id"], "cut_pct": 8.0},
    ).json()
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    return lot["id"], cert["id"], mc["id"]


def race_bug_settle_tx(isolated_db):
    """双会话双抢同一矿批交割：一胜一败，败方仅留争用占位，正式账零增。"""
    ts = int(time.time() * 1000)
    with TestClient(app, raise_server_exceptions=False) as cli_a, TestClient(
        app, raise_server_exceptions=False
    ) as cli_b:
        h_a = _auth(cli_a, "assayer", "assay123")
        h_b = _auth(cli_b, "admin", "admin123")
        lot_id, cert_id, mc_id = _fresh_settleable(cli_a, h_a)

        barrier = threading.Barrier(2)
        results: dict = {}

        def _post(tag, cli, h, code):
            barrier.wait(timeout=10)
            results[tag] = cli.post(
                "/api/settle/post",
                headers=h,
                json={
                    "code": code,
                    "lot_id": lot_id,
                    "grade_cert_id": cert_id,
                    "moisture_cut_id": mc_id,
                },
            )

        t1 = threading.Thread(target=_post, args=("A", cli_a, h_a, f"ST-RACE-A-{ts}"))
        t2 = threading.Thread(target=_post, args=("B", cli_b, h_b, f"ST-RACE-B-{ts}"))
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)

        # 互斥落败禁成功位：双抢须一胜一败
        statuses = sorted(r.status_code for r in results.values())
        assert statuses == [200, 409], (
            f"吨账事务修锁须一胜一败，实际：{statuses} "
            f"A={results['A'].text[:120]} B={results['B'].text[:120]}"
        )

        # 交割吨页禁双数：正式吨账仅胜方一笔
        settles = cli_a.get("/api/settle", headers=h_a).json()
        posted = [s for s in settles if s["lot_id"] == lot_id and s["status"] == "posted"]
        assert len(posted) == 1, f"败方不得写正式账（禁双数）：{[s['code'] for s in posted]}"

        # 主边同窗：矿批态随胜方单事务推进
        lot = cli_a.get(f"/api/lots/{lot_id}", headers=h_a).json()
        assert lot["status"] == "settling", f"胜方主边未同窗：{lot['status']}"

        # 败方只写争用占位：contend 占位在册，正式账无败方痕迹
        events = cli_a.get("/api/locks", headers=h_a).json()
        contends = [
            e
            for e in events
            if e["resource_key"] == f"settle:lot:{lot_id}" and e["action"] == "contend"
        ]
        assert len(contends) >= 1, "落败方须留争用占位（action='contend'）"

        # 对账联查账实：双抢后无裂账
        check = cli_a.get("/api/audit/settle-ledger-check", headers=h_a)
        assert check.status_code == 200, "总览须有吨账对账口"
        assert check.json()["ok"] is True, f"双抢后残留裂账：{check.json()}"
