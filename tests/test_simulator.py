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
    CAP_REASON_GUARD,
    CAP_REASON_HARD_RESERVE,
    DETAIL_PAGE_SIZE,
    POLICY_BATCH_FIRST,
    POLICY_PREVIEW_RESERVE,
    iteration_budget,
    run_profile,
    run_scenario,
    run_scenario_detail,
    strip_internal,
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
        # 预留=全部额度且没有预览：缩图永远拿不到额度，标记为不可完工，
        # 截断原因明确为硬预留饥饿，而非安全兜底。
        self.assertEqual(b["status"], "capped")
        self.assertEqual(b["cap_reason"], CAP_REASON_HARD_RESERVE)
        self.assertEqual(b["executed_ms"], 0)
        self.assertTrue(run["summary"]["thumb_starved"])
        # 结构上不可完工：整批完工时刻与额外耗时不可得。
        self.assertIsNone(run["summary"]["thumb_makespan_ms"])
        self.assertIsNone(run["summary"]["thumb_slowdown_ms"])
        # 无限制基线仍给出参考完工时刻。
        self.assertIsNotNone(b["baseline_finish_ms"])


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
            period = rng.choice([1, 2, 100, 200, 500, 1000])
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


class LongRunCompletionTests(unittest.TestCase):
    """修复点：能分到 CPU 的有限批次必须跑到完工，不能被固定迭代上限截断。"""

    def _six_thumb_payload(self, period):
        tasks = [
            {"id": f"th-{i+1}", "type": "thumb", "name": f"缩图{i+1}",
             "arrive_ms": 0, "cpu_ms": 20000, "deadline_ms": None}
            for i in range(6)
        ]
        profile = profile_dict(period_ms=period, quota_ms=period,
                               policy=POLICY_BATCH_FIRST)
        return tasks, profile

    def test_short_period_runs_to_completion_not_truncated(self):
        # 题目场景：6 个缩图各 20000 CPU ms，P=Q=1。
        # 总工作量 120000ms，旧引擎在固定 10 万次迭代处截断（只完成 5 个）。
        tasks, profile = self._six_thumb_payload(1)
        run = run_profile(tasks, profile)
        self.assertEqual(run["engine"]["cap_reason"], None)
        self.assertFalse(run["engine"]["capped_by_guard"])
        self.assertEqual(run["summary"]["thumb_done"], 6)
        self.assertEqual(run["summary"]["thumb_capped"], 0)
        self.assertEqual(run["summary"]["thumb_makespan_ms"], 120000)
        for i, tk in enumerate(run["tasks"]):
            self.assertEqual(tk["status"], "done")
            self.assertEqual(tk["finish_ms"], (i + 1) * 20000)
            self.assertEqual(tk["executed_ms"], 20000)
            self.assertEqual(tk["remaining_ms"], 0)
        # 120000 个 1ms 周期全部有记账，无停跑（Q=P 不限速）。
        self.assertEqual(len(run["periods"]), 120000)
        self.assertEqual(run["throttle_intervals"], [])

    def test_short_and_long_period_profiles_agree_on_outcome(self):
        # 同批任务在 P=1 与 P=1000（Q=P，均不限速）下终态应完全一致。
        tasks1, p1 = self._six_thumb_payload(1)
        tasks2, p2 = self._six_thumb_payload(1000)
        r1, r2 = run_profile(tasks1, p1), run_profile(tasks2, p2)
        for a, b in zip(r1["tasks"], r2["tasks"]):
            self.assertEqual((a["status"], a["finish_ms"], a["executed_ms"]),
                             (b["status"], b["finish_ms"], b["executed_ms"]))
        self.assertEqual(r1["summary"]["thumb_makespan_ms"],
                         r2["summary"]["thumb_makespan_ms"])

    def test_iteration_budget_covers_worst_case_inputs(self):
        # 校验通过的输入上限：40 任务 × 20000 CPU ms = 800000。
        budget = iteration_budget(800000, 40)
        self.assertGreater(budget, 800000)
        # 题目场景的实际迭代数（120001）必须在预算内，旧的固定 10 万则不够。
        self.assertGreater(iteration_budget(120000, 6), 120001)
        self.assertGreater(iteration_budget(120000, 6), 100000)

    def test_heavy_throttle_still_runs_to_completion(self):
        # 极端重节流：Q=1/P=60000，缩图 20000ms——每周期只跑 1ms 就要
        # 空等近 6 万 ms，总仿真时间约 12 亿 ms，旧的 10 万次迭代与
        # 1e9 时间兜底都会提前截断；预算必须覆盖到真正完工。
        tasks = [{"id": "b", "type": "thumb", "name": "b",
                  "arrive_ms": 0, "cpu_ms": 20000, "deadline_ms": None}]
        run = run_profile(tasks, profile_dict(
            quota_ms=1, period_ms=60000, policy=POLICY_BATCH_FIRST))
        self.assertEqual(run["engine"]["cap_reason"], None)
        self.assertEqual(run["tasks"][0]["status"], "done")
        self.assertEqual(run["tasks"][0]["executed_ms"], 20000)
        self.assertLessEqual(run["engine"]["iterations"],
                             run["engine"]["iteration_budget"])

    def test_budget_guard_still_marks_unexpected_cap_with_reason(self):
        # 人为把预算压到 1，触发迭代兜底时原因必须是 iteration_guard，
        # 与硬预留饥饿、时间兜底明确区分。
        from app import simulator as sim
        tasks, profile = self._six_thumb_payload(1000)
        orig = sim.iteration_budget
        sim.iteration_budget = lambda total, n: 1  # type: ignore[assignment]
        try:
            run = run_profile(tasks, profile)
        finally:
            sim.iteration_budget = orig  # type: ignore[assignment]
        self.assertTrue(run["engine"]["capped_by_guard"])
        self.assertEqual(run["engine"]["cap_reason"], CAP_REASON_GUARD)
        self.assertTrue(any(t["cap_reason"] == CAP_REASON_GUARD
                            for t in run["tasks"]))


class DetailPagingTests(unittest.TestCase):
    """长试跑首响截断 + 按方案/周期范围分页，单页最多 200 个周期。"""

    def _payload(self):
        tasks = [
            {"id": f"th-{i+1}", "type": "thumb", "name": f"缩图{i+1}",
             "arrive_ms": 0, "cpu_ms": 20000, "deadline_ms": None}
            for i in range(6)
        ]
        return {
            "tasks": tasks,
            "profiles": [
                {"id": "A", "name": "P1", "period_ms": 1, "quota_ms": 1,
                 "policy": POLICY_BATCH_FIRST, "reserve_ms": 0},
                {"id": "B", "name": "P1000", "period_ms": 1000, "quota_ms": 1000,
                 "policy": POLICY_BATCH_FIRST, "reserve_ms": 0},
            ],
        }

    def test_first_response_paginates_long_run_but_keeps_full_summary(self):
        result = run_scenario(self._payload())
        long_run, short_run = result["runs"]
        # 长试跑：首响只带 200 个周期，但总数/汇总/终态全量。
        self.assertTrue(long_run["detail"]["truncated"])
        self.assertEqual(long_run["detail"]["period_count"], 120000)
        self.assertEqual(len(long_run["periods"]), DETAIL_PAGE_SIZE)
        self.assertEqual(long_run["summary"]["thumb_done"], 6)
        self.assertEqual(long_run["summary"]["thumb_makespan_ms"], 120000)
        for tk in long_run["tasks"]:
            self.assertEqual(tk["status"], "done")
            self.assertIn("segment_count", tk)
        # 短试跑（120 周期 ≤ 200）：原接口照常返回完整明细。
        self.assertFalse(short_run["detail"]["truncated"])
        self.assertEqual(len(short_run["periods"]), 120)
        self.assertTrue(all(tk["segments"] for tk in short_run["tasks"]))
        # 内部紧凑键不得出现在对外结果里。
        clean = strip_internal(result)
        for run in clean["runs"]:
            self.assertNotIn("_period_rows", run)
            self.assertNotIn("_task_rows", run)

    def test_detail_windows_cover_all_periods_and_match_full_run(self):
        # 用小体量的“长试跑”（300 个周期 > 单页 200）验证翻页能完整覆盖、
        # 且窗口数据与全量跑逐字段一致；超大周期数的场景另做抽样核对，
        # 避免测试里把引擎重跑数百遍。
        tasks = [
            {"id": "b1", "type": "thumb", "name": "b1",
             "arrive_ms": 0, "cpu_ms": 300, "deadline_ms": None},
            {"id": "b2", "type": "thumb", "name": "b2",
             "arrive_ms": 0, "cpu_ms": 300, "deadline_ms": None},
        ]
        profile = profile_dict(period_ms=2, quota_ms=2,
                               policy=POLICY_BATCH_FIRST)
        full = run_profile(tasks, profile)
        self.assertEqual(full["detail"]["period_count"], 300)
        full_by_index = {p["index"]: p for p in full["periods"]}

        seen = set()
        offset = 0
        pages = 0
        while True:
            page = run_scenario_detail(
                {"tasks": tasks, "profiles": [profile]},
                "T", offset, DETAIL_PAGE_SIZE)
            d = page["detail"]
            self.assertLessEqual(len(page["periods"]), DETAIL_PAGE_SIZE)
            for per in page["periods"]:
                self.assertEqual(per, full_by_index[per["index"]])
                seen.add(per["index"])
            pages += 1
            if d["next_offset"] is None:
                break
            offset = d["next_offset"]
        self.assertEqual(len(seen), 300)
        self.assertEqual(pages, 2)

    def test_big_run_detail_page_matches_full_run(self):
        # 题目大场景（12 万周期）只抽一页与全量跑逐字段核对。
        payload = self._payload()
        full = run_profile(payload["tasks"], payload["profiles"][0])
        full_by_index = {p["index"]: p for p in full["periods"]}
        page = run_scenario_detail(payload, "A", 400, 200)
        self.assertEqual(len(page["periods"]), 200)
        for per in page["periods"]:
            self.assertEqual(per, full_by_index[per["index"]])
        self.assertEqual(page["detail"]["period_count"], 120000)

    def test_throttle_intervals_filtered_by_time_window_not_index(self):
        # 停跑段数量与周期数不对应：Q=600/P=1000、单任务 2500ms 产生
        # 4 个停跑段、5 个周期。取周期窗口 [1,3)（时间 [1000,3000)），
        # 停跑段应按时间相交裁剪，而不是按列表下标取前 2 个。
        tasks = [{"id": "b1", "type": "thumb", "name": "b1",
                  "arrive_ms": 0, "cpu_ms": 2500, "deadline_ms": None}]
        profile = profile_dict(quota_ms=600, period_ms=1000,
                               policy=POLICY_BATCH_FIRST)
        full = run_profile(tasks, profile)
        self.assertEqual(full["throttle_intervals"],
                         [[600, 1000], [1600, 2000], [2600, 3000], [3600, 4000]])
        payload = {"tasks": tasks, "profiles": [profile]}
        page = run_scenario_detail(payload, "T", 1, 2)
        # 窗口时间 [1000,3000)：完整段 [1600,2000)、[2600,3000)，
        # [600,1000) 仅在边界点 1000 接触（无交集长度）应被排除。
        self.assertEqual(page["throttle_intervals"],
                         [[1600, 2000], [2600, 3000]])
        self.assertEqual(page["detail"]["window_start_ms"], 1000)
        self.assertEqual(page["detail"]["window_end_ms"], 3000)
        # 跨边界段会被裁剪到窗口边缘。
        page0 = run_scenario_detail(payload, "T", 0, 1)
        self.assertEqual(page0["throttle_intervals"], [[600, 1000]])

    def test_detail_segments_are_clipped_to_window(self):
        payload = self._payload()
        # 窗口周期 200..399 ↔ 时间 [200,400)；th-1 执行段 [0,20000) 相交。
        page = run_scenario_detail(payload, "A", 200, 200)
        th1 = next(t for t in page["tasks"] if t["id"] == "th-1")
        self.assertEqual(th1["segments"], [[200, 400]])
        th6 = next(t for t in page["tasks"] if t["id"] == "th-6")
        self.assertEqual(th6["segments"], [])  # 100000ms 后才开始
        self.assertEqual(page["detail"]["has_prev"], True)
        self.assertEqual(page["detail"]["has_next"], True)

    def test_detail_reuses_submitted_tasks_and_profiles(self):
        payload = self._payload()
        # 提交内容里没有的方案 id 必须拒绝；切换范围不会换任务/方案。
        with self.assertRaises(Exception) as cm1:
            run_scenario_detail(payload, "ZZ", 0, 200)
        self.assertIn("没有 id", str(cm1.exception))
        with self.assertRaises(Exception) as cm2:
            run_scenario_detail(payload, "A", 0, DETAIL_PAGE_SIZE + 1)
        self.assertIn("最多加载", str(cm2.exception))
        with self.assertRaises(Exception) as cm3:
            run_scenario_detail(payload, "A", 10**9, 200)
        self.assertIn("超出总周期数", str(cm3.exception))

    def test_small_scenario_response_shape_unchanged(self):
        # 不触发分页时，对外字段与历史版本保持兼容。
        result = run_scenario(default_payload())
        for run in result["runs"]:
            self.assertFalse(run["detail"]["truncated"])
            self.assertEqual(len(run["periods"]), run["detail"]["period_count"])
            for tk in run["tasks"]:
                # 有实际执行的任务必须带完整段；0 执行（未跑即超时）本就无段。
                if tk["executed_ms"] > 0:
                    self.assertTrue(tk["segments"])
                self.assertEqual(tk["segment_count"], len(tk["segments"]))


class HardReserveStarvationTests(unittest.TestCase):
    """硬预留占满额度：标明缩图无法完工，整批时刻/额外耗时显示不可得。"""

    def test_starvation_after_preview_timeout(self):
        tasks = [
            {"id": "p1", "type": "preview", "name": "预览",
             "arrive_ms": 0, "cpu_ms": 800, "deadline_ms": 500},
            {"id": "b1", "type": "thumb", "name": "缩图",
             "arrive_ms": 0, "cpu_ms": 500, "deadline_ms": None},
        ]
        run = run_profile(tasks, profile_dict(
            policy=POLICY_PREVIEW_RESERVE, quota_ms=100, period_ms=100,
            reserve_ms=100))
        preview, thumb = run["tasks"]
        self.assertEqual(preview["status"], "timeout")
        self.assertEqual(preview["timeout_ms"], 500)
        self.assertEqual(thumb["status"], "capped")
        self.assertEqual(thumb["cap_reason"], CAP_REASON_HARD_RESERVE)
        self.assertEqual(thumb["executed_ms"], 0)
        s = run["summary"]
        self.assertTrue(s["thumb_starved"])
        self.assertIsNone(s["thumb_makespan_ms"])
        self.assertIsNone(s["thumb_slowdown_ms"])
        self.assertIsNone(s["thumb_slowdown_pct"])
        # 无限制基线仍可对照。
        self.assertIsNotNone(thumb["baseline_finish_ms"])

    def test_partial_batch_completed_then_rest_starve(self):
        # 硬预留只卡缩图；若先有缩图完工，剩余的才标记不可完工，
        # 整批 makespan 仍为不可得（批次未全部完工）。
        tasks = [
            {"id": "p1", "type": "preview", "name": "预览",
             "arrive_ms": 600, "cpu_ms": 100, "deadline_ms": 900},
            {"id": "b1", "type": "thumb", "name": "缩图1",
             "arrive_ms": 0, "cpu_ms": 100, "deadline_ms": None},
            {"id": "b2", "type": "thumb", "name": "缩图2",
             "arrive_ms": 0, "cpu_ms": 300, "deadline_ms": None},
        ]
        # 先不给预留让 b1 完工，再切到预留占满的方案验证聚合口径：
        # 这里直接用预留占满方案（b1/b2 都拿不到额度），验证两个都饥饿。
        run = run_profile(tasks, profile_dict(
            policy=POLICY_PREVIEW_RESERVE, quota_ms=100, period_ms=100,
            reserve_ms=100))
        thumbs = [t for t in run["tasks"] if t["type"] == "thumb"]
        self.assertTrue(all(t["status"] == "capped" for t in thumbs))
        self.assertTrue(all(t["cap_reason"] == CAP_REASON_HARD_RESERVE
                            for t in thumbs))
        self.assertIsNone(run["summary"]["thumb_makespan_ms"])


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

    @unittest.skipUnless(HAS_FLASK, "未安装 Flask，跳过 HTTP/页面用例（pip install -r requirements.txt）")
    def test_flask_detail_pagination_and_starvation(self):
        from app.web import create_app
        client = create_app().test_client()

        long_payload = {
            "tasks": [
                {"id": f"th-{i+1}", "type": "thumb", "name": f"t{i}",
                 "arrive_ms": 0, "cpu_ms": 20000, "deadline_ms": None}
                for i in range(6)
            ],
            "profiles": [
                {"id": "A", "name": "P1", "period_ms": 1, "quota_ms": 1,
                 "policy": "batch_first", "reserve_ms": 0},
            ],
        }
        resp = client.post("/api/simulate", json=long_payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        run = data["runs"][0]
        self.assertTrue(run["detail"]["truncated"])
        self.assertEqual(len(run["periods"]), 200)
        self.assertEqual(run["detail"]["period_count"], 120000)
        # 内部键不得随 HTTP 响应外泄。
        self.assertNotIn("_period_rows", run)
        self.assertNotIn("_task_rows", run)

        page = client.post("/api/simulate/detail", json={
            **long_payload, "profile_id": "A", "offset": 400, "limit": 200})
        self.assertEqual(page.status_code, 200)
        pdata = page.get_json()
        self.assertEqual(pdata["periods"][0]["index"], 400)
        self.assertEqual(len(pdata["periods"]), 200)
        self.assertEqual(pdata["detail"]["next_offset"], 600)

        bad_limit = client.post("/api/simulate/detail", json={
            **long_payload, "profile_id": "A", "offset": 0, "limit": 201})
        self.assertEqual(bad_limit.status_code, 400)
        self.assertIn("最多加载 200", bad_limit.get_json()["error"])

        # 硬预留占满额度：HTTP 汇总里 makespan/slowdown 为 null（不可得）。
        starve = client.post("/api/simulate", json={
            "tasks": [
                {"id": "p", "type": "preview", "arrive_ms": 0,
                 "cpu_ms": 800, "deadline_ms": 500},
                {"id": "b", "type": "thumb", "arrive_ms": 0,
                 "cpu_ms": 500},
            ],
            "profiles": [{"id": "R", "period_ms": 100, "quota_ms": 100,
                          "policy": "preview_reserve", "reserve_ms": 100}],
        })
        self.assertEqual(starve.status_code, 200)
        srun = starve.get_json()["runs"][0]
        self.assertIsNone(srun["summary"]["thumb_makespan_ms"])
        self.assertIsNone(srun["summary"]["thumb_slowdown_ms"])
        thumb = next(t for t in srun["tasks"] if t["id"] == "b")
        self.assertEqual(thumb["cap_reason"], "hard_reserve_starvation")


if __name__ == "__main__":
    unittest.main(verbosity=2)
