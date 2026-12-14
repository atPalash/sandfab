import { appEl, showToast, esc, api, navigate, requestRender } from "./shared.js";
import { isAttached, closeTerminal, openJobTerminal, maybeFollowActiveJob, renderTerminalHtml, terminalClick } from "./terminals.js";

import { dashboard, fetchPipelines, acceptSnapshot, findPipeline } from "./data.js";

const state = {
  q: "",
  statusFilter: "all",
  sortOrder: "asc",
  openMenu: null,
  sse: null,
  sseConnected: false,
};

export function connected() { return state.sseConnected; }

export function dismissPipelineMenu() {
  if (state.openMenu === null) return;
  state.openMenu = null;
  renderDashboardTableOnly();
}

appEl.addEventListener("input", (ev) => {
  if (ev.target.id === "search-input") {
    state.q = ev.target.value;
    renderDashboardTableOnly();
  }
});

export function connectSSE() {
  if (state.sse) state.sse.close();
  const es = new EventSource("/api/events");
  state.sse = es;
  es.onopen = () => {
    state.sseConnected = true;
    updateSidebarStatus();
  };
  es.onmessage = (ev) => {
    state.sseConnected = true;
    updateSidebarStatus();
    try {
      const snap = JSON.parse(ev.data);
      acceptSnapshot(snap);
      if (document.getElementById("pipeline-tbody")) {
        renderDashboardTableOnly();
        maybeFollowActiveJob();
      }
    } catch {
      // ignore malformed event
    }
  };
  es.onerror = () => {
    state.sseConnected = false;
    updateSidebarStatus();
    es.close();
    setTimeout(connectSSE, 2000);
  };
}

function updateSidebarStatus() {
  const el = document.getElementById("sidebar-sse-status");
  if (!el) return;
  el.innerHTML = state.sseConnected
    ? `<span class="sf-dot sf-dot-ok"></span><span>Connected</span>`
    : `<span class="sf-dot sf-dot-warn"></span><span>Reconnecting&hellip;</span>`;
}

function visiblePipelines() {
  let list = [...dashboard().pipelines];
  const q = state.q.trim().toLowerCase();
  if (q) list = list.filter((p) => p.name.toLowerCase().includes(q));
  if (state.statusFilter && state.statusFilter !== "all") {
    const map = { paused: "TIMEDOUT", passed: "SUCCESS" };
    const target = (map[state.statusFilter] || state.statusFilter).toUpperCase();
    list = list.filter((p) => p.status === target);
  }
  list.sort((a, b) => {
    const cmp = a.name.toLowerCase().localeCompare(b.name.toLowerCase());
    return state.sortOrder === "desc" ? -cmp : cmp;
  });
  return list;
}

// -- Status rendering helpers ------------------------------------------

function statusBadge(p) {
  let result;
  switch (p.status) {
    case "RUNNING":
      result = `<span class="bf-badge st-running">&#9654; Running</span>` +
        (p.has_wait ? `<div class="bf-sm st-paused">&#9679; Waiting for input</div>` : "");
      break;
    case "TIMEDOUT":
      result = `<span class="bf-badge st-paused">&#10074;&#10074; Paused</span>` +
        `<div class="bf-sm st-paused">Timeout reached</div>`;
      break;
    case "SUCCESS":
      result = `<span class="bf-badge st-passed">&#10003; Passed</span>`;
      break;
    case "FAILED":
      result = `<span class="bf-badge st-failed">&#10005; Failed</span>`;
      break;
    case "CANCELLED":
      result = `<span class="bf-badge st-idle">&#9632; Cancelled</span>`;
      break;
    case "ORPHANED":
      result = `<span class="bf-badge st-paused">&#9888; Orphaned</span>`;
      break;
    default:
      result = `<span class="bf-badge st-idle">&#9675; Idle</span>`;
  }
  const scheduled = p.is_scheduled
    ? `<span class="bf-badge st-scheduled">&#9200; Scheduled</span>`
    : "";
  return `<span class="bf-status-inline">${result}${scheduled}</span>`;
}

function stageDot(p, st, idx) {
  const isSel = isAttached(p.name, st.name);
  let cls = "sd-wait";
  let label = String(idx + 1);
  if (st.status === "SUCCESS") { cls = "sd-pass"; label = "&#10003;"; }
  else if (st.status === "FAILED") { cls = "sd-fail"; label = "&#10005;"; }
  else if (st.status === "TIMEDOUT") { cls = "sd-warn"; label = "&#10074;&#10074;"; }
  else if (st.status === "WAIT") { cls = "sd-warn"; label = "?"; }
  else if (st.status === "RUNNING") { cls = "sd-run"; label = "&#9654;"; }
  const jobs = st.jobs.map((job) => {
    const statusClass = job.status === "SUCCESS" ? "st-passed"
      : job.status === "FAILED" ? "st-failed"
        : ["RUNNING", "WAIT", "TIMEDOUT"].includes(job.status) ? "st-running"
          : "st-idle";
    return `<div class="stage-job-row"><span>${esc(job.name)}</span>` +
      `<span class="stage-job-status ${statusClass}">${esc(job.status)}</span></div>`;
  }).join("");
  const canRun = !["RUNNING", "TIMEDOUT"].includes(p.status);
  return `<span class="stage-hover">` +
    `<button class="stage-dot ${cls} ${isSel ? "sd-active" : ""}" ` +
    `title="${esc(st.name)} (${esc(st.status)})" ` +
    `aria-label="${esc(st.name)}: ${esc(st.status)}; hover for jobs and actions" ` +
    `data-open-stage="${esc(p.name)}::${esc(st.name)}">${label}</button>` +
    `<div class="stage-pop" role="group" aria-label="${esc(st.name)} jobs and actions">` +
    `<div class="stage-pop-head"><strong>${esc(st.name)}</strong>` +
    `<span class="stage-job-status ${st.status === "SUCCESS" ? "st-passed" : st.status === "FAILED" ? "st-failed" : "st-idle"}">${esc(st.status)}</span></div>` +
    `<div class="stage-job-list">${jobs}</div>` +
    (canRun
      ? `<button class="stage-run-btn" data-action="resume-stage" data-name="${esc(p.name)}" data-stage="${esc(st.name)}">Rerun stage</button>`
      : `<div class="stage-run-note">Pipeline is active</div>`) +
    `</div></span>`;
}

function primaryActionBtn(p) {
  if (p.status === "RUNNING") {
    return `<button class="bf-btn bf-btn-sm bf-btn-danger" data-action="cancel" data-name="${esc(p.name)}">Cancel</button>`;
  }
  if (p.status === "TIMEDOUT") {
    return `<button class="bf-btn bf-btn-sm" data-action="resume" data-name="${esc(p.name)}">Resume</button>`;
  }
  if (["FAILED", "CANCELLED", "ORPHANED"].includes(p.status)) {
    const nextStageIndex = p.stages.findIndex((stage) => stage.status !== "SUCCESS");
    const nextStage = p.stages[nextStageIndex];
    if (nextStage) {
      return `<button class="bf-btn bf-btn-sm" data-action="resume-stage" ` +
        `data-name="${esc(p.name)}" data-stage="${esc(nextStage.name)}" ` +
        `title="Resume from ${esc(nextStage.name)}">Resume at stage ${nextStageIndex + 1}</button>`;
    }
  }
  if (p.status === "FAILED") {
    return `<button class="bf-btn bf-btn-sm" data-action="run" data-name="${esc(p.name)}">Retry</button>`;
  }
  return `<button class="bf-btn bf-btn-sm" data-action="run" data-name="${esc(p.name)}">Run</button>`;
}

// -- Pipeline actions --------------------------------------------------

async function handleRun(name, fromStage = null) {
  const pipeline = findPipeline(name);
  const fromStageIndex = fromStage
    ? pipeline?.stages.findIndex((stage) => stage.name === fromStage) ?? -1
    : -1;
  const requestBody = (confirm) => JSON.stringify({
    confirm,
    ...(fromStage ? { from_stage: fromStage } : {}),
  });
  let res = await api(`/api/pipelines/${encodeURIComponent(name)}/run`, {
    method: "POST",
    body: requestBody(false),
  });
  if (res.status === 409 && res.data && res.data.needs_confirm) {
    const prompt = fromStageIndex > 0
      ? `Clear '${fromStage}' and later stages of '${name}', keeping earlier output?`
      : fromStage
        ? `Clear previous run of '${name}' and start from '${fromStage}'?`
      : `Clear previous run of '${name}' and start a new run?`;
    if (!window.confirm(prompt)) return;
    res = await api(`/api/pipelines/${encodeURIComponent(name)}/run`, {
      method: "POST",
      body: requestBody(true),
    });
  }
  if (!res.ok) {
    showToast(res.data?.detail || "Failed to start pipeline");
    return;
  }
  showToast(fromStageIndex > 0
    ? `Resuming ${name} from ${fromStage}`
    : fromStage ? `Started ${name} from ${fromStage}` : `Started ${name}`);
  await fetchPipelines();
  renderDashboardTableOnly();
  // Auto-open the first job of the stage being run.
  const p = findPipeline(name);
  const stage = p?.stages.find((item) => item.name === fromStage) || p?.stages[0];
  if (stage && stage.jobs.length) {
    openJobTerminal(name, stage.name, stage.jobs[0].name, true);
  }
}

async function handleResume(name) {
  const res = await api(`/api/pipelines/${encodeURIComponent(name)}/resume`, { method: "POST" });
  if (!res.ok) showToast(res.data?.detail || "Failed to resume");
  else showToast(`Resumed ${name}`);
}

async function handleCancel(name) {
  const res = await api(`/api/pipelines/${encodeURIComponent(name)}/cancel`, { method: "POST" });
  if (!res.ok) showToast(res.data?.detail || "Failed to cancel");
  else showToast(`Cancelled ${name}`);
}

async function handleDuplicate(name) {
  state.openMenu = null;
  const res = await api(`/api/pipelines/${encodeURIComponent(name)}/duplicate`, { method: "POST" });
  if (!res.ok) showToast(res.data?.detail || "Duplicate failed");
  else showToast(`Duplicated as ${res.data.name}`);
  await fetchPipelines();
  renderDashboardTableOnly();
}

async function handleDelete(name) {
  state.openMenu = null;
  if (!window.confirm(`Delete pipeline '${name}'?`)) return;
  const res = await api(`/api/pipelines/${encodeURIComponent(name)}`, { method: "DELETE" });
  if (!res.ok) showToast(res.data?.detail || "Delete failed");
  else {
    showToast(`Deleted ${name}`);
    if (isAttached(name)) { closeTerminal(); requestRender(); }
  }
  await fetchPipelines();
  renderDashboardTableOnly();
}

export function renderDashboardHtml() {
  const k = dashboard().kpis;
  const pills = [
    ["all", `All (${k.total})`],
    ["running", `Running (${k.running})`],
    ["paused", `Paused (${k.paused})`],
    ["failed", `Failed (${k.failed})`],
    ["passed", `Passed (${k.passed})`],
    ["idle", `Idle (${k.idle})`],
  ];

  const visible = visiblePipelines();
  const rowsHtml = visible.length
    ? visible.map((p) => {
        const isSel = isAttached(p.name);
        const menuOpen = state.openMenu === p.name;
        return `
          <tr class="${isSel ? "bf-row-sel" : ""}">
            <td class="bf-pipe-cell" data-select-pipe="${esc(p.name)}" style="cursor:pointer;">
              <strong>${esc(p.name)}</strong>
              <div class="bf-sm">${p.stage_count} stages &middot; ${p.job_count} jobs</div>
            </td>
            <td>${statusBadge(p)}</td>
            <td>
              <div class="stage-strip">
                ${p.stages.map((st, idx) => stageDot(p, st, idx)).join("")}
                <span class="bf-sm" style="margin-left:3px;">${p.completed_stages}/${p.stage_count}</span>
              </div>
            </td>
            <td>
              <div class="bf-actions">
                ${primaryActionBtn(p)}
                <div class="menu-wrap">
                  <button class="bf-btn bf-btn-sm ${menuOpen ? "bf-btn-blue" : ""}" data-toggle-menu="${esc(p.name)}">&ctdot;</button>
                  ${menuOpen ? `
                    <div class="menu-pop" role="menu">
                      <button class="menu-item" data-menu-edit="${esc(p.name)}">Edit</button>
                      <button class="menu-item" data-menu-copy="${esc(p.name)}">Copy</button>
                      ${!["RUNNING", "TIMEDOUT"].includes(p.status) ? p.stages.map((stage, idx) => `<button class="menu-item stage-menu-item" data-action="resume-stage" data-name="${esc(p.name)}" data-stage="${esc(stage.name)}">Start at ${idx + 1}: ${esc(stage.name)}</button>`).join("") : ""}
                      ${["FAILED", "CANCELLED", "ORPHANED"].includes(p.status) ? `<button class="menu-item" data-action="run" data-name="${esc(p.name)}">Run from start</button>` : ""}
                      ${p.status === "TIMEDOUT" ? `<button class="menu-item st-failed" data-action="cancel" data-name="${esc(p.name)}">Cancel</button>` : ""}
                      <button class="menu-item st-failed" data-menu-delete="${esc(p.name)}" ${p.is_active ? "disabled title='Cannot delete while active'" : ""}>Delete</button>
                    </div>
                  ` : ""}
                </div>
              </div>
            </td>
          </tr>
        `;
      }).join("")
    : `<tr><td colspan="4" class="bf-empty">No pipelines found. Click <strong>+ Create pipeline</strong> or add a YAML under <code>definitions/</code>.</td></tr>`;

  return `
    <div class="bf-shell">
      <header class="bf-head">
        <div class="bf-brand">
          <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true">
            <polygon points="12,2 21,7 21,17 12,22 3,17 3,7" fill="none" stroke="currentColor" stroke-width="2"/>
            <circle cx="12" cy="12" r="3" fill="currentColor"/>
          </svg>
          <div>
            <h1 class="bf-title">Sandfab &mdash; Pipelines</h1>
            <div class="bf-sm">Click any stage to open its live terminal; pick older jobs from the dropdown.</div>
          </div>
        </div>
        <button class="bf-btn bf-btn-primary" id="btn-create">+ Create pipeline</button>
      </header>

      <div class="bf-body">
        <section class="bf-kpis" id="kpi-bar" aria-label="Pipeline status counts">
          <div class="bf-kpi"><div class="bf-kpi-label">Total</div><div class="bf-kpi-val">${k.total}</div></div>
          <div class="bf-kpi"><div class="bf-kpi-label">Running</div><div class="bf-kpi-val st-running">${k.running}</div></div>
          <div class="bf-kpi"><div class="bf-kpi-label">Paused</div><div class="bf-kpi-val st-paused">${k.paused}</div></div>
          <div class="bf-kpi"><div class="bf-kpi-label">Failed</div><div class="bf-kpi-val st-failed">${k.failed}</div></div>
        </section>

        <div class="bf-toolbar">
          <input type="search" class="bf-search" id="search-input" placeholder="Search pipelines..." value="${esc(state.q)}" />
          <div class="bf-actions bf-wrap" id="filter-pills">
            ${pills.map(([val, lbl]) =>
              `<button class="bf-pill ${state.statusFilter === val ? "bf-pill-active" : ""}" data-filter="${val}">${lbl}</button>`
            ).join("")}
          </div>
        </div>

        <div class="bf-table-wrap">
          <table class="bf-table">
            <thead>
              <tr>
                <th class="sortable" id="sort-name">Pipeline ${state.sortOrder === "asc" ? "&uarr;" : "&darr;"}</th>
                <th>Status</th>
                <th>Stages (click for logs)</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="pipeline-tbody">${rowsHtml}</tbody>
          </table>
        </div>

        <div id="terminal-slot">${renderTerminalHtml()}</div>
      </div>
    </div>
  `;
}

function renderDashboardTableOnly() {
  // Leave the active terminal and search input attached.
  if (!document.getElementById("pipeline-tbody")) return;
  const fresh = document.createElement("template");
  fresh.innerHTML = renderDashboardHtml();
  for (const id of ["kpi-bar", "filter-pills", "sort-name", "pipeline-tbody"]) {
    const current = document.getElementById(id);
    const replacement = fresh.content.querySelector("#" + id);
    if (current && replacement) current.replaceChildren(...replacement.childNodes);
  }
}

export async function pipelineClick(t, ev) {
  if (t.id === "btn-create") { navigate("/pipelines/new"); return; }

  if (t.id === "sort-name") {
    state.sortOrder = state.sortOrder === "asc" ? "desc" : "asc";
    renderDashboardTableOnly();
    return;
  }
  if (t.dataset.filter) {
    state.statusFilter = t.dataset.filter;
    renderDashboardTableOnly();
    return;
  }
  if (t.dataset.action) {
    const name = t.dataset.name;
    if (t.dataset.action === "run") await handleRun(name);
    else if (t.dataset.action === "resume-stage") await handleRun(name, t.dataset.stage);
    else if (t.dataset.action === "resume") await handleResume(name);
    else if (t.dataset.action === "cancel") await handleCancel(name);
    return;
  }
  if (t.dataset.toggleMenu) {
    state.openMenu = state.openMenu === t.dataset.toggleMenu ? null : t.dataset.toggleMenu;
    renderDashboardTableOnly();
    return;
  }
  if (t.dataset.menuEdit) {
    state.openMenu = null;
    navigate(`/pipelines/${encodeURIComponent(t.dataset.menuEdit)}/edit`);
    return;
  }
  if (t.dataset.menuCopy) { await handleDuplicate(t.dataset.menuCopy); return; }
  if (t.dataset.menuDelete) { await handleDelete(t.dataset.menuDelete); return; }

  if (t.dataset.selectPipe) {
    const pName = t.dataset.selectPipe;
    const p = findPipeline(pName);
    if (p && p.stages.length) {
      let targetStage = p.stages[0];
      let targetJob = targetStage.jobs[0];
      for (const st of p.stages) {
        const active = st.jobs.find((j) => j.status === "RUNNING" || j.status === "WAIT");
        if (active) { targetStage = st; targetJob = active; break; }
      }
      if (targetJob) {
        await openJobTerminal(pName, targetStage.name, targetJob.name, true);
      }
    }
    return;
  }
  if (t.dataset.openStage) {
    const [pName, stName] = t.dataset.openStage.split("::");
    const p = findPipeline(pName);
    const st = p && p.stages.find((s) => s.name === stName);
    if (st && st.jobs.length) {
      const activeJob = st.jobs.find((j) => j.status === "RUNNING" || j.status === "WAIT") || st.jobs[0];
      await openJobTerminal(pName, stName, activeJob.name, true);
    }
    return;
  }

  return terminalClick(t, ev);
}
