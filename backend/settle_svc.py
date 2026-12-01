"""交割吨位回写。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from locks import acquire_settle_mutex, note_settle_contention, release_settle_mutex
from policies import require_moisture_locked, require_official_grade

router = APIRouter(prefix="/api/settle", tags=["settle"])

# 吨账裂事务埋雷案（oreassay-bugfix-10）修复口径「吨账同事务修复口径」甲路径：
# 吨主表与边表（矿批改态/改痕/审计）同窗单事务提交，任一步失败整笔回滚、
# 吨正式主边零增；禁边表孤儿行，禁交割吨页双数；并发由「吨账事务修锁」互斥，
# 互斥落败禁成功位，落败方只写争用占位。与影子草案升正的乙路径不混用。


class SettleBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    lot_id: int
    grade_cert_id: int
    moisture_cut_id: int
    note: str = ""


@router.get("")
def list_settle(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT st.*, l.code lot_code FROM settle_tonnes st "
                "JOIN ore_lots l ON l.id=st.lot_id ORDER BY st.id DESC"
            ).fetchall()
        )


@router.post("/post")
def post_settle_tonnes(body: SettleBody, user=Depends(require_roles("assayer", "admin"))):
    """须扣湿已锁且存在正式品位证，否则拒写；主边同窗提交，争用落败仅留占位。"""
    holder = user["username"]
    resource = f"settle:lot:{body.lot_id}"
    if not acquire_settle_mutex(resource, holder):
        note_settle_contention(resource, holder, "吨账事务修锁：互斥落败")
        raise HTTPException(409, "吨账事务修锁：该矿批交割写入争用中，已仅留争用占位")
    try:
        with connect() as conn:
            try:
                lot = conn.execute("SELECT * FROM ore_lots WHERE id=?", (body.lot_id,)).fetchone()
                if not lot:
                    raise HTTPException(404, "矿批不存在")
                if conn.execute(
                    "SELECT id FROM settle_tonnes WHERE lot_id=? AND status='posted'",
                    (body.lot_id,),
                ).fetchone():
                    note_settle_contention(resource, holder, "吨账事务修锁：吨账已立，禁双数")
                    raise HTTPException(409, "该矿批已立 posted 交割吨，禁双数")
                mc = conn.execute(
                    "SELECT * FROM moisture_cuts WHERE id=? AND lot_id=?",
                    (body.moisture_cut_id, body.lot_id),
                ).fetchone()
                if not mc or mc["status"] != "locked":
                    require_moisture_locked(conn, body.lot_id)
                cert = conn.execute(
                    "SELECT * FROM grade_certs WHERE id=?", (body.grade_cert_id,)
                ).fetchone()
                if not cert or cert["cert_kind"] != "official" or cert["status"] != "active":
                    require_official_grade(conn, body.lot_id)
                if conn.execute("SELECT id FROM settle_tonnes WHERE code=?", (body.code,)).fetchone():
                    raise HTTPException(409, "交割单号重复")
                dry = lot["gross_tonnes"] * (1 - mc["cut_pct"] / 100.0)
                payable_cu = dry * (cert["cu_grade"] / 100.0)
                cur = conn.execute(
                    "INSERT INTO settle_tonnes(code,lot_id,grade_cert_id,moisture_cut_id,dry_tonnes,payable_cu_t,"
                    "status,posted_at,posted_by,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        body.code,
                        body.lot_id,
                        body.grade_cert_id,
                        body.moisture_cut_id,
                        dry,
                        payable_cu,
                        "posted",
                        time.time(),
                        holder,
                        body.note,
                    ),
                )
                sid = cur.lastrowid
                conn.execute("UPDATE ore_lots SET status='settling' WHERE id=?", (body.lot_id,))
                record_change(conn, "settle_tonnes", sid, "status", "", "posted", holder)
                audit(conn, holder, "settle.post", body.code, f"干吨 {dry:.2f}")
                # 同窗提交：吨主表与边表同一事务，禁双提交裂账
                conn.commit()
            except Exception as exc:
                # 整笔回滚：吨正式主边零增，不留裂账残行
                conn.rollback()
                if isinstance(exc, HTTPException):
                    raise
                raise HTTPException(500, "交割吨写入失败，已整笔回滚") from exc
            return row_to_dict(conn.execute("SELECT * FROM settle_tonnes WHERE id=?", (sid,)).fetchone())
    finally:
        release_settle_mutex(resource, holder)
