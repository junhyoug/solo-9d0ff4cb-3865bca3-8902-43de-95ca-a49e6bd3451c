# 核对与实测记录（VERIFICATION）

日期：2026-12-04（修复“试跑提前截断”并新增长试跑分页、硬预留不可完工语义）

## 0. 本次修复的问题与结论

**问题复现**：6 个缩图任务同时在 0ms 到达、各需 20000 CPU ms，两组方案
额度都等于周期（Q=P，即不限速），周期分别为 1ms 与 1000ms。修复前
P=1000 组 6/6 完工，而 P=1 组只报完成 5 个——第 6 个在仿真时间 100000ms
处被引擎里写死的 `MAX_LOOP_ITERATIONS=100_000` 安全上限标记为 capped。

**根因**：固定 10 万次迭代上限与输入规模无关。P=1 下每 1ms 就是一个周期，
120000ms 的总工作量需要 120001 次主循环迭代，合法的有限批次被提前截断。

**修复结论（实测）**：同一场景修复后两组方案均 **6/6 完工、批量完成时刻
均为 120000ms、无停跑**；P=1 组实际迭代 120001 次，落在按工作量推导的
迭代预算 721120 之内。

## 1. 环境

| 项 | 本沙箱实际情况 |
| --- | --- |
| OS | Debian GNU/Linux 12 (bookworm)，内核 6.8 |
| Python | 3.11.2（用户态安装于 `/tmp/pyuser`：Flask 3.1.3、gunicorn 27.0.1，与 `requirements.txt` 一致） |
| Node | v22.23.4 + jsdom 24（装于 `/tmp/jsdom-test`，用于无浏览器执行真实 `app.js`） |
| Docker | **无 docker / docker compose 二进制、无 dockerd 与 root 权限**，无法在此沙箱实跑 `docker compose up`；Compose YAML 已用 PyYAML 静态解析，Dockerfile 入口用同版本 gunicorn 本机实跑验证 |

## 2. 自动化测试：27 个用例全部通过

命令：`PYTHONUSERBASE=/tmp/pyuser python3 -m unittest discover -s tests -v`
结果：`Ran 27 tests in 23.8s — OK`。

相对修复前 12 个用例，新增 15 个，分布在四个新测试类与扩展用例中：

- `LongRunCompletionTests`（5 个）：题目场景 P=1/P=1000 均 6/6 完工且终态
  一致；迭代预算覆盖输入上限；极端重节流（Q=1/P=60000、仿真约 12 亿 ms）
  仍跑到完工；人为把预算压到 1 时兜底原因是 `iteration_guard`。
- `DetailPagingTests`（7 个）：首响分页但汇总/终态全量；翻页完整覆盖且
  与全量跑逐字段一致；执行段按时间窗口裁剪；停跑段按时间（非下标）过滤；
  大场景（12 万周期）抽样核对；小场景响应结构不变；分页参数校验。
- `HardReserveStarvationTests`（2 个）：硬预留占满额度时缩图
  `cap_reason=hard_reserve_starvation`、executed=0，makespan/变慢为
  `None`（不可得），无限制基线仍给出参考完工时刻。
- `ScenarioApiTests` 新增 `test_flask_detail_pagination_and_starvation`：
  覆盖 `/api/simulate/detail` 的 200 周期上限、翻页、400 校验、内部键不外泄。
- 随机等价测试的周期抽样加入 **1ms、2ms**（本次 bug 的触发粒度），
  60 个随机场景与 1ms 逐拍参考实现仍逐任务、逐段、逐停跑区间完全一致。

## 3. 修复内容（引擎 / 接口 / 页面）

### 3.1 引擎 `app/simulator.py`

1. **删除固定 10 万次迭代上限**，改为 `iteration_budget(total_cpu, n)`
   按输入工作量推导，预算 `5W + 20N + 2·MAX_TIME_MS + 1000`，文档字符串
   给出五类迭代的可证明上界（执行块 ≤W、停跑跳 ≤W+N、等待跳 ≤2N、预留
   空转 ≤2N+MAX_TIME_MS、截止处理 ≤N）。绝对时间兜底从 1e9 提高到 1e12
   （合法输入最大可能完工时间约 4.8×10^10ms），并区分三种截断原因：
   `hard_reserve_starvation` / `iteration_guard` / `time_guard`。
2. **周期记账紧凑化**：`quota_used/thumb_used` 由“每周期一个字典”改为
   整数数组（下标即周期号），12 万周期的内存占用从约 20MB 字典降到
   约 2MB 数组；节流毫秒数由嵌套 O(周期×停跑段) 扫描改为线性归并。
3. **硬预留饥饿语义**：`reserve==quota` 的永久饥饿快路保留，但未完成
   缩图明确标记 `cap_reason=hard_reserve_starvation`；汇总新增
   `thumb_starved`，且只要有缩图不可完工，`thumb_makespan_ms` 与
   `thumb_slowdown_ms/pct` 一律为 `None`（前端显示“不可得”），
   无限制基线完工时刻照常返回作对照。
4. **窗口化出参**：新增 `DETAIL_PAGE_SIZE=200`、`_period_window`、
   `_clip_segments`、`_throttle_window`（停跑段/执行段按时间窗口相交
   裁剪，因为它们与周期没有一一对应关系）。引擎每组方案只跑一遍，
   窗口切片复用同一份紧凑记账，不重跑引擎。

### 3.2 HTTP 接口 `app/web.py`

- `POST /api/simulate`：任何方案完整周期数 >200 时，该方案首响只带首轮
  200 周期明细（`detail.truncated=true`、`period_count` 给总数）；
  整轮 `comparison`、任务终态、汇总始终全量。周期数 ≤200 时响应结构与
  旧版完全兼容（全量 `periods`、完整 `segments`）。
- 新增 `POST /api/simulate/detail`：请求体 = 该次试跑的 tasks/profiles +
  `profile_id/offset/limit`；`limit` 限 1..200，非法 offset/limit/未知
  profile_id 一律 400 中文错误；返回窗口内周期、时间裁剪后的停跑段与
  执行段，以及 `has_next/has_prev/next_offset/prev_offset`。
- 内部紧凑数据（`_period_rows/_task_rows`）由 `strip_internal` 在
  jsonify 前统一剥离，测试确认不外泄。

### 3.3 页面 `app/static/app.js` + `style.css`

- 长试跑先展示**整轮对照**（结论卡 + 对比表，全量汇总），方案面板内
  甘特图、逐周期额度、停跑明细按窗口展示，顶部新增分页器
  （«最前 / ‹上一页 / 下一页› / 最后»，显示“第 x / 600 页”），
  每页最多 200 周期；翻页复用 `state.lastPayload`（最近一次成功试跑的
  归一化提交内容），不换任务与方案。
- 甘特图在长试跑下按窗口时间范围缩放坐标，窗口外的完成/截止标记不绘制，
  并显示“长试跑：甘特图只展示当前窗口 …ms”提示。
- 硬预留饥饿：任务状态徽章“⛔ 无法完工（硬预留占满额度）”、结论卡与
  对比表的完工时刻/额外耗时显示“不可得”、面板内黄色警告条说明原因。

## 4. 题目场景的实测数字

通过真实 gunicorn（`gunicorn -w 1 -b 127.0.0.1:8000 app.web:app`，
与 Dockerfile CMD 同一入口）实测：

| 指标 | 方案 A：P=Q=1（120000 周期） | 方案 B：P=Q=1000（120 周期） |
| --- | --- | --- |
| 修复前 | **5/6 完工**，第 6 个 capped（10 万迭代上限） | 6/6 完工 |
| 修复后 | **6/6 完工**，makespan 120000ms | **6/6 完工**，makespan 120000ms |
| 主循环迭代 | 120001（预算 721120，未触顶） | 121 |
| 首响携带周期 | 200（`truncated=true`，总 120000） | 120（全量，`truncated=false`） |
| 停跑段 | 0（Q=P 不限速） | 0 |

- 长试跑首响整体（两组方案）**61.1 KiB、约 2.5s**；单个分页响应
  **32.7 KiB、约 2.5s**（引擎请求内确定性重跑，与单次试跑同量级）；
  默认示例场景 **16.8 KiB、5ms**。进程峰值 RSS 约 92 MiB。
- 分页实测：offset=200 返回周期 #200–#399、`next_offset=400`；
  offset=119800 末页 200 行、`has_next=false`；窗口 [119800,120000) 内
  th-6 执行段裁剪为 `[119800,120000]`。
- “切换范围仍用该次试跑提交的任务和方案”：把提交任务从 6 个缩图减为
  5 个再请求同一分页，总周期数随之变为 100000，证明服务端按请求体里的
  tasks/profiles 重算，不依赖任何服务端会话。

## 5. 硬预留占满额度的实测

场景：预览（cpu=800、截止 500）+ 缩图（cpu=500），Q=100/P=100、
`preview_reserve`、`reserve=100`（预留=全部额度）。

- 预览在 500ms 超时（已执行 500ms 照扣额度）；预览终态后缩图被标记
  `capped / hard_reserve_starvation`，`executed_ms=0`；
- 汇总 `thumb_starved=true`、`thumb_makespan_ms=null`、
  `thumb_slowdown_ms=null`；顶层 `comparison` 同步为 null；
- 缩图的无限制基线完工时刻（1000ms）仍返回，页面在“不可得”旁保留对照；
- 前端 jsdom 冒烟确认：结论卡/对比表出现“不可得”、任务表出现
  “无法完工”、面板出现黄色警告条。

## 6. 前端真实执行冒烟（jsdom 24 + 真实 gunicorn）

脚本 `/tmp/jsdom-test/smoke.js` 加载 `http://127.0.0.1:8000/` 并执行真实
`app.js`，**25 项检查全部 PASS、无 window/console 错误**，覆盖：

- 默认场景：2 个方案面板、无分页器、对比表 12 行；
- 题目长试跑：方案 A 出现分页器且显示总周期 120,000、首窗 200 个周期行、
  甘特窗口提示、汇总 6/6；方案 B（120 周期）无分页器；
- 分页交互：点“下一页”周期从 #0 跳到 #200、页码“第 2 / 600 页”；
  “上一页”回到 #0；“最后”到 #119800 且下一页按钮禁用；
- 硬预留场景：结论卡“不可得”+“硬预留占满额度”、任务表“无法完工”、
  警告条出现。

（jsdom 不做像素级布局，视觉效果建议在浏览器中过一眼；DOM 结构、
数据绑定与交互均已验证。）

## 7. HTTP 服务冒烟

- `GET /api/health` → 200；`GET /` → 200（中文页面）；
  `/static/app.js` → 200（39446 字节，`node --check` 通过）；
  `/static/style.css` → 200（19540 字节）；
- 分页接口 4 类坏参数（limit=201、offset=-1、未知 profile_id、
  offset 超界）均返回 400 与对应中文错误；
- gunicorn 日志无应用异常（仅一条 HOME 不可写导致的 control socket
  警告，与应用无关，容器内以 root 运行不存在该问题）。

## 8. 仍未覆盖 / 余项

1. **未在本沙箱实跑 Docker Compose**（无 Docker 守护进程与权限）；
   Compose YAML 已静态解析、Dockerfile 的 gunicorn 入口已用同版本依赖
   本机实跑验证，需在带 Docker 的环境执行 `docker compose up --build`
   做最终确认。
2. 前端未做真实浏览器像素级截图（jsdom 验证 DOM/交互/数据，视觉需人工过一眼）。
3. 长试跑分页为请求内重新确定性试跑（引擎无随机数、结果严格一致），
   未做服务端会话缓存；超大周期数翻页每次约 2–3 秒，与单次试跑同量级；
   若后续要支持更极端输入，可加按提交指纹的结果缓存。
4. 仿真仍是整数毫秒确定性模型，不含调度开销、IO/解码、内存带宽与 cgroup
   周期对齐误差；定位是限额档位的相对试跑而非精确性能预测。
5. 硬预留仍为“不借用”保守口径；弹性预留（可被批任务借用、预览到达再
   抢占）可在引擎中扩展策略分支。
