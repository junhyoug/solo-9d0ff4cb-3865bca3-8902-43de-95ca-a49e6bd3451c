"""试跑页的默认批次与两组默认限额/周期方案。

默认数据故意构造出“预览截止压力 + 批量大工作量 + 周期限额”的组合，
打开页面直接点“开始试跑”就能看到跨周期续跑、节流停跑时段与预览超时。
"""

from __future__ import annotations

from .simulator import POLICY_BATCH_FIRST, POLICY_PREVIEW_RESERVE

DEFAULT_TASKS: list[dict] = [
    # --- 在线预览：到达时刻 / 所需 CPU 毫秒 / 截止时刻 ---
    {"id": "pv-1", "type": "preview", "name": "首页首屏预览",
     "arrive_ms": 0, "cpu_ms": 180, "deadline_ms": 400},
    {"id": "pv-2", "type": "preview", "name": "商品主图预览",
     "arrive_ms": 120, "cpu_ms": 260, "deadline_ms": 700},
    {"id": "pv-3", "type": "preview", "name": "详情长图预览",
     "arrive_ms": 300, "cpu_ms": 200, "deadline_ms": 600},
    {"id": "pv-4", "type": "preview", "name": "搜索结果预览",
     "arrive_ms": 500, "cpu_ms": 320, "deadline_ms": 1100},
    {"id": "pv-5", "type": "preview", "name": "活动会场预览",
     "arrive_ms": 700, "cpu_ms": 240, "deadline_ms": 1000},
    {"id": "pv-6", "type": "preview", "name": "评论晒图预览",
     "arrive_ms": 900, "cpu_ms": 160, "deadline_ms": 1300},
    # --- 批量缩图：到达时刻 / 所需 CPU 毫秒（无截止） ---
    {"id": "th-1", "type": "thumb", "name": "相册批次 01",
     "arrive_ms": 0, "cpu_ms": 500},
    {"id": "th-2", "type": "thumb", "name": "相册批次 02",
     "arrive_ms": 50, "cpu_ms": 700},
    {"id": "th-3", "type": "thumb", "name": "商品批次 03",
     "arrive_ms": 200, "cpu_ms": 450},
    {"id": "th-4", "type": "thumb", "name": "商品批次 04",
     "arrive_ms": 400, "cpu_ms": 800},
    {"id": "th-5", "type": "thumb", "name": "评论批次 05",
     "arrive_ms": 600, "cpu_ms": 350},
    {"id": "th-6", "type": "thumb", "name": "活动批次 06",
     "arrive_ms": 800, "cpu_ms": 600},
]

DEFAULT_PROFILES: list[dict] = [
    {
        "id": "A",
        "name": "方案 A · 60% 限额 + 预览留额",
        "period_ms": 1000,
        "quota_ms": 600,
        "policy": POLICY_PREVIEW_RESERVE,
        "reserve_ms": 240,
    },
    {
        "id": "B",
        "name": "方案 B · 90% 限额 + 批任务先用",
        "period_ms": 1000,
        "quota_ms": 900,
        "policy": POLICY_BATCH_FIRST,
        "reserve_ms": 0,
    },
]


def default_payload() -> dict:
    return {"tasks": [dict(t) for t in DEFAULT_TASKS],
            "profiles": [dict(p) for p in DEFAULT_PROFILES]}
