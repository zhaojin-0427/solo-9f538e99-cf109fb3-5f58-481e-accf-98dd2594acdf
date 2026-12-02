"""关键功能自测：领针、幂等、完工推进一次、断线作废、核针续绣、重启持久化。"""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SEGMENTS = [
    {"color": "红", "stitch_count": 1000},
    {"color": "金", "stitch_count": 800},
    {"color": "蓝", "stitch_count": 500},
]  # 总针数 2300


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def frame_id(client):
    r = client.post("/frames", json={"name": "牡丹图", "segments": SEGMENTS})
    assert r.status_code == 201
    return r.json()["frame_id"]


def claim(client, fid, req, max_stitches=600, machine="M-01"):
    return client.post(f"/frames/{fid}/batches",
                       json={"request_id": req, "max_stitches": max_stitches,
                             "machine_id": machine})


# ---------- 色段录入 ----------

def test_frame_and_segments(client, frame_id):
    f = client.get(f"/frames/{frame_id}").json()
    assert f["confirmed_pos"] == 0            # 起绣前为 0
    assert f["total_stitches"] == 2300
    assert f["state"] == "idle"
    assert [s["color"] for s in f["segments"]] == ["红", "金", "蓝"]
    assert f["segments"][0]["from"] == 1 and f["segments"][0]["to"] == 1000
    assert f["segments"][1]["from"] == 1001 and f["segments"][1]["to"] == 1800
    assert f["segments"][2]["from"] == 1801 and f["segments"][2]["to"] == 2300


def test_append_segments_in_order(client, frame_id):
    r = client.post(f"/frames/{frame_id}/segments",
                    json={"segments": [{"color": "绿", "stitch_count": 200}]})
    assert r.status_code == 201
    segs = r.json()["segments"]
    assert segs[-1] == {"seq": 4, "color": "绿", "stitch_count": 200,
                        "from": 2301, "to": 2500}


# ---------- 领针 ----------

def test_claim_spans_color_segments(client, frame_id):
    r = claim(client, frame_id, "req-1", max_stitches=1500)
    assert r.status_code == 201
    b = r.json()
    assert (b["start_stitch"], b["end_stitch"]) == (1, 1500)
    # 跨红、金两个色段
    assert b["color_segments"] == [
        {"color": "红", "from": 1, "to": 1000, "stitches": 1000},
        {"color": "金", "from": 1001, "to": 1500, "stitches": 500},
    ]


def test_claim_idempotent_replay(client, frame_id):
    b1 = claim(client, frame_id, "req-1").json()
    r2 = claim(client, frame_id, "req-1")
    assert r2.status_code == 200              # 原请求重发返回原批
    assert r2.json()["batch_id"] == b1["batch_id"]
    assert len(client.get(f"/frames/{frame_id}/batches").json()) == 1


def test_claim_request_id_conflict(client, frame_id):
    claim(client, frame_id, "req-1", max_stitches=100)
    r = claim(client, frame_id, "req-1", max_stitches=999)  # 同号不同参
    assert r.status_code == 409


def test_one_outstanding_batch_per_frame(client, frame_id):
    claim(client, frame_id, "req-1")
    r = claim(client, frame_id, "req-2")      # 上一批未完工
    assert r.status_code == 409
    assert "上一批" in r.json()["detail"]["message"]


def test_claim_capped_by_remaining(client, frame_id):
    r = claim(client, frame_id, "req-1", max_stitches=99999)
    assert r.json()["end_stitch"] == 2300     # 不超过总针数


def test_claim_after_finish_rejected(client, frame_id):
    claim(client, frame_id, "req-1", max_stitches=2300)
    client.post("/batches/1/complete")
    r = claim(client, frame_id, "req-2")
    assert r.status_code == 409
    assert "无针可领" in r.json()["detail"]["message"]


# ---------- 完工 ----------

def test_complete_advances_only_once(client, frame_id):
    claim(client, frame_id, "req-1", max_stitches=600)
    r1 = client.post("/batches/1/complete")
    assert r1.json() == {"batch_id": 1, "advanced": True, "confirmed_pos": 600}
    r2 = client.post("/batches/1/complete")   # 重复回报不再推进
    assert r2.status_code == 200
    assert r2.json()["advanced"] is False
    assert client.get(f"/frames/{frame_id}").json()["confirmed_pos"] == 600


def test_next_claim_after_complete(client, frame_id):
    claim(client, frame_id, "req-1", max_stitches=600)
    client.post("/batches/1/complete")
    b2 = claim(client, frame_id, "req-2", max_stitches=600).json()
    assert (b2["start_stitch"], b2["end_stitch"]) == (601, 1200)


# ---------- 断线 / 核针 / 续绣 ----------

@pytest.fixture()
def broken(client, frame_id):
    """第一批 1-600 完工，第二批 601-1200 报断线。"""
    claim(client, frame_id, "req-1", max_stitches=600)
    client.post("/batches/1/complete")
    claim(client, frame_id, "req-2", max_stitches=600)
    r = client.post("/batches/2/break")
    assert r.status_code == 200
    return r.json()


def test_break_voids_and_stops_issuing(client, frame_id, broken):
    assert broken["status"] == "voided"
    assert broken["pending_verification"] == [
        {"batch_id": 2, "from": 601, "to": 1200,
         "voided_at": broken["pending_verification"][0]["voided_at"]}]
    # 停发新批
    r = claim(client, frame_id, "req-3")
    assert r.status_code == 409
    assert "待核" in r.json()["detail"]["message"]
    # 待核范围可查
    p = client.get(f"/frames/{frame_id}/pending").json()["pending_verification"]
    assert p[0]["from"] == 601 and p[0]["to"] == 1200
    assert client.get(f"/frames/{frame_id}").json()["state"] == "pending_verification"


def test_voided_batch_complete_rejected(client, frame_id, broken):
    r = client.post("/batches/2/complete")    # 作废批的完工回报
    assert r.status_code == 409
    assert client.get(f"/frames/{frame_id}").json()["confirmed_pos"] == 600


def test_voided_batch_claim_replay_rejected(client, frame_id, broken):
    r = claim(client, frame_id, "req-2")      # 作废批的领针重发
    assert r.status_code == 409
    assert "作废" in r.json()["detail"]["message"]


def test_verify_range_validation(client, frame_id, broken):
    assert client.post("/batches/2/verify",
                       json={"confirmed_stitch": 599}).status_code == 422
    assert client.post("/batches/2/verify",
                       json={"confirmed_stitch": 1201}).status_code == 422


def test_verify_inside_batch_then_resume(client, frame_id, broken):
    r = client.post("/batches/2/verify", json={"confirmed_stitch": 750})
    assert r.status_code == 200
    assert r.json()["resume_from"] == 751     # 续绣从后一针开始
    f = client.get(f"/frames/{frame_id}").json()
    assert f["confirmed_pos"] == 750
    assert f["pending_verification"] == []
    # 续领从 751 开始
    b = claim(client, frame_id, "req-3", max_stitches=600).json()
    assert (b["start_stitch"], b["end_stitch"]) == (751, 1350)


def test_verify_at_pre_claim_position(client, frame_id, broken):
    # 领批前已确认针位 = 600（本批一针未绣好）
    r = client.post("/batches/2/verify", json={"confirmed_stitch": 600})
    assert r.status_code == 200
    b = claim(client, frame_id, "req-3", max_stitches=600).json()
    assert b["start_stitch"] == 601           # 整批重绣


def test_verify_only_for_voided(client, frame_id):
    claim(client, frame_id, "req-1")
    r = client.post("/batches/1/verify", json={"confirmed_stitch": 10})
    assert r.status_code == 409               # 在绣批不能核针


def test_break_completed_batch_rejected(client, frame_id):
    claim(client, frame_id, "req-1")
    client.post("/batches/1/complete")
    assert client.post("/batches/1/break").status_code == 409


# ---------- 重启后仍生效 ----------

def test_persistence_across_restart(client, frame_id, broken, tmp_path):
    # 模拟重启：同一数据库文件重新建应用
    app2 = create_app(str(tmp_path / "test.db"))
    with TestClient(app2) as c2:
        f = c2.get(f"/frames/{frame_id}").json()
        assert f["confirmed_pos"] == 600      # 针位仍可查
        assert f["pending_verification"][0]["from"] == 601  # 待核范围仍可查
        # 作废批的完工回报、领针重发仍被拒绝
        assert c2.post("/batches/2/complete").status_code == 409
        assert claim(c2, frame_id, "req-2").status_code == 409
        # 核针续绣仍可用
        assert c2.post("/batches/2/verify",
                       json={"confirmed_stitch": 900}).status_code == 200
        b = claim(c2, frame_id, "req-9", max_stitches=100).json()
        assert b["start_stitch"] == 901
