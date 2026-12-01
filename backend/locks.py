"""化验台资源争用锁 — lock_events 表。"""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import db
from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list

router = APIRouter(prefix="/api/locks", tags=["locks"])


class LockBody(BaseModel):
    resource_key: str
    reason: str = ""


def _holder(conn, resource_key: str) -> str | None:
    row = conn.execute(
        """
        SELECT holder FROM lock_events
        WHERE resource_key=? AND action='acquire'
        AND id > COALESCE(
          (SELECT MAX(id) FROM lock_events WHERE resource_key=? AND action='release'), 0
        )
        ORDER BY id DESC LIMIT 1
        """,
        (resource_key, resource_key),
    ).fetchone()
    return row["holder"] if row else None


def try_acquire(conn, resource_key: str, holder: str, reason: str = "") -> bool:
    existing = _holder(conn, resource_key)
    if existing and existing != holder:
        return False
    if existing:
        return True
    code = f"LK-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, resource_key, holder, "acquire", reason, time.time()),
    )
    return True


def release(conn, resource_key: str, holder: str | None = None) -> None:
    cur = _holder(conn, resource_key)
    if not cur:
        return
    if holder and cur != holder:
        raise HTTPException(409, "仅持有者方可释放")
    code = f"LKR-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, resource_key, holder or cur, "release", "", time.time()),
    )


# ── 吨账事务修锁（吨账裂事务埋雷案 oreassay-bugfix-10）──────────────────
# 独立段落，不与上台位锁混句：交割吨写入专用互斥。
# 自动提交连接，占位行即刻跨会话可见；互斥落败禁成功位，
# 落败方只写争用占位（action='contend'），不触正式吨账与边表。


def _mutex_conn() -> sqlite3.Connection:
    """吨账事务修锁专用连接：自动提交，占位行即刻对他会话可见。"""
    conn = sqlite3.connect(str(db.DB_PATH), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def acquire_settle_mutex(resource_key: str, holder: str, reason: str = "吨账事务修锁") -> bool:
    """吨账事务修锁：单语句原子占位，已被持则落败返回 False。"""
    code = f"LK-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    with _mutex_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at)
            SELECT ?,?,?, 'acquire', ?, ?
            WHERE NOT EXISTS (
              SELECT 1 FROM lock_events
              WHERE resource_key=? AND action='acquire'
              AND id > COALESCE(
                (SELECT MAX(id) FROM lock_events WHERE resource_key=? AND action='release'), 0
              )
            )
            """,
            (code, resource_key, holder, reason, time.time(), resource_key, resource_key),
        )
        return cur.rowcount == 1


def release_settle_mutex(resource_key: str, holder: str) -> None:
    """吨账事务修锁：持有者放行；非持有者静默跳过，收尾路径不抛错。"""
    with _mutex_conn() as conn:
        if _holder(conn, resource_key) != holder:
            return
        code = f"LKR-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
        conn.execute(
            "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (code, resource_key, holder, "release", "", time.time()),
        )


def note_settle_contention(resource_key: str, holder: str, reason: str) -> None:
    """吨账事务修锁：落败方仅写争用占位，单语句同窗落库，不触正式账。"""
    code = f"LKC-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    with _mutex_conn() as conn:
        conn.execute(
            "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (code, resource_key, holder, "contend", reason, time.time()),
        )


@router.get("")
def list_lock_events(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(
            conn.execute("SELECT * FROM lock_events ORDER BY id DESC LIMIT 200").fetchall()
        )


@router.get("/active")
def list_active(user=Depends(current_user)):
    with connect() as conn:
        keys = conn.execute(
            "SELECT DISTINCT resource_key FROM lock_events"
        ).fetchall()
        out = []
        for k in keys:
            h = _holder(conn, k["resource_key"])
            if h:
                out.append({"resource_key": k["resource_key"], "holder": h})
        return out


@router.post("/acquire")
def acquire_lock(body: LockBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        ok = try_acquire(conn, body.resource_key, user["username"], body.reason)
        if not ok:
            row = conn.execute(
                """
                SELECT holder FROM lock_events
                WHERE resource_key=? AND action='acquire'
                ORDER BY id DESC LIMIT 1
                """,
                (body.resource_key,),
            ).fetchone()
            raise HTTPException(409, f"化验台占用中：{row['holder'] if row else '未知'}")
        audit(conn, user["username"], "lock.acquire", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True, "resource_key": body.resource_key}


@router.post("/release")
def release_lock(body: LockBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        release(conn, body.resource_key, user["username"])
        audit(conn, user["username"], "lock.release", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True}