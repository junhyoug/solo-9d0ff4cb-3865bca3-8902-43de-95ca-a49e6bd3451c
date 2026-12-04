/* 图片站 CPU 限额试跑台 —— 前端交互与时间线渲染（原生 JS，无外部依赖）。 */
"use strict";

const POLICY_LABEL = {
  preview_reserve: "预览留额（EDF + 硬预留）",
  batch_first: "批任务先用（缩图 FIFO 优先）",
};
const TYPE_LABEL = { preview: "在线预览", thumb: "批量缩图" };
// 与后端 app.simulator.DETAIL_PAGE_SIZE 保持一致：长试跑单页最多 200 个周期。
const DETAIL_PAGE_SIZE = 200;

const state = {
  tasks: [],
  profiles: [],
  result: null,
  // 最近一次成功试跑的归一化提交载荷；长试跑分页必须复用同一份任务与方案。
  lastPayload: null,
  // 长试跑分页状态：profile_id -> { offset, limit, loading, run(窗口结果) }
  detailPages: new Map(),
  seq: 0,
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function isLongRun(run) {
  return Boolean(run && run.detail && run.detail.truncated);
}

function pageState(run) {
  const key = run.profile.id;
  if (!state.detailPages.has(key)) {
    state.detailPages.set(key, {
      offset: run.detail.offset || 0,
      limit: run.detail.page_size || DETAIL_PAGE_SIZE,
      loading: false,
      run, // 首响即第一页（窗口 0..200）
    });
  }
  return state.detailPages.get(key);
}

function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function fmtMs(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return `${Number(v).toLocaleString("zh-CN")} ms`;
}

function fmtNum(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return Number(v).toLocaleString("zh-CN");
}

function nextId(prefix) {
  state.seq += 1;
  return `${prefix}-${Date.now().toString(36)}-${state.seq}`;
}

/* ---------------------------------------------------------------------------
 * 编辑器渲染
 * ------------------------------------------------------------------------- */

function renderTaskRows() {
  const tbody = $("#task-rows");
  tbody.innerHTML = state.tasks.map((t, i) => {
    const isPreview = t.type === "preview";
    const dlDisabled = isPreview ? "" : "disabled";
    const dlValue = t.deadline_ms ?? "";
    return `
      <tr data-i="${i}">
        <td>
          <select data-f="type" aria-label="任务类型">
            <option value="preview"${isPreview ? " selected" : ""}>预览</option>
            <option value="thumb"${!isPreview ? " selected" : ""}>缩图</option>
          </select>
        </td>
        <td><input type="text" data-f="name" value="${esc(t.name)}" maxlength="40" aria-label="任务名称"></td>
        <td><input type="number" min="0" max="60000" step="1" data-f="arrive_ms" value="${esc(t.arrive_ms)}" aria-label="到达时刻"></td>
        <td><input type="number" min="1" max="20000" step="1" data-f="cpu_ms" value="${esc(t.cpu_ms)}" aria-label="所需 CPU 毫秒"></td>
        <td><input type="number" min="0" max="60000" step="1" data-f="deadline_ms" value="${esc(dlValue)}" ${dlDisabled} aria-label="预览截止时刻"></td>
        <td class="col-op"><button type="button" class="row-del" data-act="del-task" title="删除该任务" aria-label="删除任务">✕</button></td>
      </tr>`;
  }).join("");
}

function renderProfileEditors() {
  const wrap = $("#profile-editors");
  wrap.innerHTML = state.profiles.map((p, i) => {
    const letter = i === 0 ? "A" : i === 1 ? "B" : String(i + 1);
    const toneClass = i === 0 ? "picked-a" : i === 1 ? "picked-b" : "";
    const reserveDisabled = p.policy === "batch_first" ? " disabled" : "";
    const reserveWrapClass = p.policy === "batch_first" ? "pe-reserve-wrap disabled" : "pe-reserve-wrap";
    const ratio = p.period_ms > 0 ? Math.round((p.quota_ms / p.period_ms) * 1000) / 10 : 0;
    return `
      <div class="profile-editor ${toneClass}" data-pi="${i}">
        <div class="pe-title">
          <span class="pe-letter ${i === 0 ? "a" : "b"}">${letter}</span>
          <input class="pe-name" type="text" data-pf="name" value="${esc(p.name)}" maxlength="40" aria-label="方案名称">
        </div>
        <div class="pe-grid">
          <div class="pe-field">
            <label>周期 period（ms）</label>
            <input type="number" min="1" max="60000" step="1" data-pf="period_ms" value="${esc(p.period_ms)}">
          </div>
          <div class="pe-field">
            <label>每周期额度 quota（CPU ms）</label>
            <input type="number" min="1" max="60000" step="1" data-pf="quota_ms" value="${esc(p.quota_ms)}">
            <div class="pe-ratio" data-ratio>≈ 单核 ${ratio}% 限额</div>
          </div>
          <div class="pe-field full">
            <label>调度策略</label>
            <select data-pf="policy">
              <option value="preview_reserve"${p.policy === "preview_reserve" ? " selected" : ""}>给预览留额度（预览 EDF 优先 + 硬预留）</option>
              <option value="batch_first"${p.policy === "batch_first" ? " selected" : ""}>让批任务先用（缩图 FIFO 严格优先）</option>
            </select>
          </div>
          <div class="pe-field full ${reserveWrapClass}" data-reserve-wrap>
            <label>预览硬预留 reserve（ms / 周期，仅“留额度”策略生效）</label>
            <input type="number" min="0" max="${esc(p.quota_ms)}" step="1" data-pf="reserve_ms" value="${esc(p.reserve_ms)}"${reserveDisabled}>
          </div>
        </div>
      </div>`;
  }).join("");
}

function setFormError(message) {
  const box = $("#form-error");
  if (!message) {
    box.hidden = true;
    box.textContent = "";
    return;
  }
  box.hidden = false;
  box.textContent = message;
}

/* ---------------------------------------------------------------------------
 * 收集与校验
 * ------------------------------------------------------------------------- */

function parseNonNegInt(raw, label, { min = 0, max = 1e9, required = true } = {}) {
  if (raw === null || raw === undefined || String(raw).trim() === "") {
    if (required) throw new Error(`${label} 不能为空`);
    return null;
  }
  const n = Number(raw);
  if (!Number.isInteger(n)) throw new Error(`${label} 必须是整数毫秒（当前：${raw}）`);
  if (n < min) throw new Error(`${label} 不能小于 ${min}`);
  if (n > max) throw new Error(`${label} 不能大于 ${max}`);
  return n;
}

function collectScenario() {
  const tasks = state.tasks.map((t, i) => {
    const label = `第 ${i + 1} 个任务（${t.name || t.id}）`;
    const arrive_ms = parseNonNegInt(t.arrive_ms, `${label} 的到达时刻`, { max: 60000 });
    const cpu_ms = parseNonNegInt(t.cpu_ms, `${label} 的所需 CPU 毫秒`, { min: 1, max: 20000 });
    const task = {
      id: t.id || nextId("task"),
      type: t.type,
      name: (t.name || "").trim() || (t.type === "preview" ? `预览 ${i + 1}` : `缩图 ${i + 1}`),
      arrive_ms,
      cpu_ms,
    };
    if (t.type === "preview") {
      task.deadline_ms = parseNonNegInt(t.deadline_ms, `${label} 的截止时刻`, { max: 60000 });
    }
    return task;
  });

  const profiles = state.profiles.map((p, i) => {
    const letter = i === 0 ? "A" : i === 1 ? "B" : String(i + 1);
    const period_ms = parseNonNegInt(p.period_ms, `方案 ${letter} 的周期`, { min: 1, max: 60000 });
    const quota_ms = parseNonNegInt(p.quota_ms, `方案 ${letter} 的额度`, { min: 1, max: 60000 });
    if (quota_ms > period_ms) {
      throw new Error(`方案 ${letter}：单核容器每周期额度 ${quota_ms} 不能大于周期 ${period_ms}（例如 800/1000 = 80%）`);
    }
    const policy = p.policy;
    let reserve_ms = 0;
    if (policy === "preview_reserve") {
      reserve_ms = parseNonNegInt(p.reserve_ms, `方案 ${letter} 的预览预留`, { max: quota_ms });
      if (reserve_ms > quota_ms) throw new Error(`方案 ${letter} 的预留不能超过每周期额度`);
    }
    return {
      id: p.id || `profile-${letter}`,
      name: (p.name || "").trim() || `方案 ${letter}`,
      period_ms, quota_ms, policy, reserve_ms,
    };
  });

  if (!tasks.length) throw new Error("请至少添加一个任务");
  return { tasks, profiles };
}

/* ---------------------------------------------------------------------------
 * 调用 API
 * ------------------------------------------------------------------------- */

async function runSimulation({ scroll = true } = {}) {
  setFormError("");
  let payload;
  try {
    payload = collectScenario();
  } catch (err) {
    setFormError(err.message);
    $("#run-status").textContent = "输入有误，未试跑";
    return;
  }

  const btn = $("#run-btn");
  const status = $("#run-status");
  btn.disabled = true;
  status.classList.add("busy");
  status.innerHTML = '<span class="spinner"></span>正在按毫秒级模型试跑两组方案…';

  try {
    const resp = await fetch("/api/simulate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.error || `服务返回 ${resp.status}`);
    }
    state.lastPayload = payload;
    state.result = data;
    renderResults(data);
    status.classList.remove("busy");
    status.textContent = `试跑完成：${data.runs.length} 组方案，${data.tasks.length} 个任务`;
    if (scroll) {
      $("#summary-card").scrollIntoView({ behavior: "smooth", block: "start" });
    }
  } catch (err) {
    setFormError(String(err.message || err));
    status.classList.remove("busy");
    status.textContent = "试跑失败";
  } finally {
    btn.disabled = false;
  }
}

/* ---------------------------------------------------------------------------
 * 结果渲染
 * ------------------------------------------------------------------------- */

function niceTicks(end, targetCount = 7) {
  if (end <= 0) return [0];
  const rawStep = end / targetCount;
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / mag;
  let step;
  if (norm < 1.5) step = 1 * mag;
  else if (norm < 3.5) step = 2 * mag;
  else if (norm < 7.5) step = 5 * mag;
  else step = 10 * mag;
  const ticks = [];
  for (let v = 0; v <= end + 1e-9; v += step) ticks.push(Math.round(v));
  return ticks;
}

function computeChartEnd(data) {
  let end = 100;
  for (const run of data.runs) {
    for (const t of run.tasks) {
      end = Math.max(end, t.finish_ms || 0, t.timeout_ms || 0, t.deadline_ms || 0);
    }
    for (const [, e] of run.throttle_intervals) end = Math.max(end, e);
    for (const p of run.periods) end = Math.max(end, p.end_ms);
  }
  return Math.ceil(end * 1.04 / 10) * 10;
}

function policyText(p) {
  let text = POLICY_LABEL[p.policy] || p.policy;
  if (p.policy === "preview_reserve" && p.reserve_ms > 0) {
    text += `，预留 ${p.reserve_ms}ms/周期`;
  }
  return text;
}

function renderVerdicts(data) {
  $("#verdict-grid").innerHTML = data.runs.map((run, i) => {
    const p = run.profile;
    const s = run.summary;
    const letter = p.id === "A" ? "A" : p.id === "B" ? "B" : String(i + 1);
    const cls = i === 1 ? "plan-b" : "";
    let headline;
    if (s.preview_capped > 0) {
      headline = `<span class="v-bad">${s.preview_capped} 个预览在模拟上限内未完成</span>`;
    } else if (s.preview_timeout > 0) {
      const names = run.tasks
        .filter((t) => t.type === "preview" && t.status === "timeout")
        .map((t) => esc(t.name)).join("、");
      headline = `<span class="v-bad">${s.preview_timeout} 个预览超时被停</span><span class="muted">（${names}）</span>`;
    } else {
      headline = `<span class="v-good">全部 ${s.preview_total} 个预览按时完成</span>`;
    }
    let slowText;
    if (s.thumb_starved) {
      slowText = `<span class="v-bad">不可得</span><span class="muted">（硬预留占满额度，缩图无法完工）</span>`;
    } else if (s.thumb_slowdown_ms === null) {
      slowText = "—";
    } else {
      slowText = `<span class="v-warn">+${fmtNum(s.thumb_slowdown_ms)} ms（+${s.thumb_slowdown_pct}%）</span>`;
    }
    const makespanText = s.thumb_makespan_ms === null
      ? `<span class="v-bad">不可得</span>`
      : fmtMs(s.thumb_makespan_ms);
    return `
      <div class="verdict ${cls}">
        <h3><span class="pe-letter ${i === 0 ? "a" : "b"}" style="width:24px;height:24px;border-radius:7px;font-size:13px">${letter}</span>${esc(p.name)}</h3>
        <div class="v-params">Q=${p.quota_ms}ms / P=${p.period_ms}ms · 单核 ${(100 * p.quota_ms / p.period_ms).toFixed(1)}% · ${esc(policyText(p))}</div>
        <div class="v-lines">
          <div class="v-line"><span class="v-k">预览：</span>${headline}</div>
          <div class="v-line"><span class="v-k">缩图完成：</span><span class="v-v">${s.thumb_done}/${s.thumb_total}</span>
            <span class="v-k">最晚 ${makespanText}，无限制基线 ${fmtMs(s.baseline_thumb_makespan_ms)}</span></div>
          <div class="v-line"><span class="v-k">额度拖慢缩图：</span>${slowText}</div>
          <div class="v-line"><span class="v-k">额度耗尽停跑：</span><span class="v-v ${s.throttled_ms > 0 ? "v-bad" : "v-good"}">${fmtMs(s.throttled_ms)}</span><span class="muted">（${s.throttle_interval_count} 段）</span></div>
        </div>
      </div>`;
  }).join("");
}

function renderCompareTable(data) {
  const head = $("#compare-head");
  head.innerHTML = `<th>指标</th>` + data.runs.map((run, i) => {
    const letter = run.profile.id === "A" ? "A" : run.profile.id === "B" ? "B" : String(i + 1);
    return `<th class="num">方案 ${letter}：${esc(run.profile.name)}</th>`;
  }).join("");

  const rows = [
    {
      label: "限额档位（额度/周期）",
      cells: (r) => `${fmtNum(r.profile.quota_ms)} / ${fmtNum(r.profile.period_ms)} ms`,
    },
    {
      label: "等效单核 CPU 上限",
      cells: (r) => `${(100 * r.profile.quota_ms / r.profile.period_ms).toFixed(1)}%`,
    },
    {
      label: "调度策略",
      cells: (r) => esc(policyText(r.profile)),
      align: "left",
    },
    {
      label: "预览按时完成",
      cells: (r) => {
        const s = r.summary;
        const cls = s.preview_timeout + s.preview_capped === 0 ? "pill-ok" : "pill-bad";
        return `<span class="pill ${cls}">${s.preview_done}/${s.preview_total}</span>`;
      },
    },
    {
      label: "预览超时 / 模拟截断",
      cells: (r) => {
        const s = r.summary;
        const n = s.preview_timeout + s.preview_capped;
        return n === 0 ? `<span class="pill pill-ok">0</span>` : `<span class="pill pill-bad">${n}（超时 ${s.preview_timeout} / 截断 ${s.preview_capped}）</span>`;
      },
    },
    {
      label: "预览最晚解除时刻",
      cells: (r) => fmtMs(r.summary.preview_last_resolve_ms),
    },
    {
      label: "缩图完成数",
      cells: (r) => `<span class="pill ${r.summary.thumb_done === r.summary.thumb_total ? "pill-ok" : "pill-warn"}">${r.summary.thumb_done}/${r.summary.thumb_total}</span>`,
    },
    {
      label: "缩图批量完成时刻",
      cells: (r) => r.summary.thumb_makespan_ms === null
        ? '<span class="pill pill-bad">不可得</span>'
        : fmtMs(r.summary.thumb_makespan_ms),
    },
    {
      label: "无额度限制基线完成",
      cells: (r) => fmtMs(r.summary.baseline_thumb_makespan_ms),
      muted: true,
    },
    {
      label: "额度导致的缩图额外耗时",
      cells: (r) => {
        const s = r.summary;
        if (s.thumb_starved) {
          return '<span class="pill pill-bad">不可得（无法完工）</span>';
        }
        if (s.thumb_slowdown_ms === null) return "—";
        return `<span class="${s.thumb_slowdown_ms > 0 ? "delta-extra" : ""}">+${fmtNum(s.thumb_slowdown_ms)} ms（+${s.thumb_slowdown_pct}%）</span>`;
      },
    },
    {
      label: "额度耗尽停跑总时长",
      cells: (r) => {
        const s = r.summary;
        return s.throttled_ms > 0
          ? `<span class="delta-late">${fmtMs(s.throttled_ms)}</span>（${s.throttle_interval_count} 段）`
          : `<span class="muted">0</span>`;
      },
    },
    {
      label: "实际执行 CPU 合计",
      cells: (r) => fmtMs(r.summary.total_executed_ms),
      muted: true,
    },
  ];

  $("#compare-body").innerHTML = rows.map((row) => {
    const tds = data.runs.map((r) => {
      const value = row.cells(r);
      return `<td class="num"${row.align === "left" ? ' style="text-align:left"' : ""}>${value}</td>`;
    }).join("");
    return `<tr><td class="metric-name">${row.label}</td>${tds}</tr>`;
  }).join("");
}

function chartViewport(run) {
  // 常规试跑：视口覆盖整个仿真；长试跑：视口=当前明细窗口的时间范围。
  if (isLongRun(run) && run.detail.window_start_ms !== undefined
      && run.detail.window_end_ms !== undefined) {
    return {
      start: run.detail.window_start_ms,
      end: run.detail.window_end_ms,
      windowed: true,
    };
  }
  return { start: 0, end: computeChartEnd({ runs: [run] }), windowed: false };
}

function renderGantt(run) {
  const p = run.profile;
  const P = p.period_ms;
  const vp = chartViewport(run);
  const span = Math.max(1, vp.end - vp.start);
  const pct = (t) => `${((t - vp.start) / span) * 100}%`;
  const widthPct = (s, e) => Math.max(((e - s) / span) * 100, 0.35);
  const inView = (t) => t >= vp.start && t <= vp.end;

  const ticks = niceTicks(span).map((v) => vp.start + v);
  const axisTicks = ticks.map((v) =>
    `<span class="axis-tick" style="left:${pct(v)}">${fmtNum(v)}</span>`).join("");

  const boundaryLines = [];
  const firstBoundary = Math.ceil(vp.start / P) * P;
  for (let b = firstBoundary; b < vp.end; b += P) {
    boundaryLines.push(`<div class="track-gridline" style="left:${pct(b)}"></div>`);
  }

  const stripPeriods = run.periods.map((per) =>
    `<div class="strip-period" style="left:${pct(per.start_ms)};width:${widthPct(per.start_ms, per.end_ms)}"></div>`).join("");
  const stripThrottles = run.throttle_intervals.map(([s, e]) =>
    `<div class="strip-throttle" style="left:${pct(s)};width:${widthPct(s, e)}" title="额度耗尽停跑 ${s}–${e} ms（${e - s} ms）"></div>`).join("");

  // 甘特图在长试跑分页后用窗口任务（段已裁剪到当前时间窗口）；
  // 任务表始终用全量 run.tasks，已用 CPU/段数不随翻页变化。
  const ganttTasks = vp.windowed && Array.isArray(run.window_tasks) && run.window_tasks.length
    ? run.window_tasks
    : run.tasks;
  const rowsHtml = ganttTasks.map((t) => {
    const throttleBands = run.throttle_intervals.map(([s, e]) =>
      `<div class="track-throttle" style="left:${pct(s)};width:${widthPct(s, e)}" title="额度耗尽停跑 ${s}–${e} ms"></div>`).join("");

    const deadlineLine = (t.type === "preview" && t.deadline_ms !== null && inView(t.deadline_ms))
      ? `<div class="track-deadline" style="left:${pct(t.deadline_ms)}" title="截止时刻 ${t.deadline_ms} ms"></div>`
      : "";

    // 长试跑下 segments 已由后端裁剪到窗口内；常规试跑为全量段。
    const bars = t.segments.map(([s, e]) =>
      `<div class="seg-bar ${t.type}" style="left:${pct(s)};width:${widthPct(s, e)}"
         title="${esc(t.name)}｜执行 ${s}–${e} ms（${e - s} ms CPU）"></div>`).join("");

    let marker = "";
    if (t.status === "done" && t.finish_ms !== null && inView(t.finish_ms)) {
      marker = `<span class="seg-marker done" style="left:${pct(t.finish_ms)}" title="完成时刻 ${t.finish_ms} ms">✓</span>`;
    } else if (t.status === "timeout" && t.timeout_ms !== null && inView(t.timeout_ms)) {
      marker = `<span class="seg-marker timeout" style="left:${pct(t.timeout_ms)}" title="${esc(t.name)} 于截止时刻 ${t.timeout_ms} ms 超时停止">◆</span>`;
    } else if (t.status === "capped" && !vp.windowed) {
      const starved = t.cap_reason === "hard_reserve_starvation";
      const reason = starved ? "硬预留占满额度，缩图无法完工" : "超出模拟安全预算，模拟截断";
      const at = starved ? vp.end : (t.finish_ms ?? vp.end);
      marker = `<span class="seg-marker ${starved ? "starved" : "timeout"}" style="left:${pct(at)}" title="${reason}">${starved ? "⛔" : "?"}</span>`;
    }

    const dlText = t.type === "preview" ? ` · 截止 ${fmtNum(t.deadline_ms)}` : "";
    const totalSegs = t.segment_count ?? t.segments.length;
    return `
      <div class="gantt-row">
        <div class="gantt-label">
          <div class="gl-name">
            <span class="row-type-tag tag-${t.type}">${t.type === "preview" ? "预览" : "缩图"}</span>${esc(t.name)}
          </div>
          <div class="gl-meta">${esc(t.id)} · 到达 ${fmtNum(t.arrive_ms)} · CPU ${fmtNum(t.cpu_ms)}${dlText}${vp.windowed ? ` · 共 ${fmtNum(totalSegs)} 段` : ""}</div>
        </div>
        <div class="gantt-track">
          ${boundaryLines.join("")}
          ${throttleBands}
          ${deadlineLine}
          ${bars}
          ${marker}
        </div>
      </div>`;
  }).join("");

  const viewNote = vp.windowed
    ? `<div class="alert alert-info gantt-view-note">长试跑：甘特图只展示当前窗口 <b>${fmtNum(vp.start)}–${fmtNum(vp.end)} ms</b>（周期 #${run.periods[0]?.index ?? 0} 起 ${run.periods.length} 个）；用下方分页切换范围，任务终态与汇总始终是全量。</div>`
    : "";

  return `
    <div class="gantt">
      ${viewNote}
      <div class="gantt-scroll">
        <div class="gantt-inner">
          <div class="gantt-axis-row">
            <div class="gantt-axis-label">仿真时间轴（ms）</div>
            <div class="gantt-axis">${axisTicks}</div>
          </div>
          <div class="gantt-strip-row">
            <div class="gantt-strip-label">额度耗尽停跑带</div>
            <div class="gantt-strip">${stripPeriods}${stripThrottles}</div>
          </div>
          <div class="strip-legend">
            <span><span class="legend-swatch legend-hatch"></span>额度用满后的停跑时段</span>
            <span><span style="display:inline-block;width:0;border-left:2px dashed var(--timeout);height:12px;vertical-align:-2px;margin-right:5px"></span>预览截止时刻</span>
            <span><span class="legend-swatch" style="background:var(--preview)"></span>预览执行段</span>
            <span><span class="legend-swatch" style="background:var(--thumb)"></span>缩图执行段</span>
            <span><span class="seg-marker done" style="position:static;transform:none">✓</span> 完成</span>
            <span><span class="seg-marker timeout" style="position:static;transform:none">◆</span> 超时停止</span>
          </div>
          <div class="gantt-rows">${rowsHtml}</div>
        </div>
      </div>
    </div>`;
}

function statusBadge(t) {
  if (t.status === "done") return `<span class="status-badge status-done">✓ 完成</span>`;
  if (t.status === "timeout") return `<span class="status-badge status-timeout">◆ 超时停止</span>`;
  if (t.cap_reason === "hard_reserve_starvation") {
    return `<span class="status-badge status-starved" title="硬预留占满每周期全部额度，缩图在任何周期都分不到 CPU">⛔ 无法完工（硬预留占满额度）</span>`;
  }
  return `<span class="status-badge status-capped" title="超出仿真安全预算仍未完成">? 模拟截断</span>`;
}

function outcomeCell(t) {
  if (t.status === "done") {
    const f = t.finish_ms;
    let delta = "";
    if (t.type === "preview" && t.deadline_ms !== null) {
      const d = f - t.deadline_ms;
      if (d <= 0) delta = `<div class="delta-early">较截止提前 ${fmtNum(-d)} ms</div>`;
      else delta = `<div class="delta-late">晚于截止 ${fmtNum(d)} ms</div>`;
    }
    return `<td class="num">${fmtMs(f)}${delta}</td>`;
  }
  if (t.status === "timeout") {
    return `<td class="num"><span class="delta-late">${fmtMs(t.timeout_ms)}</span><div class="muted">恰在截止时刻停止</div></td>`;
  }
  const reason = t.cap_reason === "hard_reserve_starvation"
    ? "硬预留占满额度，无法完工"
    : "未完成";
  return `<td class="num muted">${reason}（剩 ${fmtNum(t.remaining_ms)} ms）</td>`;
}

function renderTaskTable(run) {
  const rows = run.tasks.map((t) => {
    let extraCell;
    if (t.cap_reason === "hard_reserve_starvation") {
      extraCell = `<td class="num"><span class="delta-late">不可得</span><div class="muted">无法完工</div></td>`;
    } else {
      const baseExtra = (t.type === "thumb" && t.status === "done" && t.baseline_finish_ms !== null)
        ? t.finish_ms - t.baseline_finish_ms
        : null;
      extraCell = baseExtra === null
        ? `<td class="num muted">—</td>`
        : `<td class="num"><span class="${baseExtra > 0 ? "delta-extra" : ""}">${baseExtra > 0 ? "+" : ""}${fmtNum(baseExtra)} ms</span></td>`;
    }
    const segCount = t.segment_count ?? t.segments.length;
    return `
      <tr>
        <td><span class="row-type-tag tag-${t.type}">${TYPE_LABEL[t.type]}</span>${esc(t.name)}<div class="muted" style="font-size:11px;font-family:var(--mono)">${esc(t.id)}</div></td>
        <td class="num">${fmtNum(t.arrive_ms)}</td>
        <td class="num">${fmtNum(t.cpu_ms)}</td>
        <td class="num">${t.deadline_ms === null ? '<span class="muted">—</span>' : fmtNum(t.deadline_ms)}</td>
        <td>${statusBadge(t)}</td>
        ${outcomeCell(t)}
        <td class="num">${fmtNum(t.executed_ms)}<div class="muted">${segCount} 个执行段${segCount > 1 ? "（跨周期续跑）" : ""}</div></td>
        ${extraCell}
      </tr>`;
  }).join("");
  return `
    <div class="result-table-wrap">
      <table class="result-table">
        <thead>
          <tr>
            <th>任务</th><th>到达 ms</th><th>CPU 需求</th><th>截止 ms</th>
            <th>状态</th><th>完成 / 超时时刻</th><th>已用 CPU</th><th>较无限基线</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

function renderPeriodsBox(run) {
  const d = run.detail;
  const rangeTitle = d.truncated && run.periods.length
    ? `窗口周期 #${run.periods[0].index}–#${run.periods[run.periods.length - 1].index}（共 ${fmtNum(d.period_count)} 个）`
    : `共 ${run.periods.length} 个周期`;
  const rows = run.periods.map((per) => {
    const prevW = (100 * per.preview_used_ms / per.quota_ms);
    const thumbW = (100 * per.thumb_used_ms / per.quota_ms);
    return `
      <div class="period-row" title="周期 ${per.index}：${per.start_ms}–${per.end_ms} ms">
        <span>#${per.index}</span>
        <span class="period-bar">
          <span class="pb-prev" style="width:${prevW}%"></span>
          <span class="pb-thumb" style="width:${thumbW}%"></span>
        </span>
        <span>${per.used_ms}/${per.quota_ms}</span>
        <span class="pr-pct">${per.utilization_pct}%</span>
      </div>`;
  }).join("");
  return `
    <div class="detail-box">
      <h4>逐周期额度使用（蓝=预览，橙=缩图；条宽按本周期额度 Q 归一）<div class="box-sub">${rangeTitle}</div></h4>
      <div class="box-body">${rows || '<div class="empty-note">该窗口没有产生任何周期记账</div>'}</div>
    </div>`;
}

function renderThrottleBox(run) {
  const d = run.detail;
  const totalMs = run.summary.throttled_ms;
  const windowCount = d.truncated ? (d.throttle_interval_count_window ?? run.throttle_intervals.length)
    : run.throttle_intervals.length;
  const rangeTitle = d.truncated
    ? `窗口内 ${windowCount} 段（全程合计 ${fmtNum(d.throttle_interval_count_total)} 段 / ${fmtNum(totalMs)} ms）`
    : `合计 ${fmtNum(totalMs)} ms`;
  const items = run.throttle_intervals.length
    ? run.throttle_intervals.map(([s, e], i) => `
        <div class="throttle-item">
          <span>停跑段 ${i + 1}：<span class="th-range">[${fmtNum(s)}, ${fmtNum(e)}) ms</span></span>
          <span>停 ${fmtNum(e - s)} ms</span>
        </div>`).join("")
    : '<div class="empty-note">本窗口内额度没有用满，未出现额度耗尽停跑时段。</div>';
  return `
    <div class="detail-box">
      <h4>额度耗尽后停跑的时段<div class="box-sub">${rangeTitle}</div></h4>
      <div class="box-body">${items}</div>
    </div>`;
}

function renderDetailPager(run) {
  if (!isLongRun(run)) return "";
  const d = run.detail;
  const page = state.detailPages.get(run.profile.id);
  const offset = page ? page.offset : d.offset;
  const total = d.period_count;
  const pageSize = d.page_size || DETAIL_PAGE_SIZE;
  const curStart = offset;
  const curEnd = Math.min(offset + pageSize, total);
  const hasPrev = offset > 0;
  const hasNext = offset + pageSize < total;
  const loading = page && page.loading;
  const pid = esc(run.profile.id);
  return `
    <div class="detail-pager" data-pager-for="${pid}">
      <div class="pager-info">
        长试跑共 <b>${fmtNum(total)}</b> 个周期，当前显示
        <b>#${fmtNum(curStart)}–#${fmtNum(Math.max(curStart, curEnd - 1))}</b>
        （每次最多 ${pageSize} 个）
      </div>
      <div class="pager-btns">
        <button type="button" class="btn btn-ghost" data-page="first" ${hasPrev && !loading ? "" : "disabled"}>« 最前</button>
        <button type="button" class="btn btn-ghost" data-page="prev" ${hasPrev && !loading ? "" : "disabled"}>‹ 上一页</button>
        <span class="pager-pos">${loading ? "加载中…" : `第 ${Math.floor(offset / pageSize) + 1} / ${Math.ceil(total / pageSize)} 页`}</span>
        <button type="button" class="btn btn-ghost" data-page="next" ${hasNext && !loading ? "" : "disabled"}>下一页 ›</button>
        <button type="button" class="btn btn-ghost" data-page="last" ${hasNext && !loading ? "" : "disabled"}>最后 »</button>
      </div>
    </div>`;
}

function guardNoteFor(run) {
  const s = run.summary;
  if (s.thumb_starved) {
    return `<div class="alert alert-warn" style="margin:12px 0 0">硬预留占满每周期全部额度：缩图在任何周期都分不到 CPU，<b>无法完工</b>；整批完工时刻与额度导致的额外耗时标记为“不可得”，无限制基线时刻仅作对照。</div>`;
  }
  if (s.capped) {
    return `<div class="alert alert-error" style="margin:12px 0 0">部分任务触及仿真安全预算仍未完成（状态“模拟截断”）。请减小任务 CPU 量或放宽额度后重试。</div>`;
  }
  return "";
}

function renderRunPanels(data) {
  const host = $("#run-panels");
  host.innerHTML = data.runs.map((run, i) => {
    const p = run.profile;
    const s = run.summary;
    const letter = p.id === "A" ? "A" : p.id === "B" ? "B" : String(i + 1);
    const chips = [
      `<span class="chip">周期 <b>${fmtNum(p.period_ms)}</b> ms</span>`,
      `<span class="chip">额度 <b>${fmtNum(p.quota_ms)}</b> ms/周期</span>`,
      `<span class="chip">CPU 上限 <b>${(100 * p.quota_ms / p.period_ms).toFixed(1)}%</b></span>`,
      `<span class="chip">策略 <b>${esc(POLICY_LABEL[p.policy])}</b></span>`,
      p.policy === "preview_reserve" ? `<span class="chip">预览预留 <b>${fmtNum(p.reserve_ms)}</b> ms</span>` : "",
      s.preview_timeout > 0
        ? `<span class="chip chip-bad">预览超时 <b>${s.preview_timeout}</b> 个</span>`
        : `<span class="chip chip-ok">预览全部按时 <b>${s.preview_done}/${s.preview_total}</b></span>`,
      s.thumb_starved
        ? `<span class="chip chip-bad">缩图无法完工 <b>${s.thumb_done}/${s.thumb_total}</b></span>`
        : (s.thumb_slowdown_pct !== null
            ? `<span class="chip chip-warn">缩图较慢 <b>+${s.thumb_slowdown_pct}%</b></span>`
            : ""),
      s.throttled_ms > 0 ? `<span class="chip chip-bad">停跑 <b>${fmtNum(s.throttled_ms)}</b> ms</span>` : "",
      isLongRun(run) ? `<span class="chip">长试跑 <b>${fmtNum(run.detail.period_count)}</b> 个周期</span>` : "",
    ].join("");

    const subText = isLongRun(run)
      ? `同一批 ${data.tasks.length} 个任务；本组为长试跑，甘特图与下方明细按周期窗口展示（每页最多 ${run.detail.page_size} 个周期），汇总对比为全量口径。`
      : `同一批 ${data.tasks.length} 个任务；时间轴覆盖整个仿真过程。`;

    return `
      <section class="run-panel" id="panel-${esc(p.id)}">
        <h2><span class="pe-letter ${i === 0 ? "a" : "b"}">${letter}</span>${esc(p.name)}</h2>
        <p class="rp-sub">${subText}</p>
        <div class="chip-row">${chips}</div>
        ${renderDetailPager(run)}
        ${renderGantt(run)}
        ${guardNoteFor(run)}
        ${renderTaskTable(run)}
        <div class="detail-grid">
          ${renderPeriodsBox(run)}
          ${renderThrottleBox(run)}
        </div>
      </section>`;
  }).join("");
}

function renderResults(data) {
  state.result = data;
  state.detailPages = new Map();
  data.runs.forEach((run) => {
    if (isLongRun(run)) {
      // 首响的任务段已裁剪到首窗：复制一份给甘特图窗口视图，原 run.tasks
      // 同时作为任务表数据源（终态/已用 CPU/段数为全量字段，段仅窗口内）。
      run.window_tasks = run.tasks.map((t) => ({ ...t, segments: [...t.segments] }));
      pageState(run);
    }
  });
  $("#summary-card").hidden = false;
  renderVerdicts(data);
  renderCompareTable(data);
  renderRunPanels(data);
}

/* ---------------------------------------------------------------------------
 * 长试跑分页：明细按方案 + 周期范围加载，复用本次提交的任务与方案
 * ------------------------------------------------------------------------- */

async function loadDetailPage(run, action) {
  const page = pageState(run);
  if (page.loading) return;
  const d = run.detail;
  const pageSize = d.page_size || DETAIL_PAGE_SIZE;
  const total = d.period_count;
  let offset;
  if (action === "first") offset = 0;
  else if (action === "prev") offset = Math.max(0, page.offset - pageSize);
  else if (action === "last") offset = Math.max(0, (Math.ceil(total / pageSize) - 1) * pageSize);
  else offset = page.offset + pageSize; // next
  if (offset < 0 || offset >= total) return;

  page.loading = true;
  renderRunPanels(state.result);
  try {
    const resp = await fetch("/api/simulate/detail", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        tasks: state.lastPayload.tasks,
        profiles: state.lastPayload.profiles,
        profile_id: run.profile.id,
        offset,
        limit: pageSize,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `服务返回 ${resp.status}`);
    page.offset = offset;
    page.run = data;
    // 只更新窗口内的明细视图（周期/停跑/甘特段）；任务表、汇总、终态必须
    // 保持首响的全量口径，不能被裁剪后的窗口任务覆盖。
    const target = state.result.runs.find((r) => r.profile.id === run.profile.id);
    target.periods = data.periods;
    target.throttle_intervals = data.throttle_intervals;
    target.window_tasks = data.tasks; // 甘特图专用：段已裁剪到窗口
    target.detail = { ...target.detail, ...data.detail };
    page.loading = false;
    renderRunPanels(state.result);
  } catch (err) {
    page.loading = false;
    setFormError(`明细加载失败：${err.message || err}`);
    renderRunPanels(state.result);
  }
}

/* ---------------------------------------------------------------------------
 * 事件绑定与初始化
 * ------------------------------------------------------------------------- */

function bindEditorEvents() {
  $("#task-rows").addEventListener("input", (e) => {
    const tr = e.target.closest("tr");
    if (!tr) return;
    const i = Number(tr.dataset.i);
    const f = e.target.dataset.f;
    if (f && state.tasks[i]) state.tasks[i][f] = e.target.value;
  });
  $("#task-rows").addEventListener("change", (e) => {
    const tr = e.target.closest("tr");
    if (!tr) return;
    const i = Number(tr.dataset.i);
    const f = e.target.dataset.f;
    if (f && state.tasks[i]) {
      state.tasks[i][f] = e.target.value;
      if (f === "type") renderTaskRows();
    }
  });
  $("#task-rows").addEventListener("click", (e) => {
    const btn = e.target.closest('[data-act="del-task"]');
    if (!btn) return;
    const i = Number(btn.closest("tr").dataset.i);
    state.tasks.splice(i, 1);
    renderTaskRows();
  });

  $("#add-preview").addEventListener("click", () => {
    state.tasks.push({ id: nextId("pv"), type: "preview", name: "新预览任务", arrive_ms: 0, cpu_ms: 200, deadline_ms: 800 });
    renderTaskRows();
    const rows = $$("#task-rows tr");
    rows[rows.length - 1]?.scrollIntoView({ block: "nearest" });
  });
  $("#add-thumb").addEventListener("click", () => {
    state.tasks.push({ id: nextId("th"), type: "thumb", name: "新缩图批次", arrive_ms: 0, cpu_ms: 400, deadline_ms: null });
    renderTaskRows();
    const rows = $$("#task-rows tr");
    rows[rows.length - 1]?.scrollIntoView({ block: "nearest" });
  });
  $("#reset-defaults").addEventListener("click", loadDefaults);

  $("#profile-editors").addEventListener("input", (e) => {
    const card = e.target.closest(".profile-editor");
    if (!card) return;
    const i = Number(card.dataset.pi);
    const f = e.target.dataset.pf;
    if (!f || !state.profiles[i]) return;
    state.profiles[i][f] = e.target.value;
    if (f === "quota_ms") {
      const ratio = card.querySelector("[data-ratio]");
      const q = Number(state.profiles[i].quota_ms);
      const P = Number(state.profiles[i].period_ms);
      if (Number.isFinite(q) && Number.isFinite(P) && P > 0) {
        ratio.textContent = `≈ 单核 ${(Math.round((q / P) * 1000) / 10).toFixed(1)}% 限额`;
      }
      const reserveInput = card.querySelector('[data-pf="reserve_ms"]');
      if (reserveInput) reserveInput.max = String(q);
    }
  });
  $("#profile-editors").addEventListener("change", (e) => {
    const card = e.target.closest(".profile-editor");
    if (!card) return;
    const i = Number(card.dataset.pi);
    const f = e.target.dataset.pf;
    if (!f || !state.profiles[i]) return;
    state.profiles[i][f] = e.target.value;
    if (f === "policy") {
      const isBatch = e.target.value === "batch_first";
      const wrap = card.querySelector("[data-reserve-wrap]");
      const input = card.querySelector('[data-pf="reserve_ms"]');
      wrap.classList.toggle("disabled", isBatch);
      input.disabled = isBatch;
      if (isBatch) state.profiles[i].reserve_ms = 0;
    }
  });

  $("#run-btn").addEventListener("click", () => runSimulation());
  $("#rerun-btn").addEventListener("click", () => runSimulation());

  // 长试跑分页按钮（事件委托，面板每次翻页都会整体重渲染）。
  $("#run-panels").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-page]");
    if (!btn || btn.disabled) return;
    const panel = e.target.closest(".run-panel");
    if (!panel || !state.result) return;
    const run = state.result.runs.find((r) => `panel-${r.profile.id}` === panel.id);
    if (run && isLongRun(run)) loadDetailPage(run, btn.dataset.page);
  });
}

async function loadDefaults() {
  setFormError("");
  try {
    const resp = await fetch("/api/defaults");
    if (!resp.ok) throw new Error(`默认场景加载失败（HTTP ${resp.status}）`);
    const data = await resp.json();
    state.tasks = data.tasks.map((t) => ({ ...t }));
    state.profiles = data.profiles.map((p) => ({ ...p }));
    renderTaskRows();
    renderProfileEditors();
    $("#run-status").textContent = "已载入示例批次，可直接试跑或修改";
    return true;
  } catch (err) {
    setFormError(err.message);
    return false;
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  bindEditorEvents();
  const ok = await loadDefaults();
  if (ok) runSimulation({ scroll: false });
});
