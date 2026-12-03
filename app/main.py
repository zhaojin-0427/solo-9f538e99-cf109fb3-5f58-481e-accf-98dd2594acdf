"""续绣 API：绣框色段录入、机台领针、断线作废与核针续绣。

针号约定：每个绣框的针迹按缝制顺序编为全局针号 1..N，
confirmed_pos 表示"已确认绣好的最后一针"，起绣前为 0，续绣从 confirmed_pos + 1 开始。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

from .db import connect, init_db, transaction

DEFAULT_DB_PATH = os.environ.get("EMB_DB_PATH", "data/embroidery.db")


# ---------- 请求模型 ----------

class SegmentIn(BaseModel):
    color: str = Field(min_length=1, description="线色")
    stitch_count: int = Field(gt=0, description="本段针数")


class FrameCreate(BaseModel):
    name: str = Field(min_length=1, description="绣框名称")
    segments: list[SegmentIn] = Field(default_factory=list, description="按缝制顺序排列的色段")


class SegmentsAppend(BaseModel):
    segments: list[SegmentIn] = Field(min_length=1, description="按缝制顺序追加的色段")


class ClaimRequest(BaseModel):
    request_id: str = Field(min_length=1, description="机台请求号（幂等键，重发返回原批）")
    max_stitches: int = Field(gt=0, description="机台单次可绣针数上限")
    machine_id: str | None = Field(default=None, description="机台编号")


class VerifyRequest(BaseModel):
    confirmed_stitch: int = Field(ge=0, description="工人核定的最后绣好的一针；"
                                                  "可填本批内针位或领批前已确认针位")


# ---------- 领域工具 ----------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _err(code: int, detail: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=code,
                         detail={"message": detail, **extra} if extra else detail)


def _segment_ranges(segments: list[dict]) -> list[dict]:
    """给色段标上全局针号区间 [from, to]。"""
    pos = 0
    out = []
    for s in segments:
        out.append({**s, "from": pos + 1, "to": pos + s["stitch_count"]})
        pos += s["stitch_count"]
    return out


def _breakdown_for_batch(conn, frame_id: int, start: int, end: int) -> list[dict]:
    """直接按缝制顺序流式计算批次 [start, end] 的色段分解。

    关键：从 seq=1 累计针位，一旦累计到批末 ``end`` 即停止，**不读取批末之后
    的色段**。因此取明细的工作量只与“批末之前（含覆盖批末的那一段）的色段
    数”成正比，不随批末之后的色段数增长——色段再密集、框尾再长也不影响
    领针/重发的明细开销。查询走 ``UNIQUE(frame_id, seq)`` 自动索引有序扫描。
    """
    cur = conn.execute(
        "SELECT color, stitch_count FROM segments"
        " WHERE frame_id = ? ORDER BY seq",
        (frame_id,))
    parts: list[dict] = []
    pos = 0  # 已累计的针数（即当前色段之前的针号总数）
    for row in cur:
        seg_from = pos + 1
        seg_to = pos + row["stitch_count"]
        lo = max(start, seg_from)
        hi = min(end, seg_to)
        if lo <= hi:
            parts.append({"color": row["color"], "from": lo, "to": hi,
                          "stitches": hi - lo + 1})
        pos = seg_to
        if pos >= end:
            break
    return parts


def _load_segments(conn, frame_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT seq, color, stitch_count FROM segments WHERE frame_id=? ORDER BY seq",
        (frame_id,)).fetchall()
    return [dict(r) for r in rows]


def _get_frame(conn, frame_id: int):
    row = conn.execute("SELECT * FROM frames WHERE id=?", (frame_id,)).fetchone()
    if row is None:
        raise _err(404, f"绣框 {frame_id} 不存在")
    return row


def _get_batch(conn, batch_id: int):
    row = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if row is None:
        raise _err(404, f"批次 {batch_id} 不存在")
    return row


def _batch_view(conn, row, *, with_breakdown: bool = True) -> dict:
    view = {
        "batch_id": row["id"],
        "frame_id": row["frame_id"],
        "request_id": row["request_id"],
        "machine_id": row["machine_id"],
        "max_stitches": row["max_stitches"],
        "start_stitch": row["start_stitch"],
        "end_stitch": row["end_stitch"],
        "stitches": row["end_stitch"] - row["start_stitch"] + 1,
        "status": row["status"],
        "verified_stitch": row["verified_stitch"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
        "voided_at": row["voided_at"],
        "verified_at": row["verified_at"],
    }
    if with_breakdown:
        view["color_segments"] = _breakdown_for_batch(
            conn, row["frame_id"], row["start_stitch"], row["end_stitch"])
    return view


def _pending_ranges(conn, frame_id: int) -> list[dict]:
    """待核范围：已作废未核针的批次区间。"""
    rows = conn.execute(
        "SELECT * FROM batches WHERE frame_id=? AND status='voided' ORDER BY id",
        (frame_id,)).fetchall()
    return [{"batch_id": r["id"],
             "from": r["start_stitch"],
             "to": r["end_stitch"],
             "voided_at": r["voided_at"]} for r in rows]


def _check_replay(dup: Any, frame_id: int, body: ClaimRequest) -> None:
    """同请求号重发的统一判定：先核对原参数，再按判定时的批次状态决定。

    参数不一致 → 409；原批已作废（voided）或已核针（verified）→ 一律 409；
    active / completed 的原批允许重发并返回原批。
    """
    if (dup["frame_id"] != frame_id
            or dup["max_stitches"] != body.max_stitches
            or dup["machine_id"] != body.machine_id):
        raise _err(409, "请求号已被参数不同的领针请求占用",
                   request_id=body.request_id)
    if dup["status"] in ("voided", "verified"):
        raise _err(409, "该批已因断线作废，领针重发被拒绝",
                   batch_id=dup["id"], status=dup["status"])


# ---------- 应用工厂 ----------

def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB_PATH
    init_db(path)

    app = FastAPI(
        title="续绣 API",
        version="1.0.0",
        description="绣框色段录入、机台领针、断线作废与核针续绣。演示流程见 README。",
    )

    # ----- 绣框与色段 -----

    @app.post("/frames", status_code=201, tags=["绣框"])
    def create_frame(body: FrameCreate):
        """新建绣框，可随附按缝制顺序排列的色段。"""
        with transaction(path) as conn:
            cur = conn.execute(
                "INSERT INTO frames(name, created_at) VALUES (?, ?)",
                (body.name, _now()))
            frame_id = cur.lastrowid
            for i, seg in enumerate(body.segments, start=1):
                conn.execute(
                    "INSERT INTO segments(frame_id, seq, color, stitch_count)"
                    " VALUES (?, ?, ?, ?)",
                    (frame_id, i, seg.color, seg.stitch_count))
        return {"frame_id": frame_id, "name": body.name, "confirmed_pos": 0}

    @app.post("/frames/{frame_id}/segments", status_code=201, tags=["绣框"])
    def append_segments(frame_id: int, body: SegmentsAppend):
        """按缝制顺序为绣框追加色段（每段填线色和针数）。"""
        with transaction(path) as conn:
            _get_frame(conn, frame_id)
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM segments WHERE frame_id=?",
                (frame_id,)).fetchone()
            seq = row["m"]
            for seg in body.segments:
                seq += 1
                conn.execute(
                    "INSERT INTO segments(frame_id, seq, color, stitch_count)"
                    " VALUES (?, ?, ?, ?)",
                    (frame_id, seq, seg.color, seg.stitch_count))
        return get_frame(frame_id)

    @app.get("/frames", tags=["查询"])
    def list_frames():
        with closing(connect(path)) as conn:
            rows = conn.execute("SELECT id FROM frames ORDER BY id").fetchall()
            return [get_frame(r["id"]) for r in rows]

    @app.get("/frames/{frame_id}", tags=["查询"])
    def get_frame(frame_id: int):
        """绣框详情：色段、总针数、当前针位、状态与待核范围。"""
        with closing(connect(path)) as conn:
            frame = _get_frame(conn, frame_id)
            segments = _load_segments(conn, frame_id)
            ranged = _segment_ranges(segments)
            total = ranged[-1]["to"] if ranged else 0
            confirmed = frame["confirmed_pos"]
            pending = _pending_ranges(conn, frame_id)
            active = conn.execute(
                "SELECT * FROM batches WHERE frame_id=? AND status='active'",
                (frame_id,)).fetchone()
            if pending:
                state = "pending_verification"   # 有待核范围，停发
            elif active is not None:
                state = "sewing"                 # 一批在绣
            elif total > 0 and confirmed >= total:
                state = "finished"
            else:
                state = "idle"
            return {
                "frame_id": frame["id"],
                "name": frame["name"],
                "state": state,
                "confirmed_pos": confirmed,
                "total_stitches": total,
                "next_stitch": confirmed + 1 if confirmed < total else None,
                "segments": ranged,
                "active_batch": _batch_view(conn, active) if active else None,
                "pending_verification": pending,
            }

    @app.get("/frames/{frame_id}/pending", tags=["查询"])
    def get_pending(frame_id: int):
        """待核范围：断线作废后尚未核针的批次区间。"""
        with closing(connect(path)) as conn:
            _get_frame(conn, frame_id)
            return {"frame_id": frame_id,
                    "pending_verification": _pending_ranges(conn, frame_id)}

    @app.get("/frames/{frame_id}/batches", tags=["查询"])
    def list_batches(frame_id: int):
        """绣框的领针历史。"""
        with closing(connect(path)) as conn:
            _get_frame(conn, frame_id)
            rows = conn.execute(
                "SELECT * FROM batches WHERE frame_id=? ORDER BY id",
                (frame_id,)).fetchall()
            return [_batch_view(conn, r) for r in rows]

    # ----- 领针 -----

    def _claim_in_transaction(path: str, frame_id: int,
                              body: ClaimRequest) -> tuple[str, int]:
        """领针的判定与入账，全部在一个 BEGIN IMMEDIATE 短事务内完成。

        返回 ``(kind, batch_id)``：``"replay"`` 表示同请求号在锁内已存在
        （并发首送的竞争方已入账），``"new"`` 表示本请求新插入的批。
        针位与余针一律取**入账时**事务内读到的 ``frames.confirmed_pos`` 与
        色段总针数，因此同框并发的领针/完工/追加色段被写锁串行化后，发出的
        [start, end] 与随后按实发针号生成的明细严格对应。
        """
        with transaction(path) as conn:
            # 锁内二次幂等判定：覆盖“只读快路径之后、本事务之前”并发入账的同号请求
            dup = conn.execute(
                "SELECT * FROM batches WHERE request_id=?",
                (body.request_id,)).fetchone()
            if dup is not None:
                _check_replay(dup, frame_id, body)
                return "replay", dup["id"]

            frame = _get_frame(conn, frame_id)
            pending = _pending_ranges(conn, frame_id)
            if pending:
                raise _err(409, "存在断线待核范围，须先核针才能再领针",
                           pending_verification=pending)
            active = conn.execute(
                "SELECT * FROM batches WHERE frame_id=? AND status='active'",
                (frame_id,)).fetchone()
            if active is not None:
                raise _err(409, "上一批尚未完工或核针，不能发下一批",
                           active_batch_id=active["id"])

            total = conn.execute(
                "SELECT COALESCE(SUM(stitch_count), 0) AS t FROM segments"
                " WHERE frame_id=?", (frame_id,)).fetchone()["t"]
            confirmed = frame["confirmed_pos"]
            if confirmed >= total:
                raise _err(409, "绣框已全部绣完，无针可领",
                           confirmed_pos=confirmed, total_stitches=total)

            start = confirmed + 1
            end = min(confirmed + body.max_stitches, total)
            try:
                cur = conn.execute(
                    "INSERT INTO batches(frame_id, request_id, machine_id,"
                    " max_stitches, start_stitch, end_stitch, status, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                    (frame_id, body.request_id, body.machine_id, body.max_stitches,
                     start, end, _now()))
            except sqlite3.IntegrityError:
                # 部分唯一索引 / request_id 唯一索引兜底：并发竞争下不应冒泡成 500。
                raise _err(409, "领针并发冲突：同框已有在绣或待核批，或请求号已入账，"
                                "请按当前批次状态重试",
                           request_id=body.request_id) from None
            return "new", cur.lastrowid

    @app.post("/frames/{frame_id}/batches", status_code=201, tags=["领针"])
    def claim_batch(frame_id: int, body: ClaimRequest, response: Response):
        """机台报针数上限和请求号，领取下一批连续针迹（可跨色段）。

        - 同一请求号重发返回原批（HTTP 200）；但原批已因断线作废（含已核针）时拒绝。
        - 同一绣框须等当前批完工或核针后才发下一批；被拒的请求号未入账，之后可再用。
        - 明细分解只扫描到批末为止的色段，且在写事务提交后生成，集中重发时长明细
          不会拖住其他绣框的完工/断线回报。
        """
        # 1) 只读幂等快路径：重发不申请写锁，WAL 下与其他框的写回报互不阻塞。
        with closing(connect(path)) as ro:
            dup = ro.execute(
                "SELECT * FROM batches WHERE request_id=?",
                (body.request_id,)).fetchone()
            if dup is not None:
                _check_replay(dup, frame_id, body)
                response.status_code = 200  # 原请求重发，返回原批
                return _batch_view(ro, dup)

        # 2) 新批（或锁内发现的并发同号批）：短事务完成判定与入账。
        try:
            kind, batch_id = _claim_in_transaction(path, frame_id, body)
        except sqlite3.OperationalError as exc:  # 极端忙等超时等
            raise _err(503, "数据库繁忙，请稍后重试领针",
                       request_id=body.request_id) from exc

        # 3) 事务已提交、写锁已释放；在只读连接上按实发针号生成明细，
        #    即使明细很长也不会阻塞别框的完工/报断线。
        with closing(connect(path)) as ro:
            row = _get_batch(ro, batch_id)
            if kind == "replay":
                response.status_code = 200
            return _batch_view(ro, row)

    # ----- 完工 / 断线 / 核针 -----

    @app.post("/batches/{batch_id}/complete", tags=["批次"])
    def complete_batch(batch_id: int):
        """整批完工回报：只推进一次针位；作废批的完工回报拒绝。"""
        with transaction(path) as conn:
            batch = _get_batch(conn, batch_id)
            if batch["status"] in ("voided", "verified"):
                raise _err(409, "该批已因断线作废，完工回报被拒绝",
                           batch_id=batch_id, status=batch["status"])
            if batch["status"] == "completed":
                frame = _get_frame(conn, batch["frame_id"])
                return {"batch_id": batch_id, "advanced": False,
                        "message": "该批已完工，针位不再重复推进",
                        "confirmed_pos": frame["confirmed_pos"]}
            conn.execute(
                "UPDATE batches SET status='completed', completed_at=? WHERE id=?",
                (_now(), batch_id))
            conn.execute("UPDATE frames SET confirmed_pos=? WHERE id=?",
                         (batch["end_stitch"], batch["frame_id"]))
            return {"batch_id": batch_id, "advanced": True,
                    "confirmed_pos": batch["end_stitch"]}

    @app.post("/batches/{batch_id}/break", tags=["批次"])
    def break_batch(batch_id: int):
        """机台按批号报断线：该批即作废，服务停发并列出待核范围。"""
        with transaction(path) as conn:
            batch = _get_batch(conn, batch_id)
            if batch["status"] in ("completed", "verified"):
                raise _err(409, "该批已完工/已核针，不能报断线",
                           batch_id=batch_id, status=batch["status"])
            if batch["status"] == "active":
                conn.execute(
                    "UPDATE batches SET status='voided', voided_at=? WHERE id=?",
                    (_now(), batch_id))
            frame = _get_frame(conn, batch["frame_id"])
            return {
                "batch_id": batch_id,
                "status": "voided",
                "message": "批次已作废，该绣框停发新批，等待核针",
                "confirmed_pos": frame["confirmed_pos"],
                "pending_verification": _pending_ranges(conn, batch["frame_id"]),
            }

    @app.post("/batches/{batch_id}/verify", tags=["批次"])
    def verify_batch(batch_id: int, body: VerifyRequest):
        """工人按故障批号核定最后绣好的一针，续绣从后一针开始。"""
        with transaction(path) as conn:
            batch = _get_batch(conn, batch_id)
            if batch["status"] == "verified":
                if batch["verified_stitch"] == body.confirmed_stitch:
                    return {"batch_id": batch_id, "status": "verified",
                            "message": "该批已核针，结果不变",
                            "confirmed_pos": body.confirmed_stitch,
                            "resume_from": body.confirmed_stitch + 1}
                raise _err(409, "该批已核针，不能改为其他针位",
                           verified_stitch=batch["verified_stitch"])
            if batch["status"] != "voided":
                raise _err(409, "只有断线作废的批次才能核针",
                           batch_id=batch_id, status=batch["status"])
            lo, hi = batch["start_stitch"] - 1, batch["end_stitch"]
            if not (lo <= body.confirmed_stitch <= hi):
                raise _err(422, "核定针位须在本批范围内或等于领批前已确认针位",
                           allowed_from=lo, allowed_to=hi)
            conn.execute(
                "UPDATE batches SET status='verified', verified_stitch=?,"
                " verified_at=? WHERE id=?",
                (body.confirmed_stitch, _now(), batch_id))
            conn.execute("UPDATE frames SET confirmed_pos=? WHERE id=?",
                         (body.confirmed_stitch, batch["frame_id"]))
            return {"batch_id": batch_id, "status": "verified",
                    "confirmed_pos": body.confirmed_stitch,
                    "resume_from": body.confirmed_stitch + 1}

    return app


app = create_app()
