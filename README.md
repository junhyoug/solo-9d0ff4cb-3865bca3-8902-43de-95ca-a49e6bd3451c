# 图片站 CPU 限额试跑台（Flask + Docker Compose）

图片站把**在线预览**和**批量缩图**放在同一个单核容器里。运维在调 CPU 限额
（cgroup `cpu.cfs_quota_us / cpu.cfs_period_us`）之前，可以用这个试跑页：

- 直接改两类任务的**到达时刻**和**所需 CPU 毫秒**，给每个预览填**截止时刻**；
- 用**同一批任务**同时试跑**两组「每周期额度 / 周期」**（页面上即方案 A / B）；
- 两类任务**共享每周期额度**，用满就停跑等下一周期，**已算进度跨周期保留**；
- 预览到截止时刻还没完成就**在该时刻终止**，**已用掉的额度照扣**；
- 策略可切换：**给预览留额度**（EDF 优先 + 每周期硬预留 R）或**让批任务先用**（缩图 FIFO 严格优先）；
- 长试跑（逐周期明细超过 200 个周期，例如周期 1ms 的十几万周期场景）首屏
  先给**整轮对照与全量汇总**，逐周期/停跑/执行段**按方案与周期范围分页**
  查看，每页最多 200 个周期；切换范围始终复用该次提交的同一批任务与方案；
- 硬预留占满整周期额度（`R=Q`）时缩图在任何周期都分不到 CPU，页面明确
  标注**无法完工**，整批完工时刻与额外耗时显示为**不可得**；
- 逐项显示每个任务的**完成 / 超时时刻**，甘特图与时间带上**标出额度耗尽后停跑的时段**、周期边界与预览截止线，并给出两组对比和相对“无限额度基线”的缩图变慢百分比。

## 快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml 的目录）执行
docker compose up --build
# 看到 gunicorn listening on 0.0.0.0:8000 后，浏览器打开
open http://localhost:8000        # Linux: xdg-open http://localhost:8000
```

- 服务：`preview-cpu-trial`，宿主机端口 **8000** → 容器 8000；
- 镜像基于 `python:3.11-slim`，启动命令为
  `gunicorn -w 1 -b 0.0.0.0:8000 app.web:app`（仿真为请求内无状态计算，单 worker 足够）；
- 带健康检查 `/api/health`；停止：`docker compose down`。

> 本仓库的开发/核对环境没有 Docker 守护进程，因此 Compose 未能在该沙箱内实跑；
> 同一 gunicorn 入口与全部路由已在本机用同版本依赖验证，详见
> [`docs/VERIFICATION.md`](docs/VERIFICATION.md)。

## 本地直接运行（不用 Docker）

需要 Python 3.11+：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式一：gunicorn（与容器一致）
gunicorn -w 1 -b 127.0.0.1:8000 app.web:app

# 方式二：Flask 自带服务器（开发）
python -m app.web            # 或 flask --app app.web run --debug
```

打开 http://127.0.0.1:8000 。页面加载后会自动用内置示例批次试跑一次。

## 页面怎么用

1. **第 1 步 · 同一批任务**：表格每行一个任务，可选类型「预览 / 缩图」，
   编辑名称、到达时刻 ms、所需 CPU ms；预览行还要填截止 ms。
   可增删行、「恢复示例」。
2. **第 2 步 · 两组限额与周期**：每张方案卡填 `周期 period_ms` 与
   `每周期额度 quota_ms`（卡上实时显示等效单核 CPU 上限百分比），
   选策略；「预览留额」策略下可填 `预览硬预留 reserve_ms`。
   单核容器要求 `quota ≤ period`（如 800/1000 = 80%），前端与 API 都会校验。
3. **点「开始试跑 A / B」**：下方出现
   - 顶部两张结论卡 + 12 行指标对比表（预览达标/超时、缩图 makespan、
     基线、变慢 ms 与 %、停跑总时长等）；
   - 每个方案一块：统一时间量程的甘特图（停跑斜纹带、截止虚线、执行段、
     ✓/◆ 标记）、逐任务结果表（状态、完成/超时时刻、已用 CPU、执行段数、
     跨周期标记、较基线额外耗时）、逐周期额度使用条与停跑时段清单。

改任意输入后再次点击即可重跑；两组始终使用当前表格里的同一批任务。

## 仿真模型口径

- 时间单位为**整数毫秒**；单核上 1 ms CPU 工作 = 1 ms 执行。
- 周期 `[p·P, (p+1)·P)` 内两类任务合计最多消耗 `Q` ms 额度
  （对应 CFS quota/period）。额度按执行毫秒扣减；用满后本周期剩余时间
  停跑，跳到下一周期边界发放新额度；任务剩余工作量与已完成段保留。
- 调度以 1 ms 切片为记账粒度、可抢占；引擎用分块事件推进，结果与
  `tests/test_simulator.py` 中的 1ms 逐拍参考实现经 60 个随机场景比对一致。
- 策略：
  - `preview_reserve`：预览按**最早截止优先（EDF）**调度；`R` 为硬预留，
    缩图每周期最多用 `Q−R`，预留部分只给预览，预览用不完也不借给缩图
    （保守口径，便于看预留代价）。
  - `batch_first`：缩图按到达 FIFO **严格优先**，无缩图可跑时预览才按 EDF 填空。
- 预览在 `deadline_ms` 时刻仍未完成即终止于该时刻（`status=timeout`），
  已执行 CPU 照常计入周期用量；恰好在截止时刻完成算按时。
- 每组方案附带一次**同任务、同策略顺序、无限额度**的基线仿真，
  缩图完成时刻之差即限额导致的额外耗时。
- **迭代预算按输入工作量推导**（不再有固定 10 万次迭代上限）：只要方案能
  给缩图分到 CPU，有限批次就一定跑到完工，不会被安全上限提前截断；预算
  仅作防死循环兜底。硬预留占满额度这类**结构上无法完工**的场景，未完成
  缩图状态为 `capped`、`cap_reason=hard_reserve_starvation`，汇总里
  `thumb_makespan_ms / thumb_slowdown_ms` 为 `null`（页面对应显示“不可得”）。
- **长试跑分页**：某方案完整周期数超过 200 时，`POST /api/simulate` 首响
  只带首轮 200 个周期的明细（`detail.truncated=true`、`period_count` 给总数），
  汇总/任务终态/整轮对比仍是全量；其余范围用 `POST /api/simulate/detail`
  按 `profile_id + offset + limit` 拉取。周期数 ≤200 时响应结构与旧版完全
  一致（`detail.truncated=false`、`periods` 全量返回）。
- 模型不含调度开销、IO/解码、内存与网络；用于限额档位的**相对比较**，
  不替代真实压测。

## HTTP API

### `GET /api/defaults`

返回内置示例批次与两组默认方案（即页面“恢复示例”的数据）。

### `POST /api/simulate`

请求体：

```json
{
  "tasks": [
    {"id": "pv-1", "type": "preview", "name": "首页预览",
     "arrive_ms": 0, "cpu_ms": 180, "deadline_ms": 400},
    {"id": "th-1", "type": "thumb", "name": "相册批次1",
     "arrive_ms": 0, "cpu_ms": 500}
  ],
  "profiles": [
    {"id": "A", "name": "60%+预览留额", "period_ms": 1000, "quota_ms": 600,
     "policy": "preview_reserve", "reserve_ms": 240},
    {"id": "B", "name": "90%+批优先", "period_ms": 1000, "quota_ms": 900,
     "policy": "batch_first", "reserve_ms": 0}
  ]
}
```

`policy` 取 `preview_reserve` 或 `batch_first`；API 支持 1–4 组方案，
页面固定两组。响应 `runs[]` 中每个方案含：

- `tasks[]`：`status`（`done`/`timeout`/`capped`）、`cap_reason`
  （`capped` 时为 `hard_reserve_starvation` / `iteration_guard` /
  `time_guard`）、`finish_ms`、`timeout_ms`、`executed_ms`、
  `remaining_ms`、`segment_count`、`segments`（合并后的执行区间）、
  `baseline_finish_ms`；
- `throttle_intervals`：额度耗尽停跑区间 `[[start,end), ...]`；
- `periods[]`：逐周期 `used_ms / preview_used_ms / thumb_used_ms /
  throttle_ms / utilization_pct`；
- `summary`：预览/缩图达标与超时计数、`thumb_starved`、缩图 makespan 与
  基线、变慢百分比、停跑总时长等；无法完工时 makespan/变慢为 `null`；
- `detail`：`truncated`、`period_count`（总周期数）、`page_size`(200)、
  `offset/limit`；顶层 `comparison` 为两组的扁平对比指标。

### `POST /api/simulate/detail`（长试跑分页）

请求体在试跑提交内容（`tasks`/`profiles`，与该次试跑完全一致）之外附带：

```json
{ "tasks": [...], "profiles": [...],
  "profile_id": "A", "offset": 200, "limit": 200 }
```

- 单页 `limit` 必须在 `1..200`，`offset` 不能为负、不能超过总周期数，
  否则返回 400 中文错误；
- 响应为单个方案的 run：`periods[]` 是窗口内周期（最多 200 个），
  `tasks[].segments` 与 `throttle_intervals` 按窗口时间范围相交裁剪，
  `summary`/任务终态仍是全量；`detail` 另带 `has_next/has_prev/
  next_offset/prev_offset/window_start_ms/window_end_ms`。

校验失败返回 `400 {"error": "中文原因"}`。示例：

```bash
curl -s http://localhost:8000/api/defaults | curl -s -X POST \
  http://localhost:8000/api/simulate -H 'Content-Type: application/json' \
  -d @- | python3 -m json.tool | less
```

## 目录结构

```
.
├── Dockerfile              # python:3.11-slim + gunicorn，含健康检查
├── docker-compose.yml      # 一键启动，映射 8000
├── requirements.txt        # Flask 3.1.3 / gunicorn 27.0.1
├── app/
│   ├── __init__.py
│   ├── simulator.py        # 核心仿真引擎（校验 + 分块事件调度 + 基线 + 汇总）
│   ├── scenario.py         # 内置示例批次与默认 A/B 方案
│   ├── web.py              # Flask 路由：/、/api/health、/api/defaults、/api/simulate
│   ├── templates/index.html
│   └── static/{app.js,style.css}
├── tests/test_simulator.py # 27 个用例：跨周期、超时、策略、预留、长试跑完工、分页、饥饿语义、60 例随机等价、API
├── scripts/run_tests.sh
└── docs/VERIFICATION.md    # 实测结果与余项
```

## 测试

```bash
pip install -r requirements.txt
bash scripts/run_tests.sh
# 或：python3 -m unittest discover -s tests -v
```

实测 27 个用例全部通过；关键实测数字、jsdom 前端冒烟与对照实验见
[`docs/VERIFICATION.md`](docs/VERIFICATION.md)。

## 已知边界 / 余项

- 本仓库交付时所在沙箱无 Docker，Compose 未在该处实跑（入口已用同版本
  gunicorn 验证）；在有 Docker 的主机上 `docker compose up --build` 即可。
- 仿真为确定性毫秒模型，未建模真实调度/IO 开销；结论用于档位相对比较。
- 硬预留为“不借用”保守口径；如需“预留可被批任务借用、预览到达再抢占”
  等更细策略，可在引擎中扩展。
- 长试跑分页为请求内重新确定性试跑（引擎无随机数、结果严格一致），未做
  服务端会话缓存；超大周期数翻页每次约 2–3 秒，与单次试跑同量级。
- 页面固定两组方案编辑卡（API 已支持最多 4 组），暂无结果导出/存档。
