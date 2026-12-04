"""单核容器两类任务（在线预览 / 批量缩图）的周期 CPU 额度试跑引擎。

模型口径（与页面说明、测试中的 1ms 参考实现完全一致）：

* 时间单位为毫秒（整数）。单核下 1ms 的 CPU 工作对应 1ms 的实际执行。
* 每个周期 ``[p*period_ms, (p+1)*period_ms)`` 内，两类任务共享
  ``quota_ms`` 的 CPU 额度（对应 cgroup 的 cpu.cfs_quota_us /
  cpu.cfs_period_us，单核容器要求 quota <= period）。
* 额度按实际执行的毫秒数扣减；本周期额度用满后，剩余时间停跑（节流），
  直接等到下一个周期边界，新周期额度重新发放。任务已完成的部分进度
  始终保留，下周期继续。
* 调度以 1ms 切片为最小记账粒度、可抢占：
  - ``batch_first``（批任务先用）：已到达的缩图任务按到达顺序 FIFO
    严格优先，预览只在没有可跑缩图时按截止时间最早优先（EDF）填空。
  - ``preview_reserve``（给预览留额度）：预览按 EDF 优先；另外可设
    ``reserve_ms`` 硬预留——每个周期缩图最多消耗 ``quota_ms - reserve_ms``
    ，预留部分只给预览；预览用不完也不会借给缩图（保守口径，便于观察
    预留的代价）。
* 预览任务在其 ``deadline_ms`` 时刻仍未完成，则在该时刻被终止
  （status=timeout），已经执行的 CPU 毫秒照常从周期额度中扣减。
* 所有时间均为确定性的离散整数时间，不模拟调度开销、IO、内存与网络。

本模块用“分块事件推进”实现：一次连续执行一段相同选择的切片，块长受
剩余工作量、周期剩余额度、周期边界、缩图预留上限、下一个到达/截止事件
约束。``tests/test_simulator.py`` 里另有一个直白的 1ms 逐拍参考实现，
并用随机场景证明两者结果一致。
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

POLICY_PREVIEW_RESERVE = "preview_reserve"
POLICY_BATCH_FIRST = "batch_first"
POLICIES = (POLICY_PREVIEW_RESERVE, POLICY_BATCH_FIRST)

TYPE_PREVIEW = "preview"
TYPE_THUMB = "thumb"
TASK_TYPES = (TYPE_PREVIEW, TYPE_THUMB)

# 安全上限：正常输入远不会触及；触及后未完成任务标记为 capped。
MAX_LOOP_ITERATIONS = 100_000
MAX_SIM_TIME_MS = 10**9

# 输入约束（试跑页面向运维手工录入，限制极端值以保证响应速度）。
MAX_TASKS = 40
MAX_TIME_MS = 60_000
MAX_CPU_MS = 20_000
MAX_PERIOD_MS = 60_000


class ScenarioError(ValueError):
    """输入场景不合法。"""


# ---------------------------------------------------------------------------
# 校验与归一化
# ---------------------------------------------------------------------------

def _as_int(value: Any, field: str, *, minimum: int | None = None,
            maximum: int | None = None, required: bool = True) -> int | None:
    if value is None or value == "":
        if required:
            raise ScenarioError(f"字段 {field} 不能为空")
        return None
    if isinstance(value, bool):
        raise ScenarioError(f"字段 {field} 必须是整数毫秒，不能是布尔值")
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and value.is_integer():
        num = int(value)
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        num = int(value.strip())
    else:
        raise ScenarioError(f"字段 {field} 必须是整数毫秒，收到 {value!r}")
    if minimum is not None and num < minimum:
        raise ScenarioError(f"字段 {field} 不能小于 {minimum}（当前 {num}）")
    if maximum is not None and num > maximum:
        raise ScenarioError(f"字段 {field} 不能大于 {maximum}（当前 {num}）")
    return num


def normalize_tasks(raw_tasks: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ScenarioError("至少需要一个任务")
    if len(raw_tasks) > MAX_TASKS:
        raise ScenarioError(f"任务数量最多 {MAX_TASKS} 个（当前 {len(raw_tasks)}）")

    tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_tasks):
        if not isinstance(raw, dict):
            raise ScenarioError(f"第 {index + 1} 个任务格式不正确")
        tid = str(raw.get("id") or f"task-{index + 1}").strip()
        if not tid:
            tid = f"task-{index + 1}"
        if tid in seen_ids:
            raise ScenarioError(f"任务 id 重复：{tid}")
        seen_ids.add(tid)

        ttype = raw.get("type")
        if ttype not in TASK_TYPES:
            raise ScenarioError(
                f"任务 {tid} 的类型必须是 preview（在线预览）或 thumb（批量缩图）"
            )
        name = str(raw.get("name") or tid).strip()[:40] or tid
        arrive = _as_int(raw.get("arrive_ms", 0), f"{tid}.arrive_ms",
                         minimum=0, maximum=MAX_TIME_MS)
        cpu = _as_int(raw.get("cpu_ms"), f"{tid}.cpu_ms",
                      minimum=1, maximum=MAX_CPU_MS)
        deadline = None
        if ttype == TYPE_PREVIEW:
            deadline = _as_int(raw.get("deadline_ms"), f"{tid}.deadline_ms",
                               minimum=0, maximum=MAX_TIME_MS)
        else:
            dl = raw.get("deadline_ms")
            if dl not in (None, ""):
                deadline = _as_int(dl, f"{tid}.deadline_ms",
                                   minimum=0, maximum=MAX_TIME_MS)
        tasks.append({
            "id": tid,
            "type": ttype,
            "name": name,
            "arrive_ms": arrive,
            "cpu_ms": cpu,
            "deadline_ms": deadline,
        })
    return tasks


def normalize_profile(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScenarioError(f"第 {index + 1} 组方案格式不正确")
    pid = str(raw.get("id") or f"profile-{index + 1}").strip()
    name = str(raw.get("name") or f"方案 {chr(65 + index) if index < 26 else index + 1}").strip()[:40]
    period = _as_int(raw.get("period_ms"), f"{pid}.period_ms",
                     minimum=1, maximum=MAX_PERIOD_MS)
    quota = _as_int(raw.get("quota_ms"), f"{pid}.quota_ms",
                    minimum=1, maximum=MAX_PERIOD_MS)
    if quota > period:
        raise ScenarioError(
            f"方案 {name}：单核容器每周期额度 quota_ms({quota}) 不能大于周期 "
            f"period_ms({period})；例如 800/1000 表示 80% CPU 限额"
        )
    policy = raw.get("policy", POLICY_PREVIEW_RESERVE)
    if policy not in POLICIES:
        raise ScenarioError(f"方案 {name} 的调度策略非法：{policy!r}")
    reserve = _as_int(raw.get("reserve_ms", 0), f"{pid}.reserve_ms",
                     minimum=0, maximum=quota)
    if policy == POLICY_BATCH_FIRST:
        # 批任务优先生效时不做硬预留，页面也会禁用该输入。
        reserve = 0
    return {
        "id": pid,
        "name": name,
        "period_ms": period,
        "quota_ms": quota,
        "policy": policy,
        "reserve_ms": reserve,
    }


def parse_scenario(payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ScenarioError("请求体必须是 JSON 对象")
    tasks = normalize_tasks(payload.get("tasks"))
    raw_profiles = payload.get("profiles")
    if not isinstance(raw_profiles, list) or not raw_profiles:
        raise ScenarioError("至少需要一组限额/周期方案")
    if len(raw_profiles) > 4:
        raise ScenarioError("一次最多试跑 4 组方案（页面默认两组）")
    profiles = [normalize_profile(raw, i) for i, raw in enumerate(raw_profiles)]
    ids = [p["id"] for p in profiles]
    if len(set(ids)) != len(ids):
        raise ScenarioError("方案 id 不能重复")
    return tasks, profiles


# ---------------------------------------------------------------------------
# 核心引擎（分块事件推进）
# ---------------------------------------------------------------------------

def _edf_key(tk: dict[str, Any]) -> tuple[Any, int, str]:
    deadline = tk["deadline"]
    return (deadline if deadline is not None else 10**18, tk["arrive"], tk["id"])


def _fifo_key(tk: dict[str, Any]) -> tuple[int, str]:
    return (tk["arrive"], tk["id"])


def _run_engine(specs: list[dict[str, Any]], *, quota: int, period: int,
                policy: str, reserve: int) -> dict[str, Any]:
    """按给定限额/周期/策略跑一遍，返回内部结果字典。"""
    tasks: list[dict[str, Any]] = []
    for spec in specs:
        tasks.append({
            "id": spec["id"],
            "type": spec["type"],
            "name": spec.get("name", spec["id"]),
            "arrive": spec["arrive_ms"],
            "work": spec["cpu_ms"],
            "deadline": spec.get("deadline_ms"),
            "remaining": spec["cpu_ms"],
            "executed": 0,
            "status": "pending",          # pending | done | timeout | capped
            "finish": None,
            "timeout_at": None,
            "segments": [],               # 已合并的连续执行区间 [start, end)
        })

    quota_used: dict[int, int] = {}       # period index -> 两类合计已用 CPU ms
    thumb_used: dict[int, int] = {}       # period index -> 缩图已用 CPU ms
    throttle_raw: list[list[int]] = []    # 额度耗尽导致的停跑区间
    events: list[dict[str, Any]] = []

    t = 0
    iterations = 0
    capped_by_guard = False

    while True:
        iterations += 1
        if iterations > MAX_LOOP_ITERATIONS or t > MAX_SIM_TIME_MS:
            for tk in tasks:
                if tk["status"] == "pending":
                    tk["status"] = "capped"
            capped_by_guard = True
            break

        # 1) 截止时刻到达：预览到期未完成即终止（在任何调度之前）。
        for tk in tasks:
            if (tk["status"] == "pending" and tk["type"] == TYPE_PREVIEW
                    and tk["deadline"] is not None and tk["deadline"] <= t):
                tk["status"] = "timeout"
                tk["timeout_at"] = tk["deadline"]
                events.append({"t": tk["deadline"], "kind": "timeout",
                               "task_id": tk["id"], "name": tk["name"]})

        if all(tk["status"] != "pending" for tk in tasks):
            break

        # 永久饥饿快路：硬预留占满整个周期额度（reserve == quota）时，
        # 缩图在任何周期都拿不到 CPU；等预览全部终态后，剩余缩图直接标记
        # 为模拟截断，避免逐周期空转触碰迭代上限。
        if (policy == POLICY_PREVIEW_RESERVE and reserve >= quota
                and all(tk["type"] == TYPE_THUMB
                        for tk in tasks if tk["status"] == "pending")):
            for tk in tasks:
                if tk["status"] == "pending":
                    tk["status"] = "capped"
            capped_by_guard = True
            break

        p = t // period
        period_start = p * period
        period_end = period_start + period
        q_used = quota_used.get(p, 0)
        q_left = quota - q_used

        next_deadline = min(
            (tk["deadline"] for tk in tasks
             if tk["status"] == "pending" and tk["type"] == TYPE_PREVIEW
             and tk["deadline"] is not None and tk["deadline"] > t),
            default=None,
        )

        # 2) 本周期共享额度已用完：节流停跑到周期边界（中途不越过预览截止）。
        if q_left <= 0:
            jump_target = period_end
            if next_deadline is not None and next_deadline < jump_target:
                jump_target = next_deadline
            if jump_target > t:
                throttle_raw.append([t, jump_target])
                events.append({"t": t, "kind": "throttle_start"})
            t = jump_target
            continue

        # 3) 当前时刻已到达、可调度的任务。
        runnable = [tk for tk in tasks
                    if tk["status"] == "pending"
                    and tk["arrive"] <= t and tk["remaining"] > 0]
        next_arrival = min(
            (tk["arrive"] for tk in tasks
             if tk["status"] == "pending" and tk["arrive"] > t),
            default=None,
        )

        if not runnable:
            targets = [x for x in (next_arrival, next_deadline) if x is not None]
            if not targets:
                # 理论上不可达：存在 pending 且 remaining>0 的任务却既未到达
                # 也没有未来到达时刻（数据自相矛盾）。推进 1ms 兜底。
                t += 1
                continue
            t = min(targets)
            continue

        # 4) 按策略选择本块执行的任务。
        chosen: dict[str, Any] | None = None
        if policy == POLICY_BATCH_FIRST:
            batches = sorted(
                (tk for tk in runnable if tk["type"] == TYPE_THUMB),
                key=_fifo_key,
            )
            if batches:
                chosen = batches[0]
            else:
                previews = sorted(
                    (tk for tk in runnable if tk["type"] == TYPE_PREVIEW),
                    key=_edf_key,
                )
                chosen = previews[0] if previews else None
        else:  # POLICY_PREVIEW_RESERVE
            batch_cap = quota - reserve
            b_used = thumb_used.get(p, 0)
            previews = sorted(
                (tk for tk in runnable if tk["type"] == TYPE_PREVIEW),
                key=_edf_key,
            )
            if previews:
                chosen = previews[0]
            else:
                batches = sorted(
                    (tk for tk in runnable if tk["type"] == TYPE_THUMB),
                    key=_fifo_key,
                )
                if batches and b_used < batch_cap:
                    chosen = batches[0]

        if chosen is None:
            # 预览预留口径下：缩图本周期的预留上限已到，剩余额度留给预览，
            # 而当前没有可跑预览 —— 空转到下一个到达/截止/周期边界。
            targets = [period_end]
            if next_arrival is not None:
                targets.append(next_arrival)
            if next_deadline is not None:
                targets.append(next_deadline)
            nt = min(targets)
            t = nt if nt > t else t + 1
            continue

        # 5) 计算连续执行块的长度（所有会改变调度/记账的边界都不能越过）。
        caps = [
            chosen["remaining"],
            q_left,
            period_end - t,
        ]
        if chosen["type"] == TYPE_THUMB and policy == POLICY_PREVIEW_RESERVE:
            caps.append((quota - reserve) - thumb_used.get(p, 0))
        if next_arrival is not None and next_arrival > t:
            caps.append(next_arrival - t)
        if (chosen["type"] == TYPE_PREVIEW and chosen["deadline"] is not None
                and chosen["deadline"] > t):
            caps.append(chosen["deadline"] - t)
        chunk = min(caps)
        if chunk <= 0:  # 兜底，正常不会发生
            chunk = 1

        start, end = t, t + chunk
        chosen["remaining"] -= chunk
        chosen["executed"] += chunk
        quota_used[p] = quota_used.get(p, 0) + chunk
        if chosen["type"] == TYPE_THUMB:
            thumb_used[p] = thumb_used.get(p, 0) + chunk

        segs = chosen["segments"]
        if segs and segs[-1][1] == start:
            segs[-1][1] = end
        else:
            segs.append([start, end])

        t = end
        if chosen["remaining"] == 0:
            chosen["status"] = "done"
            chosen["finish"] = t
            events.append({"t": t, "kind": "complete",
                           "task_id": chosen["id"], "name": chosen["name"]})

    # 合并相邻/重叠的节流区间。
    throttle_intervals: list[list[int]] = []
    for start, end in sorted(throttle_raw):
        if end <= start:
            continue
        if throttle_intervals and start <= throttle_intervals[-1][1]:
            if end > throttle_intervals[-1][1]:
                throttle_intervals[-1][1] = end
        else:
            throttle_intervals.append([start, end])

    max_period = max(quota_used.keys(), default=-1)
    periods = []
    for p in range(0, max_period + 1):
        ps, pe = p * period, (p + 1) * period
        used = quota_used.get(p, 0)
        b_used = thumb_used.get(p, 0)
        thr_ms = 0
        for s, e in throttle_intervals:
            thr_ms += max(0, min(e, pe) - max(s, ps))
        periods.append({
            "index": p,
            "start_ms": ps,
            "end_ms": pe,
            "quota_ms": quota,
            "used_ms": used,
            "preview_used_ms": used - b_used,
            "thumb_used_ms": b_used,
            "throttle_ms": thr_ms,
            "utilization_pct": round(100.0 * used / quota, 1) if quota else 0.0,
        })

    return {
        "tasks": tasks,
        "throttle_intervals": throttle_intervals,
        "periods": periods,
        "events": events,
        "iterations": iterations,
        "capped_by_guard": capped_by_guard,
        "end_time_ms": t,
    }


def _public_task(tk: dict[str, Any], baseline_finish: int | None,
                 baseline_status: str | None) -> dict[str, Any]:
    return {
        "id": tk["id"],
        "type": tk["type"],
        "name": tk["name"],
        "arrive_ms": tk["arrive"],
        "cpu_ms": tk["work"],
        "deadline_ms": tk["deadline"],
        "status": tk["status"],
        "finish_ms": tk["finish"],
        "timeout_ms": tk["timeout_at"],
        "executed_ms": tk["executed"],
        "remaining_ms": tk["remaining"],
        "segments": [list(seg) for seg in tk["segments"]],
        "baseline_finish_ms": baseline_finish,
        "baseline_status": baseline_status,
    }


def _summarize(public_tasks: list[dict[str, Any]],
               throttle_intervals: list[list[int]]) -> dict[str, Any]:
    previews = [t for t in public_tasks if t["type"] == TYPE_PREVIEW]
    thumbs = [t for t in public_tasks if t["type"] == TYPE_THUMB]

    prev_done = [t for t in previews if t["status"] == "done"]
    prev_timeout = [t for t in previews if t["status"] == "timeout"]
    prev_capped = [t for t in previews if t["status"] == "capped"]
    thumb_done = [t for t in thumbs if t["status"] == "done"]
    thumb_timeout = [t for t in thumbs if t["status"] == "timeout"]
    thumb_capped = [t for t in thumbs if t["status"] == "capped"]

    # 预览相对截止的余量：完成时刻 - 截止（<=0 表示提前；超时任务记为 0，
    # 因为引擎恰好在截止时刻终止）。
    prev_margins = []
    for t in prev_done:
        if t["deadline_ms"] is not None and t["finish_ms"] is not None:
            prev_margins.append(t["finish_ms"] - t["deadline_ms"])
    prev_last_resolve = max(
        [t["finish_ms"] for t in prev_done if t["finish_ms"] is not None] +
        [t["timeout_ms"] for t in prev_timeout if t["timeout_ms"] is not None],
        default=None,
    )

    thumb_makespan = max((t["finish_ms"] for t in thumb_done), default=None)
    base_thumb_finishes = [t["baseline_finish_ms"] for t in thumb_done
                           if t["baseline_finish_ms"] is not None]
    base_thumb_makespan = max(base_thumb_finishes, default=None)

    slowdown_ms = None
    slowdown_pct = None
    if thumb_makespan is not None and base_thumb_makespan is not None:
        slowdown_ms = thumb_makespan - base_thumb_makespan
        if base_thumb_makespan > 0:
            slowdown_pct = round(100.0 * slowdown_ms / base_thumb_makespan, 1)

    # 每个缩图任务相对无限制基线的额外耗时。
    task_slowdown = []
    for t in thumbs:
        if t["status"] == "done" and t["baseline_finish_ms"] is not None \
                and t["finish_ms"] is not None:
            task_slowdown.append({
                "id": t["id"],
                "name": t["name"],
                "finish_ms": t["finish_ms"],
                "baseline_finish_ms": t["baseline_finish_ms"],
                "extra_ms": t["finish_ms"] - t["baseline_finish_ms"],
            })

    return {
        "preview_total": len(previews),
        "preview_done": len(prev_done),
        "preview_timeout": len(prev_timeout),
        "preview_capped": len(prev_capped),
        "preview_min_margin_ms": min(prev_margins, default=None),
        "preview_last_resolve_ms": prev_last_resolve,
        "thumb_total": len(thumbs),
        "thumb_done": len(thumb_done),
        "thumb_timeout": len(thumb_timeout),
        "thumb_capped": len(thumb_capped),
        "thumb_makespan_ms": thumb_makespan,
        "baseline_thumb_makespan_ms": base_thumb_makespan,
        "thumb_slowdown_ms": slowdown_ms,
        "thumb_slowdown_pct": slowdown_pct,
        "thumb_task_slowdown": task_slowdown,
        "throttled_ms": sum(e - s for s, e in throttle_intervals),
        "throttle_interval_count": len(throttle_intervals),
        "total_executed_ms": sum(t["executed_ms"] for t in public_tasks),
        "capped": any(t["status"] == "capped" for t in public_tasks),
    }


def run_profile(specs: list[dict[str, Any]], profile: dict[str, Any]) -> dict[str, Any]:
    """跑一组方案，并附带“同顺序策略、无限额度”的基线对照。"""
    result = _run_engine(
        specs,
        quota=profile["quota_ms"],
        period=profile["period_ms"],
        policy=profile["policy"],
        reserve=profile["reserve_ms"],
    )
    baseline = _run_engine(
        specs,
        quota=10**12,
        period=10**12,
        policy=profile["policy"],
        reserve=0,
    )
    baseline_by_id = {tk["id"]: tk for tk in baseline["tasks"]}

    public_tasks = [
        _public_task(
            tk,
            baseline_by_id[tk["id"]]["finish"],
            baseline_by_id[tk["id"]]["status"],
        )
        for tk in result["tasks"]
    ]
    summary = _summarize(public_tasks, result["throttle_intervals"])

    return {
        "profile": deepcopy(profile),
        "tasks": public_tasks,
        "throttle_intervals": result["throttle_intervals"],
        "periods": result["periods"],
        "events": result["events"],
        "summary": summary,
        "engine": {
            "iterations": result["iterations"],
            "capped_by_guard": result["capped_by_guard"],
            "end_time_ms": result["end_time_ms"],
        },
    }


def run_scenario(payload: Any) -> dict[str, Any]:
    """校验整页提交并试跑全部方案，返回可直接 JSON 序列化的结果。"""
    tasks, profiles = parse_scenario(payload)
    runs = [run_profile(tasks, profile) for profile in profiles]

    comparison = []
    for run in runs:
        p = run["profile"]
        s = run["summary"]
        comparison.append({
            "profile_id": p["id"],
            "profile_name": p["name"],
            "quota_ms": p["quota_ms"],
            "period_ms": p["period_ms"],
            "cpu_limit_pct": round(100.0 * p["quota_ms"] / p["period_ms"], 1),
            "policy": p["policy"],
            "reserve_ms": p["reserve_ms"],
            **{k: s[k] for k in (
                "preview_total", "preview_done", "preview_timeout",
                "preview_capped", "preview_min_margin_ms",
                "preview_last_resolve_ms", "thumb_total", "thumb_done",
                "thumb_capped", "thumb_makespan_ms",
                "baseline_thumb_makespan_ms", "thumb_slowdown_ms",
                "thumb_slowdown_pct", "throttled_ms",
                "throttle_interval_count", "capped",
            )},
        })

    return {
        "tasks": tasks,
        "profiles": profiles,
        "runs": runs,
        "comparison": comparison,
    }
