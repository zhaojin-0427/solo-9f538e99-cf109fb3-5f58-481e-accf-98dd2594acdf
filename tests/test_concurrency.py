"""并发与复杂度回归测试。

覆盖任务要求的两类自测：
- 跨框：色段密集框的集中重发期间，其他绣框的完工/断线回报不被拖住、不出现 500；
- 同框：并发领针（不同请求号）、领针与完工/断线/追加色段交错时，按入账时的
  针位与余针发批，明细与实发针号一致；在绣/待核时拒发且被拒请求号之后可再用；
- 复杂度：领针/重发的明细分解只扫描到批末为止的色段，不随批末之后的色段数增长。

这些用例通过多线程共享同一个 TestClient 发起真实并发请求（同步端点在线程池
中执行，各自使用独立 SQLite 连接），`raise_server_exceptions=False` 让 5xx
以响应形式返回而不是在调用线程抛出。
"""
from __future__ import annotations

import threading
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.db import connect
from app.main import create_app, _breakdown_for_batch

# 3000 个密集色段（每段 10/20 针），总针数足够大，用于暴露全量扫描问题。
DENSE_SEGMENTS = [{"color": f"C{i % 12}", "stitch_count": 10} for i in range(3000)]


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "concurrency.db"))
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _post_threaded(client, calls):
    """calls: list of (method, path, json_or_None)；返回与 calls 同序的响应列表。"""
    results: list = [None] * len(calls)
    barrier = threading.Barrier(len(calls))

    def worker(idx, method, path, payload):
        barrier.wait()
        if payload is None:
            r = getattr(client, method)(path)
        else:
            r = getattr(client, method)(path, json=payload)
        results[idx] = r

    threads = [
        threading.Thread(target=worker, args=(i, m, p, j))
        for i, (m, p, j) in enumerate(calls)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _assert_breakdown_matches(batch: dict, segments: list[dict]) -> None:
    """批次回包的 color_segments 必须按全局针号连续、完整、且与色段区间一致。"""
    parts = batch["color_segments"]
    assert parts, "批次必须附色段分解"
    assert parts[0]["from"] == batch["start_stitch"]
    assert parts[-1]["to"] == batch["end_stitch"]
    total = 0
    ranged = [(s["color"], s["from"], s["to"]) for s in segments]
    for p in parts:
        assert p["stitches"] == p["to"] - p["from"] + 1
        assert any(color == p["color"] and lo <= p["from"] and hi >= p["to"]
                   for color, lo, hi in ranged), f"明细片段与色段不符: {p}"
        total += p["stitches"]
    assert total == batch["end_stitch"] - batch["start_stitch"] + 1
    for prev, nxt in zip(parts, parts[1:]):
        assert nxt["from"] == prev["to"] + 1  # 连续无缝


# ---------- 复杂度：明细只扫到批末 ----------

class _CountingCursor:
    """透传真实 sqlite 游标，每迭代出一行就给计数连接 +1。"""

    def __init__(self, cur, conn: "_CountingConn"):
        self._cur = cur
        self._conn = conn

    def __iter__(self):
        return self

    def __next__(self):
        row = next(self._cur)
        self._conn.fetched += 1
        return row


class _CountingConn:
    """包装真实连接，统计明细查询实际迭代到的色段行数。"""

    def __init__(self, real):
        self._real = real
        self.fetched = 0

    def execute(self, sql, params=()):
        return _CountingCursor(self._real.execute(sql, params), self)


def test_breakdown_stops_at_batch_end(tmp_path):
    db = str(tmp_path / "breakdown.db")
    app = create_app(db)
    with TestClient(app) as c:
        nseg = 20000
        segs = [{"color": "红", "stitch_count": 10} for _ in range(nseg)]
        fid = c.post("/frames", json={"name": "密集框", "segments": segs}).json()["frame_id"]

    conn = connect(db)
    try:
        cc = _CountingConn(conn)
        # 批次只领前 30 针（3 个色段），批末之后有 19997 个色段
        parts = _breakdown_for_batch(cc, fid, 1, 30)
        assert [p["stitches"] for p in parts] == [10, 10, 10]
        assert cc.fetched == 3  # 读到覆盖批末的第 3 段即停
    finally:
        conn.close()


def test_breakdown_mid_frame_ignores_segments_after_end(tmp_path):
    db = str(tmp_path / "breakdown-mid.db")
    app = create_app(db)
    with TestClient(app) as c:
        nseg = 20000
        segs = [{"color": f"C{i % 5}", "stitch_count": 10} for i in range(nseg)]
        fid = c.post("/frames", json={"name": "密集框", "segments": segs}).json()["frame_id"]

    conn = connect(db)
    try:
        cc = _CountingConn(conn)
        # 批次 1001..1050：落在第 101~105 段，应只迭代 105 段，与 20000 总段数无关
        parts = _breakdown_for_batch(cc, fid, 1001, 1050)
        assert (parts[0]["from"], parts[-1]["to"]) == (1001, 1050)
        assert sum(p["stitches"] for p in parts) == 50
        assert cc.fetched == 105
    finally:
        conn.close()


def test_claim_and_replay_do_not_load_all_segments(monkeypatch, client):
    """领新批与同号重发的回包明细走定向查询，不再全量加载色段。"""
    fid = client.post("/frames",
                      json={"name": "f", "segments": DENSE_SEGMENTS[:500]}).json()["frame_id"]
    loaded: list[int] = []
    orig_load = main_mod._load_segments

    def spy(conn, frame_id):
        loaded.append(frame_id)
        return orig_load(conn, frame_id)

    monkeypatch.setattr(main_mod, "_load_segments", spy)
    r1 = client.post(f"/frames/{fid}/batches",
                      json={"request_id": "req-new", "max_stitches": 30})
    r2 = client.post(f"/frames/{fid}/batches",
                     json={"request_id": "req-new", "max_stitches": 30})
    assert r1.status_code == 201
    assert r2.status_code == 200
    assert loaded == []  # 领针/重发路径不触发全量色段加载


# ---------- 跨框：密集框重发风暴期间，别框完工/断线正常 ----------

def test_cross_frame_reports_not_blocked_by_dense_replay_storm(client):
    dense_fid = client.post("/frames",
                            json={"name": "密集框", "segments": DENSE_SEGMENTS}).json()["frame_id"]
    hot = client.post(f"/frames/{dense_fid}/batches",
                      json={"request_id": "hot", "max_stitches": 30}).json()
    assert hot["start_stitch"] == 1 and hot["end_stitch"] == 30

    # 4 个轻量框各有一个在绣批，并发回报完工
    light = []
    for i in range(4):
        fid = client.post("/frames", json={
            "name": f"轻框{i}",
            "segments": [{"color": "R", "stitch_count": 100000}]}).json()["frame_id"]
        bid = client.post(f"/frames/{fid}/batches",
                          json={"request_id": f"light-{i}", "max_stitches": 1000}).json()["batch_id"]
        light.append(bid)

    calls = [( "post", f"/frames/{dense_fid}/batches",
               {"request_id": "hot", "max_stitches": 30}) for _ in range(12)]
    calls += [("post", f"/batches/{bid}/complete", None) for bid in light]
    responses = _post_threaded(client, calls)

    replay_rs = responses[:12]
    cross_rs = responses[12:]
    assert all(r.status_code == 200 for r in replay_rs)
    assert {r.json()["batch_id"] for r in replay_rs} == {hot["batch_id"]}
    assert all(r.status_code == 200 and r.json()["advanced"] is True for r in cross_rs)
    # 密集框历史仍只有原批一条
    assert len(client.get(f"/frames/{dense_fid}/batches").json()) == 1


def test_cross_frame_break_during_dense_claim_storm(client):
    dense_fid = client.post("/frames",
                            json={"name": "密集框", "segments": DENSE_SEGMENTS}).json()["frame_id"]
    client.post(f"/frames/{dense_fid}/batches",
                json={"request_id": "hot-break", "max_stitches": 30})

    light_batches = []
    for i in range(3):
        fid = client.post("/frames", json={
            "name": f"断线框{i}",
            "segments": [{"color": "B", "stitch_count": 100000}]}).json()["frame_id"]
        bid = client.post(f"/frames/{fid}/batches",
                          json={"request_id": f"break-light-{i}",
                                "max_stitches": 1000}).json()["batch_id"]
        light_batches.append((fid, bid))

    calls = [("post", f"/frames/{dense_fid}/batches",
              {"request_id": "hot-break", "max_stitches": 30}) for _ in range(10)]
    calls += [("post", f"/batches/{bid}/break", None) for _, bid in light_batches]
    responses = _post_threaded(client, calls)

    assert all(r.status_code == 200 for r in responses[:10])
    for r, (fid, bid) in zip(responses[10:], light_batches):
        assert r.status_code == 200 and r.json()["status"] == "voided"
        pending = client.get(f"/frames/{fid}/pending").json()["pending_verification"]
        assert [p["batch_id"] for p in pending] == [bid]


def test_long_breakdown_does_not_block_other_frame_writer(client):
    """新批跨数千色段、明细很长时，写事务已提交；别框的完工/断线仍可入账。"""
    nseg = 3000
    dense_fid = client.post("/frames", json={
        "name": "长明细框",
        "segments": [{"color": f"C{i % 12}", "stitch_count": 50} for i in range(nseg)]
    }).json()["frame_id"]  # 总针数 150000

    light_fid = client.post("/frames", json={
        "name": "别框",
        "segments": [{"color": "R", "stitch_count": 100000}]}).json()["frame_id"]
    light_bid = client.post(f"/frames/{light_fid}/batches",
                            json={"request_id": "light-long",
                                  "max_stitches": 1000}).json()["batch_id"]

    barrier = threading.Barrier(2)
    claim_resp: list = []
    complete_resp: list = []

    def long_claim():
        barrier.wait()
        claim_resp.append(client.post(
            f"/frames/{dense_fid}/batches",
            json={"request_id": "long-batch", "max_stitches": 150000}))

    def cross_complete():
        barrier.wait()
        complete_resp.append(client.post(f"/batches/{light_bid}/complete"))

    t1 = threading.Thread(target=long_claim)
    t2 = threading.Thread(target=cross_complete)
    t1.start(); t2.start(); t1.join(); t2.join()

    cr = claim_resp[0]
    kr = complete_resp[0]
    assert cr.status_code == 201, cr.text
    body = cr.json()
    assert (body["start_stitch"], body["end_stitch"]) == (1, 150000)
    assert len(body["color_segments"]) == nseg  # 明细确实很长
    assert kr.status_code == 200 and kr.json()["advanced"] is True
    # 别框针位已推进，未被长明细拖住
    assert client.get(f"/frames/{light_fid}").json()["confirmed_pos"] == 1000


# ---------- 同框并发领针 ----------

def test_same_frame_concurrent_distinct_claims_single_winner(client):
    fid = client.post("/frames", json={
        "name": "同框竞争",
        "segments": [{"color": f"C{i % 12}", "stitch_count": 20} for i in range(3000)]
    }).json()["frame_id"]

    n = 24
    calls = [("post", f"/frames/{fid}/batches",
              {"request_id": f"claim-{i}", "max_stitches": 200, "machine_id": "M"})
             for i in range(n)]
    responses = _post_threaded(client, calls)
    statuses = Counter(r.status_code for r in responses)
    assert statuses[201] == 1          # 只有一个请求入账成功
    assert set(statuses) <= {201, 409}  # 其余按在绣批拒发，绝不 500

    batches = client.get(f"/frames/{fid}/batches").json()
    assert len(batches) == 1
    b = batches[0]
    assert b["status"] == "active"
    assert (b["start_stitch"], b["end_stitch"]) == (1, 200)
    frame = client.get(f"/frames/{fid}").json()
    _assert_breakdown_matches(b, frame["segments"])


def test_rejected_request_id_is_reusable_after_outstanding_batch_done(client):
    fid = client.post("/frames", json={
        "name": "请求号复用",
        "segments": [{"color": "红", "stitch_count": 100},
                     {"color": "金", "stitch_count": 100}]}).json()["frame_id"]
    hold = client.post(f"/frames/{fid}/batches",
                        json={"request_id": "hold", "max_stitches": 100}).json()
    # 占用期间，新请求号被拒且未入账
    rejected = client.post(f"/frames/{fid}/batches",
                           json={"request_id": "reuse-me", "max_stitches": 50})
    assert rejected.status_code == 409
    assert client.post(f"/batches/{hold['batch_id']}/complete").json()["advanced"] is True
    # 同一请求号之后可以正常领批
    r = client.post(f"/frames/{fid}/batches",
                    json={"request_id": "reuse-me", "max_stitches": 50})
    assert r.status_code == 201
    b = r.json()
    assert (b["start_stitch"], b["end_stitch"]) == (101, 150)
    # 再重发该号仍返回原批（200）
    r2 = client.post(f"/frames/{fid}/batches",
                     json={"request_id": "reuse-me", "max_stitches": 50})
    assert r2.status_code == 200 and r2.json()["batch_id"] == b["batch_id"]


# ---------- 同框并发：领针 × 完工 × 断线 × 追加色段交错 ----------

@pytest.mark.parametrize("round_idx", range(6))
def test_same_frame_mixed_race_invariants(client, round_idx):
    segs = [{"color": f"R{i % 7}", "stitch_count": 10} for i in range(1000)]
    fid = client.post("/frames", json={"name": f"混合竞争{round_idx}", "segments": segs}).json()["frame_id"]
    seed = client.post(f"/frames/{fid}/batches",
                       json={"request_id": f"seed-{round_idx}",
                             "max_stitches": 1000}).json()
    bid = seed["batch_id"]

    calls = [
        ("post", f"/batches/{bid}/complete", None),
        ("post", f"/batches/{bid}/break", None),
        ("post", f"/frames/{fid}/batches",
         {"request_id": f"c1-{round_idx}", "max_stitches": 300}),
        ("post", f"/frames/{fid}/batches",
         {"request_id": f"c2-{round_idx}", "max_stitches": 300}),
        ("post", f"/frames/{fid}/segments",
         {"segments": [{"color": "追加", "stitch_count": 10} for _ in range(50)]}),
    ]
    responses = _post_threaded(client, calls)
    comp_r, break_r, c1_r, c2_r, app_r = responses

    # 任何交错下都不允许 5xx
    assert all(r.status_code < 500 for r in responses), [r.text for r in responses]
    assert app_r.status_code == 201

    # 种子批的完工与断线互斥：恰好一个先入账成功，另一个看到终态被拒
    comp_ok = comp_r.status_code == 200 and comp_r.json().get("advanced") is True
    break_ok = break_r.status_code == 200 and break_r.json().get("status") == "voided"
    assert comp_ok != break_ok, (comp_r.status_code, break_r.status_code)

    # 新领针只可能成功一个（或全部被在绣/待核拒掉）
    claim_statuses = [c1_r.status_code, c2_r.status_code]
    assert all(s in (201, 409) for s in claim_statuses)
    assert claim_statuses.count(201) <= 1

    frame = client.get(f"/frames/{fid}").json()
    batches = client.get(f"/frames/{fid}/batches").json()
    assert sum(1 for b in batches if b["status"] == "active") <= 1
    assert sum(1 for b in batches if b["status"] == "voided") <= 1

    for b in batches:
        _assert_breakdown_matches(b, frame["segments"])

    seed_row = next(b for b in batches if b["batch_id"] == bid)
    if seed_row["status"] == "completed":
        assert frame["confirmed_pos"] == 1000
        assert frame["pending_verification"] == []
    else:  # voided
        assert seed_row["status"] == "voided"
        assert frame["confirmed_pos"] == 0
        assert [p["batch_id"] for p in frame["pending_verification"]] == [bid]

    # 追加的 50 段（每段 10 针）已入账，总针数 10500
    assert frame["total_stitches"] == 10500
    assert len(frame["segments"]) == 1050
