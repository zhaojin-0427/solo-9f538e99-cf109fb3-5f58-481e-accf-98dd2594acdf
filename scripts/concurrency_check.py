#!/usr/bin/env python3
"""跨框回报 / 同框并发自测脚本（仅用标准库，对运行中的服务发真实 HTTP 请求）。

用法：
    # 先启动服务（Docker Compose 或本地 uvicorn）
    docker compose up --build
    # 另开终端：
    python scripts/concurrency_check.py --base http://localhost:8000

检查内容：
  1. 密集色段框的集中重发风暴期间，其他绣框的完工回报全部成功且低延迟；
  2. 同框并发领不同请求号时，恰好一个入账成功，其余 409，全程无 5xx；
  3. 同框“完工 / 断线 / 领针 / 追加色段”交错多轮，状态与明细恒等不变量成立；
  4. 被在绣批拒发的请求号，在批次完工后可原样再用并从入账针位发批。

退出码 0 表示全部检查通过，非 0 表示有失败项。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid


class Checker:
    def __init__(self, base: str, segments: int, replay_threads: int,
                 cross_frames: int, race_rounds: int):
        self.base = base.rstrip("/")
        self.segments = segments
        self.replay_threads = replay_threads
        self.cross_frames = cross_frames
        self.race_rounds = race_rounds
        self.run_id = uuid.uuid4().hex[:8]
        self.failures: list[str] = []
        self.lock = threading.Lock()

    # ---------- HTTP ----------

    def call(self, method: str, path: str, payload: dict | None = None,
             timeout: float = 60.0):
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            status = e.code
        except Exception as e:  # 连接失败等
            return 0, {"_exc": repr(e)}, (time.perf_counter() - t0) * 1000
        ms = (time.perf_counter() - t0) * 1000
        try:
            return status, json.loads(raw) if raw else {}, ms
        except json.JSONDecodeError:
            return status, {"_raw": raw[:300]}, ms

    def ok(self, cond: bool, msg: str) -> None:
        print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
        if not cond:
            self.failures.append(msg)

    # ---------- 不变量 ----------

    @staticmethod
    def _ranges(segments: list[dict]) -> list[tuple[str, int, int]]:
        pos = 0
        out = []
        for s in segments:
            out.append((s["color"], pos + 1, pos + s["stitch_count"]))
            pos += s["stitch_count"]
        return out

    def assert_breakdown(self, batch: dict, segments: list[dict], label: str) -> None:
        parts = batch.get("color_segments", [])
        ranged = self._ranges(segments)
        good = bool(parts)
        if good:
            good = parts[0]["from"] == batch["start_stitch"] and \
                parts[-1]["to"] == batch["end_stitch"]
        total = 0
        for p in parts:
            if not (p["stitches"] == p["to"] - p["from"] + 1):
                good = False
            if not any(color == p["color"] and lo <= p["from"] and hi >= p["to"]
                       for color, lo, hi in ranged):
                good = False
            total += p["stitches"]
        if good and total != batch["end_stitch"] - batch["start_stitch"] + 1:
            good = False
        for prev, nxt in zip(parts, parts[1:]):
            if nxt["from"] != prev["to"] + 1:
                good = False
        self.ok(good, f"{label} 批次 {batch.get('batch_id')} "
                      f"[{batch.get('start_stitch')},{batch.get('end_stitch')}] "
                      f"明细与实发针号一致（{len(parts)} 段，{total} 针）")

    # ---------- 场景 1：跨框回报不被密集重发拖住 ----------

    def phase_cross_frame(self) -> None:
        print(f"\n== 场景 1：密集框（{self.segments} 色段）重发风暴 × "
              f"{self.replay_threads} + 跨框完工 × {self.cross_frames} ==")
        segs = [{"color": f"C{i % 12}", "stitch_count": 10}
                for i in range(self.segments)]
        st, fr, _ = self.call("POST", "/frames",
                               {"name": f"密集框-{self.run_id}", "segments": segs})
        assert st == 201, fr
        dense = fr["frame_id"]
        st, hot, _ = self.call("POST", f"/frames/{dense}/batches",
                                {"request_id": f"hot-{self.run_id}",
                                 "max_stitches": 30, "machine_id": "M"})
        assert st == 201, hot
        hot_id = hot["batch_id"]

        lights = []
        for i in range(self.cross_frames):
            st, lf, _ = self.call("POST", "/frames", {
                "name": f"轻框-{self.run_id}-{i}",
                "segments": [{"color": "R", "stitch_count": 100000}]})
            assert st == 201, lf
            st, lb, _ = self.call("POST", f"/frames/{lf['frame_id']}/batches",
                                   {"request_id": f"light-{self.run_id}-{i}",
                                    "max_stitches": 1000})
            assert st == 201, lb
            lights.append(lb["batch_id"])

        barrier = threading.Barrier(self.replay_threads + self.cross_frames)
        replay_status, replay_ms, cross_status, cross_ms = [], [], [], []
        err = []

        def replay_worker():
            barrier.wait()
            s, b, ms = self.call("POST", f"/frames/{dense}/batches",
                                   {"request_id": f"hot-{self.run_id}",
                                    "max_stitches": 30, "machine_id": "M"})
            with self.lock:
                replay_status.append(s)
                replay_ms.append(ms)
                if s != 200 or b.get("batch_id") != hot_id:
                    err.append(("replay", s, b))

        def cross_worker(bid):
            barrier.wait()
            s, b, ms = self.call("POST", f"/batches/{bid}/complete")
            with self.lock:
                cross_status.append(s)
                cross_ms.append(ms)
                if not (s == 200 and b.get("advanced") is True):
                    err.append(("cross-complete", s, b))

        threads = [threading.Thread(target=replay_worker)
                   for _ in range(self.replay_threads)]
        threads += [threading.Thread(target=cross_worker, args=(b,)) for b in lights]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wall = (time.perf_counter() - t0) * 1000

        self.ok(all(s == 200 for s in replay_status),
                f"全部 {len(replay_status)} 个同号重发返回 200 原批 "
                f"（状态分布 {dict(_counts(replay_status))}）")
        self.ok(all(s == 200 for s in cross_status),
                f"全部 {len(cross_status)} 个别框完工回报成功 "
                f"（状态分布 {dict(_counts(cross_status))}）")
        self.ok(not err, f"无异常响应（{len(err)} 个异常）")
        if replay_ms:
            print(f"  重发延迟 ms: p50={_pct(replay_ms, 50):.0f} "
                  f"p95={_pct(replay_ms, 95):.0f} max={max(replay_ms):.0f}")
        if cross_ms:
            print(f"  跨框完工延迟 ms: "
                  f"{[f'{x:.0f}' for x in sorted(cross_ms)]}；墙钟 {wall:.0f}ms")
        self.ok(max(cross_ms, default=0) < 5000,
                "别框完工最大延迟 < 5s（busy timeout 内）")

    # ---------- 场景 2：同框并发不同请求号 ----------

    def phase_distinct_claims(self) -> None:
        n = 32
        print(f"\n== 场景 2：同框 {n} 个并发不同请求号领针 ==")
        segs = [{"color": f"C{i % 12}", "stitch_count": 20} for i in range(3000)]
        st, fr, _ = self.call("POST", "/frames",
                               {"name": f"同框并发-{self.run_id}", "segments": segs})
        assert st == 201, fr
        fid = fr["frame_id"]
        barrier = threading.Barrier(n)
        results = []

        def worker(i):
            barrier.wait()
            s, b, ms = self.call("POST", f"/frames/{fid}/batches",
                                  {"request_id": f"claim-{self.run_id}-{i}",
                                   "max_stitches": 200, "machine_id": "M"})
            with self.lock:
                results.append((s, b))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wall = (time.perf_counter() - t0) * 1000
        counts = _counts(s for s, _ in results)
        print(f"  状态分布 {dict(counts)}，墙钟 {wall:.0f}ms")
        self.ok(counts.get(201, 0) == 1, f"恰好 1 个领针入账（201×{counts.get(201, 0)}）")
        self.ok(set(counts) <= {201, 409}, "其余请求均按在绣批 409 拒发，无 5xx")
        st, batches, _ = self.call("GET", f"/frames/{fid}/batches")
        self.ok(st == 200 and len(batches) == 1, f"历史中仅 1 个批次（{len(batches)}）")
        if batches:
            b = batches[0]
            self.ok(b["status"] == "active"
                    and (b["start_stitch"], b["end_stitch"]) == (1, 200),
                    f"获胜批针位 1-200、active（实际 {b['start_stitch']}-"
                    f"{b['end_stitch']} {b['status']}）")
            st, frame, _ = self.call("GET", f"/frames/{fid}")
            self.assert_breakdown(b, frame["segments"], "场景2")

    # ---------- 场景 3：同框混合竞争 ----------

    def phase_mixed_races(self) -> None:
        print(f"\n== 场景 3：同框 完工/断线/领针×2/追加色段 交错 × {self.race_rounds} 轮 ==")
        for rd in range(self.race_rounds):
            segs = [{"color": f"R{i % 7}", "stitch_count": 10} for i in range(1000)]
            st, fr, _ = self.call("POST", "/frames",
                                   {"name": f"混合-{self.run_id}-{rd}", "segments": segs})
            assert st == 201, fr
            fid = fr["frame_id"]
            st, seed, _ = self.call("POST", f"/frames/{fid}/batches",
                                     {"request_id": f"seed-{self.run_id}-{rd}",
                                      "max_stitches": 1000})
            assert st == 201, seed
            bid = seed["batch_id"]

            barrier = threading.Barrier(5)
            out = []

            def race_post(tag, path, payload):
                barrier.wait()
                s, b, _ = self.call("POST", path, payload)
                with self.lock:
                    out.append((tag, s, b))

            jobs = [
                ("complete", f"/batches/{bid}/complete", None),
                ("break", f"/batches/{bid}/break", None),
                ("claim1", f"/frames/{fid}/batches",
                 {"request_id": f"c1-{self.run_id}-{rd}", "max_stitches": 300}),
                ("claim2", f"/frames/{fid}/batches",
                 {"request_id": f"c2-{self.run_id}-{rd}", "max_stitches": 300}),
                ("append", f"/frames/{fid}/segments",
                 {"segments": [{"color": "追加", "stitch_count": 10} for _ in range(50)]}),
            ]
            threads = [threading.Thread(target=race_post, args=j) for j in jobs]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            by = {tag: (s, b) for tag, s, b in out}
            five = [(tag, s) for tag, s, _ in out if isinstance(s, int) and s >= 500]
            self.ok(not five, f"第{rd}轮 无 5xx（{[(tag, s) for tag, s, _ in out]}）")
            comp_won = by["complete"][0] == 200 and by["complete"][1].get("advanced") is True
            break_won = by["break"][0] == 200 and by["break"][1].get("status") == "voided"
            self.ok(comp_won != break_won,
                    f"第{rd}轮 完工与断线恰好一个先入账（complete={by['complete'][0]}, "
                    f"break={by['break'][0]}）")
            self.ok(by["append"][0] == 201, f"第{rd}轮 追加色段成功（{by['append'][0]}）")
            claim_status = [by["claim1"][0], by["claim2"][0]]
            self.ok(all(s in (201, 409) for s in claim_status)
                    and claim_status.count(201) <= 1,
                    f"第{rd}轮 并发领针仅 0/1 个成功（{claim_status}）")

            st, frame, _ = self.call("GET", f"/frames/{fid}")
            st, batches, _ = self.call("GET", f"/frames/{fid}/batches")
            self.ok(sum(b["status"] == "active" for b in batches) <= 1
                    and sum(b["status"] == "voided" for b in batches) <= 1,
                    f"第{rd}轮 终态至多一个 active/voided 批")
            for b in batches:
                self.assert_breakdown(b, frame["segments"], f"第{rd}轮")
            seed_row = next(b for b in batches if b["batch_id"] == bid)
            if seed_row["status"] == "completed":
                self.ok(frame["confirmed_pos"] == 1000,
                        f"第{rd}轮 完工入账后针位=1000（{frame['confirmed_pos']}）")
            else:
                self.ok(seed_row["status"] == "voided"
                        and frame["confirmed_pos"] == 0
                        and [p["batch_id"] for p in frame["pending_verification"]] == [bid],
                        f"第{rd}轮 断线入账后针位保持 0 且待核指向种子批")
            self.ok(frame["total_stitches"] == 10500 and len(frame["segments"]) == 1050,
                    f"第{rd}轮 追加后总针数 10500、色段 1050（"
                    f"{frame['total_stitches']} / {len(frame['segments'])}）")

    # ---------- 场景 4：被拒请求号可再用 ----------

    def phase_reuse_request_id(self) -> None:
        print("\n== 场景 4：被在绣批拒发的请求号完工后可再用 ==")
        st, fr, _ = self.call("POST", "/frames", payload={
            "name": f"复用-{self.run_id}",
            "segments": [{"color": "红", "stitch_count": 100},
                         {"color": "金", "stitch_count": 100}]})
        assert st == 201, fr
        fid = fr["frame_id"]
        st, hold, _ = self.call("POST", f"/frames/{fid}/batches",
                                 {"request_id": f"hold-{self.run_id}", "max_stitches": 100})
        assert st == 201, hold
        rid = f"reuse-{self.run_id}"
        s, _, _ = self.call("POST", f"/frames/{fid}/batches",
                             {"request_id": rid, "max_stitches": 50})
        self.ok(s == 409, f"在绣期间同新号领针被拒（{s}）")
        s, done, _ = self.call("POST", f"/batches/{hold['batch_id']}/complete")
        self.ok(s == 200 and done.get("advanced") is True, "种子批完工推进针位")
        s, b, _ = self.call("POST", f"/frames/{fid}/batches",
                             {"request_id": rid, "max_stitches": 50})
        self.ok(s == 201 and (b["start_stitch"], b["end_stitch"]) == (101, 150),
                f"原被拒请求号再用成功并从入账针位发批（status={s}, "
                f"range={b.get('start_stitch')}-{b.get('end_stitch')}）")
        if s == 201:
            s, b2, _ = self.call("POST", f"/frames/{fid}/batches",
                                  {"request_id": rid, "max_stitches": 50})
            self.ok(s == 200 and b2.get("batch_id") == b["batch_id"],
                    "同号第三次重发返回原批（200）")

    def run(self) -> int:
        print(f"目标服务：{self.base}（run={self.run_id}）")
        try:
            self.phase_cross_frame()
            self.phase_distinct_claims()
            self.phase_mixed_races()
            self.phase_reuse_request_id()
        except AssertionError as e:
            self.failures.append(f"场景初始化失败：{e}")
            print(f"\n[FATAL] 场景初始化失败：{e}")
        print("\n" + "=" * 60)
        if self.failures:
            print(f"结果：{len(self.failures)} 项检查失败：")
            for m in self.failures:
                print(f"  - {m}")
            return 1
        print("结果：全部并发/性能不变量检查通过 ✅")
        return 0


def _counts(items) -> dict:
    out: dict = {}
    for x in items:
        out[x] = out.get(x, 0) + 1
    return out


def _pct(values: list[float], p: int) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = min(len(ordered) - 1, int(round((p / 100) * (len(ordered) - 1))))
    return ordered[k]


def main() -> int:
    ap = argparse.ArgumentParser(description="续绣 API 跨框/同框并发自测")
    ap.add_argument("--base", default="http://localhost:8000", help="服务根地址")
    ap.add_argument("--segments", type=int, default=20000,
                    help="密集框色段数（每段 10 针，默认 20000）")
    ap.add_argument("--replay-threads", type=int, default=32,
                    help="密集框同号重发并发线程数")
    ap.add_argument("--cross-frames", type=int, default=8,
                    help="并发完工回报的别框数量")
    ap.add_argument("--race-rounds", type=int, default=3,
                    help="同框混合竞争轮数")
    args = ap.parse_args()
    return Checker(args.base, args.segments, args.replay_threads,
                   args.cross_frames, args.race_rounds).run()


if __name__ == "__main__":
    sys.exit(main())
