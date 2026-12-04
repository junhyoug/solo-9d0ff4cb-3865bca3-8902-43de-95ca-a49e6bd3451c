# 核对与实测记录（VERIFICATION）

日期：2026-12-04

## 1. 环境

| 项 | 本沙箱实际情况 |
| --- | --- |
| OS | Debian GNU/Linux 12 (bookworm)，内核 6.8 |
| Python | 3.11.2（用户态 venv：`/tmp/venv`，装 Flask 3.1.3、gunicorn 27.0.1，与 `requirements.txt` 一致） |
| Node | v22.23.4 + jsdom 24（用于在无浏览器环境执行真实 `app.js`） |
| Docker | **本环境没有 docker / docker compose 二进制，也没有 dockerd、root 权限与 CAP_SYS_ADMIN**，因此无法在此沙箱内实际执行 `docker compose up` |

Docker 交付物（`Dockerfile`、`docker-compose.yml`）已做静态核对：Compose YAML 用 PyYAML 解析通过；镜像启动命令 `gunicorn ... app.web:app` 已用同一版本 gunicorn 在本机实跑验证（见下）。在装有 Docker 的机器上执行 `docker compose up --build` 即可启动（见 README）。

## 2. 自动化测试：12 个用例全部通过

命令：

```bash
PYTHON=/tmp/venv/bin/python bash scripts/run_tests.sh
# 等价于：/tmp/venv/bin/python -m unittest discover -s tests -v
```

结果（实测输出）：

```
test_partial_progress_survives_period_boundary ... ok
test_single_thumb_spans_five_periods_progress_kept ... ok
test_batch_first_causes_preview_timeout_but_reserve_saves_it ... ok
test_hard_reserve_caps_batch_per_period ... ok
test_reserve_all_quota_starves_batch ... ok
test_completes_exactly_at_deadline_is_on_time ... ok
test_timeout_at_deadline_charges_used_quota ... ok
test_timeout_during_throttle_still_killed_at_deadline ... ok
test_chunk_engine_matches_tick_reference ... ok
test_default_scenario_runs_both_profiles ... ok
test_flask_endpoints ... ok
test_validation_rejects_quota_above_period ... ok
Ran 12 tests in 3.400s
OK
```

其中 `test_chunk_engine_matches_tick_reference` 用**另写的直白 1ms 逐拍参考实现**，对 60 个随机场景（随机任务数/到达/CPU/截止、随机 Q≤P、随机策略与预留）逐任务比对状态、完成/超时时刻、已用 CPU、合并后的执行段以及全部节流区间，**完全一致**。

### 2.1 跨周期续跑（要求项，已实测）

单缩图任务：`arrive=0, cpu=2500ms`，方案 `Q=600ms / P=1000ms`（60% 限额），批任务优先。

引擎实测：

- 完成时刻 **4100ms**，已执行 2500ms，剩余 0；
- 执行段（进度跨周期保留，逐段续跑）：
  `[[0,600],[1000,1600],[2000,2600],[3000,3600],[4000,4100]]`
- 额度耗尽停跑时段：
  `[[600,1000],[1600,2000],[2600,3000],[3600,4000]]`
- 逐周期记账 `used = [600,600,600,600,100]`，每周期节流 `[400,400,400,400,0]` ms。

即 2500ms 工作量按每周期 600ms 额度分到 5 个周期，前 4 个周期各跑满 600 后停等 400ms，第 5 周期跑完剩余 100ms——已算进度没有丢失。

另有 `arrive=100, cpu=700, Q=300/P=1000` 用例，实测段 `[[100,400],[1000,1300],[2000,2100]]`、完成 2100ms，验证“周期中途到达 + 部分进度跨周期”。

### 2.2 预览超时与额度照扣（要求项，已实测）

- `cpu=500, deadline=300, Q=1000/P=1000`：实测状态 `timeout`，超时时刻 **300ms**；已执行 **300ms**（截止前恰好跑满截止窗口），剩余 200ms 丢弃；执行段 `[[0,300]]`，该周期 `preview_used_ms=300`——**用掉的额度照扣**，且没有任何越过截止的执行段。
- 边界：`cpu=300, deadline=300` → 完成时刻 300ms，判为按时（完成时刻 ≤ 截止）。
- 节流中到期：`cpu=1000, deadline=1500, Q=200/P=1000`：执行段 `[[0,200],[1000,1200]]`（共扣 400ms 额度），随后节流 `[1200,2000)` 被截止时刻切成 `[1200,1500]`；任务在 **1500ms 准时超时停止**，没有傻等周期边界。
- 策略对照（同批两任务：缩图 cpu=1000/arrive0，预览 cpu=400/deadline600，Q=1000/P=1000）：
  - `batch_first`：缩图独占核到 1000ms，预览在 600ms 超时、**执行 0ms**；
  - `preview_reserve`（R=0，EDF 预览优先）：预览 `[0,400]` 完成（400 ≤ 600）。
- 硬预留：`Q=1000/P=1000, R=300`，缩图 1000ms 且 0 到达、预览 500 到达/cpu200/dl1000：实测第一周期缩图用量被严格限制在 `Q-R=700`（段 `[0,500]` 与 `[700,900]`），预览 700ms 完成，缩图跨周期于 1300ms 完成（段再加 `[1000,1300]`）。

## 3. HTTP 服务冒烟（gunicorn，与 Docker CMD 同一入口）

以 `/tmp/venv/bin/gunicorn -w 1 -b 127.0.0.1:8000 app.web:app` 启动（即 Dockerfile 的 CMD 去掉日志参数、绑定地址不同）：

- `GET /api/health` → 200 `{"status":"ok","service":"preview-cpu-trial"}`
- `GET /` → 200（6052 字节，中文页面）；`/static/app.js` → 200（30346 字节，`node --check` 语法通过）；`/static/style.css` → 200（18381 字节）
- `POST /api/simulate`（默认示例）→ 200，连续 3 次耗时 **0.0089 / 0.0048 / 0.0047 s**（远低于 gunicorn 30s 超时）
- 异常输入均返回 400 与中文错误：非法 JSON、预览缺 `deadline_ms`、`quota > period`（Flask 测试客户端亦覆盖）；未知路由 404
- gunicorn 日志无应用异常（仅有一条本沙箱 `HOME=/home/node` 不可写导致的 control socket 警告，与应用无关；容器内以 root 运行不存在该问题）

## 4. 前端真实执行冒烟（jsdom 加载页面 + 真实 API）

用 jsdom 24 加载 `http://127.0.0.1:8000/`，注入 fetch 走本机 gunicorn，执行真实 `app.js`，共 19 项检查全部 PASS、无 window/console 错误，包括：

- 首屏自动试跑，渲染 2 个方案面板、对比表 12 个指标行、每面板 12 行任务表（共 24 行）、24 条甘特行；
- 停跑斜纹带 5 段、预览截止虚线 12 条、完成/超时标记 28 个、逐周期行 15 行；
- 页面文本含“超时停止”“额度耗尽后停跑的时段”；
- 交互：点“＋ 添加缩图”→ 编辑表 13 行 → 重跑后结果表每面板 13 行（共 26）；
- 把方案 A 额度改成 1500（周期 1000）点试跑 → 显示“方案 A：单核容器每周期额度 1500 不能大于周期 1000…”；
- 方案 A 策略切到“批任务先用”→ 预留输入自动禁用。

（jsdom 不做像素级布局，视觉效果建议在浏览器中打开确认；DOM 结构与数据绑定已验证。）

## 5. 默认示例批次的实测结果（页面打开即跑）

默认批次：6 个预览（PV-1..6）+ 6 个缩图（TH-1..6），总预览 CPU 1360ms、缩图 3400ms。

### 方案 A：Q=600 / P=1000（60%），preview_reserve，R=240

- 预览按时 **3/6**，超时 3：`pv-2`（700 停，已跑 220/260）、`pv-4`（1100 停，已跑 100/320）、`pv-5`（1000 停，到达即遇额度耗尽，已跑 0）；`pv-1@180`、`pv-3@500`、`pv-6@1260` 完成。
- 缩图 6/6 完成，批量完成时刻 **10180ms**；同策略无限基线 4660ms，**额外 +5520ms（+118.5%）**。
- 额度耗尽停跑合计 **800ms / 2 段**：`[600,1000]`、`[1600,2000]`（另有预留上限造成的空转时段，不计入“额度耗尽”带，页面周期表可区分）。

### 方案 B：Q=900 / P=1000（90%），batch_first

- 预览 **0/6 按时，6 个全部在各自截止时刻超时**（严格批优先下 3400ms 缩图工作先占核，所有截止 ≤1300ms 的预览等不到 CPU）；
- 缩图 6/6 完成，批量完成 **3700ms**；同策略无限基线 3400ms，仅 **+300ms（+8.8%）**；
- 停跑 300ms / 3 段：`[900,1000]`、`[1900,2000]`、`[2900,3000]`。

这组默认值直接呈现了运维关心的权衡：**保守限额+预览预留能救下部分预览，但缩图耗时翻倍；宽松限额+批优先缩图很快，但预览全军覆没。**

## 6. 受控对照实验（同一批任务，引擎直跑）

对照 1：策略固定 `preview_reserve, R=200`，只改额度：

| 方案 | 预览超时 | 超时任务 | 缩图 makespan | 基线 | 变慢 | 停跑 |
| --- | --- | --- | --- | --- | --- | --- |
| Q=600/P=1000 | 3 | pv-2,pv-4,pv-5 | 9260 | 4660 | +4600 (+98.7%) | 800ms/2段 |
| Q=800/P=1000 | 2 | pv-4,pv-5 | 6460 | 4660 | +1800 (+38.6%) | 400ms/2段 |
| Q=1000/P=1000 | 1 | pv-4 | 5260 | 4660 | +600 (+12.9%) | 0 |

对照 2：额度固定 Q=800/P=1000，只切策略：

| 策略 | 预览超时 | 缩图 makespan（该策略基线） | 变慢 | 停跑 |
| --- | --- | --- | --- | --- |
| 预览留额 R=200 | 2（pv-4,pv-5） | 6460（基线 4660） | +1800 (+38.6%) | 400ms/2段 |
| 批任务先用 | 6（全部） | 4200（基线 3400） | +800 (+23.5%) | 800ms/4段 |

### 一个有价值的发现

即使 Q=P=1000（完全不限速、零节流）且用 EDF 预览优先，默认批次里 `pv-4` 仍会超时：截止 ≤1100ms 的 5 个预览（pv-1/2/3/4/5）CPU 需求合计 180+260+200+320+240 = **1200ms > 1100ms 窗口**，单核上物理上不可能全部按时（EDF 下最后一个 pv-4 在 1100ms 时还剩 100ms）。这说明试跑页不仅能调限额，还能暴露**任务到达/截止/工作量本身的容量缺口**——运维应同时考虑放宽截止、削减预览 CPU 量或给容器更多核。页面上把 pv-4 截止改到 1400ms、pv-5 改到 1200ms 后再跑，Q=1000 留额方案即可全部预览按时（可自行在页面验证）。

## 7. 仍未覆盖 / 余项

1. **未在本沙箱实跑 Docker Compose**（环境无 Docker 守护进程与权限）；已用同版本 gunicorn 验证同一入口与全部路由，Compose/ Dockerfile 需在带 Docker 的环境执行一次 `docker compose up --build` 做最终确认。
2. 前端未做真实浏览器像素级截图比对（用 jsdom 验证了 DOM/交互/数据；视觉样式需人工过一眼）。
3. 仿真为整数毫秒、确定性模型，不含调度开销、IO/解码、内存带宽与 cgroup 周期对齐误差；真实容器结果通常略差，定位是限额档位的相对试跑而非精确性能预测。
4. 预留口径采用“硬预留不借用”（预留部分预览用不完也不给缩图）；若后续想模拟“预留可被批任务借用、预览到达再抢占”的弹性口径，可在 `app/simulator.py` 增加策略分支与对应测试。
5. 页面目前固定两组方案编辑卡（API 支持 1–4 组）；未做结果导出/多场景保存，如需要可加 JSON 导出与历史记录。
