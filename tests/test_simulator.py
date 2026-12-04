"""模拟器测试：关键场景 + 与直白 1ms 参考实现的随机等价性。

运行：
    python -m unittest discover -s tests -v
或：
    python tests/test_simulator.py
"""

from __future__ import annotations

import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.simulator import (  # noqa: E402
    POLICY_BATCH_FIRST,
    POLICY_PREVIEW_RESERVE,
    run_profile,
    run_scenario,
)
from app.scenario import default_payload  # noqa: E402

try:  # 引擎测试只依赖标准库；Flask 接口用例在未安装 Flask 时跳过。
    import flask  # noqa: F401
    HAS_FLASK = True
except ImportError:
    HAS_FLASK = False


# ---------------------------------------------------------------------------
# 直白的 1ms 逐拍参考实现（语义基准，刻意写得朴素、易核对）
# ---------------------------------------------------------------------------

def tick_reference(specs, *, quota, period, policy, reserve, horizon=400_000):
    tasks = [dict(s, remaining=s["cpu_ms"], executed=0, status="pending",
                  finish=None, timeout_at=None, segments=[]) for s in specs]
    used_q = {}
    used_b = {}
    blocked_flags = []  # 每个 t 一拍是否处于“额度耗尽停跑”
    t = 0
    while t < horizon and any(x["status"] == "pending" for x in tasks):
        # 截止时刻处理
        for tk in tasks:
            if (tk["status"] == "pending" and tk["type"] == "preview"
                    and tk["deadline_ms"] is not None and tk["deadline_ms"] <= t):
                tk["status"] = "timeout"
                tk["timeout_at"] = tk["deadline_ms"]
        if not any(x["status"] == "pending" for x in tasks):
            break

        p = t // period
        q_used = used_q.get(p, 0)
        if q_used >= quota:
            blocked_flags.append(True)
            t += 1
            continue
        blocked_flags.append(False)

        runnable = [tk for tk in tasks
                    if tk["status"] == "pending" and tk["arrive_ms"] <= t
                    and tk["remaining"] > 0]
        chosen = None
        if policy == POLICY_BATCH_FIRST:
            batches = sorted([x for x in runnable if x["type"] == "thumb"],
                             key=lambda x: (x["arrive_ms"], x["id"]))
            if batches:
                chosen = batches[0]
            else:
                prevs = sorted([x for x in runnable if x["type"] == "preview"],
                               key=lambda x: (x["deadline_ms"]
                                              if x["deadline_ms"] is not None else 10**18,
                                              x["arrive_ms"], x["id"]))
                chosen = prevs[0] if prevs else None
        else:
            cap = quota - reserve
            b_used = used_b.get(p, 0)
            prevs = sorted([x for x in runnable if x["type"] == "preview"],
                           key=lambda x: (x["deadline_ms"]
                                          if x["deadline_ms"] is not None else 10**18,
                                          x["arrive_ms"], x["id"]))
            if prevs:
                chosen = prevs[0]
            else:
                batches = sorted([x for x in runnable if x["type"] == "thumb"],
                                 key=lambda x: (x["arrive_ms"], x["id"]))
                if batches and b_used < cap:
                    chosen = batches[0]

        if chosen is None:
            # 与分块引擎一致：空转一拍（无额度消耗）。
            t += 1
            continue

        # 执行 1ms 切片 [t, t+1)
        start = t
        chosen["remaining"] -= 1
        chosen["executed"] += 1
        used_q[p] = used_q.get(p, 0) + 1
        if chosen["type"] == "thumb":
            used_b[p] = used_b.get(p, 0) + 1
        segs = chosen["segments"]
        if segs and segs[-1][1] == start:
            segs[-1][1] = start + 1
        else:
            segs.append([start, start + 1])
        t += 1
        if chosen["remaining"] == 0:
            chosen["status"] = "done"
            chosen["finish"] = t

    # 汇总节流区间
    throttle = []
    i = 0
    while i < len(blocked_flags):
        if blocked_flags[i]:
            j = i
            while j + 1 < len(blocked_flags) and blocked_flags[j + 1]:
                j += 1
            throttle.append([i, j + 1])
            i = j + 1
        else:
            i += 1

    return {
        "tasks": {tk["id"]: tk for tk in tasks},
        "throttle": throttle,
    }


def profile_dict(**kw):
    base = {"id": "T", "name": "T", "period_ms": 1000, "quota_ms": 800,
            "policy": POLICY_PREVIEW_RESERVE, "reserve_ms": 0}
    base.update(kw)
    return base


class CrossPeriodContinuationTests(unittest.TestCase):
    def test_single_thumb_spans_five_periods_progress_kept(self):
        # Q=600/P=1000（60% 限额），任务 2500ms、0 时刻到达：
        # 2500 = 600*4 + 100，占用 5 个周期的额度：
        # p0 [0,600) -> 节流 [600,1000)
        # p1 [1000,1600) -> 节流 [1600,2000)
        # p2 [2000,2600) -> 节流 [2600,3000)
        # p3 [3000,3600) -> 节流 [3600,4000)
        # p4 [4000,4100) 跑完剩余 100。
        tasks = [{"id": "b1", "type": "thumb", "name": "b1",
                  "arrive_ms": 0, "cpu_ms": 2500, "deadline_ms": None}]
        run = run_profile(tasks, profile_dict(quota_ms=600, period_ms=1000,
                                              policy=POLICY_BATCH_FIRST))
        t = run["tasks"][0]
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["finish_ms"], 4100)
        self.assertEqual(t["executed_ms"], 2500)
        self.assertEqual(t["remaining_ms"], 0)
        self.assertEqual(t["segments"],
                         [[0, 600], [1000, 1600], [2000, 2600],
                          [3000, 3600], [4000, 4100]])
        self.assertEqual(run["throttle_intervals"],
                         [[600, 1000], [1600, 2000], [2600, 3000], [3600, 4000]])
        self.assertEqual([p["used_ms"] for p in run["periods"]],
                         [600, 600, 600, 600, 100])
        self.assertEqual([p["throttle_ms"] for p in run["periods"]],
                         [400, 400, 400, 400, 0])
        # 跨周期续跑确实产生了多个执行段
        self.assertGreaterEqual(len(t["segments"]), 2)

    def test_partial_progress_survives_period_boundary(self):
        # Q=300/P=1000，任务 700ms、100ms 才到达：
        # [100,400) 用掉 p0 额度 -> 节流 [400,1000)；
        # p1 [1000,1300) 用掉 300 -> 节流 [1300,2000)；
        # p2 [2000,2100) 跑完剩余 100。
        tasks = [{"id": "b", "type": "thumb", "name": "b",
                  "arrive_ms": 100, "cpu_ms": 700, "deadline_ms": None}]
        run = run_profile(tasks, profile_dict(quota_ms=300, period_ms=1000))
        t = run["tasks"][0]
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["segments"], [[100, 400], [1000, 1300], [2000, 2100]])
        self.assertEqual(t["finish_ms"], 2100)
        self.assertEqual(run["throttle_intervals"],
                         [[400, 1000], [1300, 2000]])


class PreviewTimeoutTests(unittest.TestCase):
    def test_timeout_at_deadline_charges_used_quota(self):
        tasks = [{"id": "p", "type": "preview", "name": "p",
                  "arrive_ms": 0, "cpu_ms": 500, "deadline_ms": 300}]
        run = run_profile(tasks, profile_dict(quota_ms=1000, period_ms=1000))
        t = run["tasks"][0]
        self.assertEqual(t["status"], "timeout")
        self.assertEqual(t["timeout_ms"], 300)
        self.assertIsNone(t["finish_ms"])
        # 到期前实际执行了 300ms，已用额度照扣，且没有超过截止的执行段。
        self.assertEqual(t["executed_ms"], 300)
        self.assertEqual(t["remaining_ms"], 200)
        self.assertEqual(t["segments"], [[0, 300]])
        self.assertEqual(run["periods"][0]["preview_used_ms"], 300)
        self.assertEqual(run["periods"][0]["used_ms"], 300)
        # 截止时刻之后不再有任何执行/节流记账之外的动作
        self.assertTrue(all(e[1] <= 300 for e in t["segments"]))

    def test_completes_exactly_at_deadline_is_on_time(self):
        tasks = [{"id": "p", "type": "preview", "name": "p",
                  "arrive_ms": 0, "cpu_ms": 300, "deadline_ms": 300}]
        run = run_profile(tasks, profile_dict(quota_ms=1000, period_ms=1000))
        t = run["tasks"][0]
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["finish_ms"], 300)
        self.assertIsNone(t["timeout_ms"])
        self.assertEqual(t["segments"], [[0, 300]])

    def test_timeout_during_throttle_still_killed_at_deadline(self):
        # Q=200/P=1000：预览 0ms 到达、需要 1000ms、截止 1500。
        # 第一周期 [0,200) 跑 200 后节流 [200,1000)；第二周期 [1000,1200)
        # 再跑 200 后额度用尽，节流 [1200,2000)；截止 1500 落在节流段中，
        # 必须在 1500 被停掉，而不是等到周期边界。
        tasks = [{"id": "p", "type": "preview", "name": "p",
                  "arrive_ms": 0, "cpu_ms": 1000, "deadline_ms": 1500}]
        run = run_profile(tasks, profile_dict(quota_ms=200, period_ms=1000))
        t = run["tasks"][0]
        self.assertEqual(t["status"], "timeout")
        self.assertEqual(t["timeout_ms"], 1500)
        self.assertEqual(t["executed_ms"], 400)
        self.assertEqual(t["segments"], [[0, 200], [1000, 1200]])
        self.assertIn([1200, 1500], run["throttle_intervals"])
        # 节流区间被截止时刻切开：[1200,1500) 后 1500 处任务终止，
        # 之后若没有 pending 任务，引擎结束，不再产生 [1500,2000)。
        self.assertEqual(run["throttle_intervals"], [[200, 1000], [1200, 1500]])


class PolicyAndReserveTests(unittest.TestCase):
    def test_batch_first_causes_preview_timeout_but_reserve_saves_it(self):
        tasks = [
            {"id": "b", "type": "thumb", "name": "batch",
             "arrive_ms": 0, "cpu_ms": 1000, "deadline_ms": None},
            {"id": "p", "type": "preview", "name": "preview",
             "arrive_ms": 0, "cpu_ms": 400, "deadline_ms": 600},
        ]
        batch_first = run_profile(
            tasks, profile_dict(policy=POLICY_BATCH_FIRST, quota_ms=1000, period_ms=1000))
        p_bf = next(t for t in batch_first["tasks"] if t["id"] == "p")
        b_bf = next(t for t in batch_first["tasks"] if t["id"] == "b")
        self.assertEqual(p_bf["status"], "timeout")
        self.assertEqual(p_bf["timeout_ms"], 600)
        self.assertEqual(p_bf["executed_ms"], 0)  # 缩图全程占着核
        self.assertEqual(b_bf["finish_ms"], 1000)

        reserve = run_profile(
            tasks, profile_dict(policy=POLICY_PREVIEW_RESERVE, reserve_ms=0,
                                quota_ms=1000, period_ms=1000))
        p_rs = next(t for t in reserve["tasks"] if t["id"] == "p")
        self.assertEqual(p_rs["status"], "done")
        self.assertEqual(p_rs["finish_ms"], 400)  # EDF 预览先跑，截止 600 内完成

    def test_hard_reserve_caps_batch_per_period(self):
        tasks = [
            {"id": "b", "type": "thumb", "name": "batch",
             "arrive_ms": 0, "cpu_ms": 1000, "deadline_ms": None},
            {"id": "p", "type": "preview", "name": "preview",
             "arrive_ms": 500, "cpu_ms": 200, "deadline_ms": 1000},
        ]
        run = run_profile(
            tasks, profile_dict(policy=POLICY_PREVIEW_RESERVE,
                                quota_ms=1000, period_ms=1000, reserve_ms=300))
        b = next(t for t in run["tasks"] if t["id"] == "b")
        p = next(t for t in run["tasks"] if t["id"] == "p")
        # 第一周期缩图最多 Q-R=700：[0,500) 先跑，预览到达后 [500,700)
        # 跑完预览；缩图再跑 [700,900) 达到 700 上限后空转到周期末。
        self.assertEqual(p["status"], "done")
        self.assertEqual(p["finish_ms"], 700)
        self.assertEqual(run["periods"][0]["thumb_used_ms"], 700)
        self.assertEqual(run["periods"][0]["preview_used_ms"], 200)
        # 第二周期把缩图剩余 300 跑完
        self.assertEqual(b["status"], "done")
        self.assertEqual(b["segments"], [[0, 500], [700, 900], [1000, 1300]])
        self.assertEqual(b["finish_ms"], 1300)

    def test_reserve_all_quota_starves_batch(self):
        tasks = [{"id": "b", "type": "thumb", "name": "batch",
                  "arrive_ms": 0, "cpu_ms": 50, "deadline_ms": None}]
        run = run_profile(
            tasks, profile_dict(policy=POLICY_PREVIEW_RESERVE,
                                quota_ms=100, period_ms=100, reserve_ms=100))
        b = run["tasks"][0]
        # 预留=全部额度且没有预览：缩图永远拿不到额度，安全截断兜底。
        self.assertEqual(b["status"], "capped")
        self.assertEqual(b["executed_ms"], 0)


class RandomEquivalenceTests(unittest.TestCase):
    def test_chunk_engine_matches_tick_reference(self):
        rng = random.Random(20261204)
        for case in range(60):
            n_tasks = rng.randint(1, 8)
            specs = []
            for i in range(n_tasks):
                ttype = rng.choice(["preview", "preview", "thumb"])
                arrive = rng.randint(0, 120)
                cpu = rng.randint(1, 260)
                deadline = None
                if ttype == "preview":
                    deadline = arrive + rng.randint(20, 500)
                specs.append({"id": f"t{i}", "type": ttype, "name": f"t{i}",
                              "arrive_ms": arrive, "cpu_ms": cpu,
                              "deadline_ms": deadline})
            period = rng.choice([100, 200, 500, 1000])
            quota = rng.randint(1, period)
            policy = rng.choice([POLICY_BATCH_FIRST, POLICY_PREVIEW_RESERVE])
            reserve = rng.randint(0, max(0, quota - 1)) if policy == POLICY_PREVIEW_RESERVE else 0

            got = run_profile(specs, profile_dict(quota_ms=quota, period_ms=period,
                                                  policy=policy, reserve_ms=reserve))
            ref = tick_reference(specs, quota=quota, period=period,
                                 policy=policy, reserve=reserve)

            for gt in got["tasks"]:
                rt = ref["tasks"][gt["id"]]
                self.assertEqual(gt["status"], rt["status"],
                                 f"case {case} task {gt['id']} status mismatch "
                                 f"specs={specs} profile={quota}/{period}/{policy}/{reserve}")
                self.assertEqual(gt["finish_ms"], rt["finish"],
                                 f"case {case} task {gt['id']} finish mismatch")
                self.assertEqual(gt["timeout_ms"], rt["timeout_at"],
                                 f"case {case} task {gt['id']} timeout mismatch")
                self.assertEqual(gt["executed_ms"], rt["executed"],
                                 f"case {case} task {gt['id']} executed mismatch")
                self.assertEqual(gt["segments"], rt["segments"],
                                 f"case {case} task {gt['id']} segments mismatch\n"
                                 f"got={gt['segments']}\nref={rt['segments']}")
            self.assertEqual(got["throttle_intervals"], ref["throttle"],
                             f"case {case} throttle mismatch\n"
                             f"got={got['throttle_intervals']}\nref={ref['throttle']}\n"
                             f"specs={specs} profile={quota}/{period}/{policy}/{reserve}")


class ScenarioApiTests(unittest.TestCase):
    def test_default_scenario_runs_both_profiles(self):
        payload = default_payload()
        result = run_scenario(payload)
        self.assertEqual(len(result["runs"]), 2)
        for run in result["runs"]:
            self.assertEqual(len(run["tasks"]), len(payload["tasks"]))
            self.assertIn("summary", run)
            # 默认数据每组都应有节流或至少完整记账
            self.assertGreaterEqual(run["summary"]["total_executed_ms"], 0)

    def test_validation_rejects_quota_above_period(self):
        from app.simulator import ScenarioError
        payload = default_payload()
        payload["profiles"][0]["quota_ms"] = 1200
        payload["profiles"][0]["period_ms"] = 1000
        with self.assertRaises(ScenarioError):
            run_scenario(payload)

    @unittest.skipUnless(HAS_FLASK, "未安装 Flask，跳过 HTTP/页面用例（pip install -r requirements.txt）")
    def test_flask_endpoints(self):
        from app.web import create_app
        app = create_app()
        client = app.test_client()
        resp = client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "ok")

        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("CPU 限额试跑台".encode("utf-8"), page.data)

        defaults = client.get("/api/defaults")
        self.assertEqual(defaults.status_code, 200)
        self.assertEqual(len(defaults.get_json()["profiles"]), 2)

        ok = client.post("/api/simulate", json=default_payload())
        self.assertEqual(ok.status_code, 200, ok.data)
        data = ok.get_json()
        self.assertEqual(len(data["runs"]), 2)
        for run in data["runs"]:
            self.assertTrue(run["periods"])

        bad = client.post("/api/simulate", json={
            "tasks": [{"id": "p", "type": "preview", "arrive_ms": 0,
                       "cpu_ms": 10, "deadline_ms": 5}],
            "profiles": [{"id": "A", "period_ms": 100, "quota_ms": 200,
                          "policy": "batch_first"}],
        })
        self.assertEqual(bad.status_code, 400)
        self.assertIn("不能大于周期", bad.get_json()["error"])
        # JSON 响应应直接输出 UTF-8 中文，而不是 \\uXXXX 转义
        self.assertIn("不能大于周期".encode("utf-8"), bad.data)

        empty = client.post("/api/simulate", json={"tasks": [], "profiles": []})
        self.assertEqual(empty.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
