"""审计日志只读。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Query

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(
    user=Depends(current_user),
    action: str | None = Query(None),
    limit: int = Query(200, le=500),
):
    with connect() as conn:
        q = "SELECT * FROM audit_logs WHERE 1=1"
        args: list = []
        if action:
            q += " AND action LIKE ?"
            args.append(f"%{action}%")
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return rows_to_list(conn.execute(q, args).fetchall())


@router.get("/settle-ledger-check")
def settle_ledger_check(user=Depends(current_user)):
    """吨账对账：posted 吨账与矿批现状跨表互查，裂账逐笔列示。

    主有边无：吨账已 posted 落库，矿批态未同窗推进（settling/released/closed）。
    边有主无：矿批态已入交割后段，吨账主表却无 posted 对应行。
    总览页轮询本口；split_count>0 即裂账，不得当齐套假绿。
    """
    with connect() as conn:
        main_without_edge = rows_to_list(
            conn.execute(
                "SELECT st.id, st.code, st.lot_id, l.code lot_code, l.status lot_status "
                "FROM settle_tonnes st JOIN ore_lots l ON l.id=st.lot_id "
                "WHERE st.status='posted' AND l.status NOT IN ('settling','released','closed') "
                "ORDER BY st.id"
            ).fetchall()
        )
        edge_without_main = rows_to_list(
            conn.execute(
                "SELECT l.id lot_id, l.code lot_code, l.status lot_status FROM ore_lots l "
                "WHERE l.status IN ('settling','released','closed') AND NOT EXISTS ("
                "  SELECT 1 FROM settle_tonnes st WHERE st.lot_id=l.id AND st.status='posted'"
                ") ORDER BY l.id"
            ).fetchall()
        )
        split = len(main_without_edge) + len(edge_without_main)
        return {
            "ok": split == 0,
            "split_count": split,
            "main_without_edge": main_without_edge,
            "edge_without_main": edge_without_main,
            "checked_at": time.time(),
        }
