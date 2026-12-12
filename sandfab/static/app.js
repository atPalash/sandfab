(() => {
  const appEl = document.getElementById("app");
  const toastEl = document.getElementById("toast");

  const state = {
    view: "dashboard", // "dashboard" | "editor" | "terminals" | "analytics"
    sseConnected: false,
    kpis: { total: 0, running: 0, paused: 0, failed: 0, passed: 0, idle: 0, cancelled: 0 },
    pipelines: [],
    q: "",
    statusFilter: "all",
    sortOrder: "asc",
    openMenu: null,
    // Docked job terminal state (Pipelines view)
    term: {
      open: false,
      pipeline: null,
      stage: null,
      job: null,
      mode: "live", // "live" | "log"
      followActive: true,
      autoScroll: true,
      logQuery: "",
      logContent: "",
      logHasRaw: false,
      view: "terminal", // "terminal" | "result"
      result: null, // { content, warnings, error, reused } | { missing: true }
      ws: null,
      xterm: null,
      fitAddon: null,
      resizeObs: null,
    },
    // Interactive container shells state (Sandfab Terminals view)
    shells: {
      list: [], // [{ id, name, status, exit_code, cwd, created_at }]
      activeId: null,
      status: "disconnected", // "connecting" | "connected" | "exited" | "disconnected"
      ws: null,
      xterm: null,
      fitAddon: null,
      resizeObs: null,
    },
    // Editor state
    editor: {
      isNew: false,
      originalName: null,
      name: "",
      secrets: [],
      timeoutMinutes: 60,
      scheduleCron: "0 9 * * *",
      scheduleEnabled: false,
      stages: [], // [{ name, jobs: [{ name, scriptText, inputsText }] }]
      selectedStageIdx: 0,
      selectedJobIdx: 0,
      openStageMenu: null,
      railScrollTop: 0,
      railRevealPending: false,
      isActive: false,
      dirty: false,
      error: "",
      yamlModal: null, // null | { text, originalText, error, loading }
    },
    sse: null,
  };

  let toastTimer = null;
  function showToast(msg) {
    toastEl.textContent = msg;
    toastEl.style.display = "block";
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.style.display = "none";
    }, 3200);
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
    return { ok: res.ok, status: res.status, data };
  }

  // -- Routing -----------------------------------------------------------

  function navigate(path) {
    if (window.location.pathname !== path) {
      window.history.pushState({}, "", path);
    }
    syncRoute();
  }

  window.addEventListener("popstate", syncRoute);

  async function syncRoute() {
    const path = window.location.pathname;
    if (path !== "/terminals") {
      detachShellClient();
    }
    if (path === "/terminals") {
      closeTerminal();
      state.view = "terminals";
      await loadShells(true);
      render();
      attachActiveShell();
      return;
    }
    if (path === "/analytics") {
      closeTerminal();
      state.view = "analytics";
      render();
      return;
    }
    if (path === "/pipelines/new") {
      closeTerminal();
      initNewEditor();
      state.view = "editor";
      render();
      return;
    }
    const editMatch = path.match(/^\/pipelines\/([^/]+)\/edit$/);
    if (editMatch) {
      closeTerminal();
      const name = decodeURIComponent(editMatch[1]);
      await loadEditor(name);
      state.view = "editor";
      render();
      return;
    }
    state.view = "dashboard";
    await fetchPipelines();
    render();
  }

  // -- Dashboard data & SSE ----------------------------------------------

  async function fetchPipelines() {
    const params = new URLSearchParams();
    if (state.q) params.set("q", state.q);
    if (state.statusFilter && state.statusFilter !== "all") {
      params.set("status", state.statusFilter);
    }
    params.set("sort", "name");
    params.set("order", state.sortOrder);
    const res = await api(`/api/pipelines?${params.toString()}`);
    if (res.ok && res.data) {
      state.kpis = res.data.kpis;
      state.pipelines = res.data.pipelines;
    }
  }

  function connectSSE() {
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
        state.kpis = snap.kpis;
        applySnapshotFilter(snap.pipelines);
        if (state.view === "dashboard") {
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

  function applySnapshotFilter(allPipelines) {
    let list = [...allPipelines];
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
    state.pipelines = list;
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
    const isSel = state.term.open && state.term.pipeline === p.name && state.term.stage === st.name;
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
    const pipeline = state.pipelines.find((item) => item.name === name);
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
    render();
    // Auto-open the first job of the stage being run.
    const p = state.pipelines.find((x) => x.name === name);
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
    render();
  }

  async function handleDelete(name) {
    state.openMenu = null;
    if (!window.confirm(`Delete pipeline '${name}'?`)) return;
    const res = await api(`/api/pipelines/${encodeURIComponent(name)}`, { method: "DELETE" });
    if (!res.ok) showToast(res.data?.detail || "Delete failed");
    else {
      showToast(`Deleted ${name}`);
      if (state.term.open && state.term.pipeline === name) closeTerminal();
    }
    await fetchPipelines();
    render();
  }

  // -- Docked Terminal (xterm.js + WS + Historical Logs) -----------------

  function teardownTermSocket() {
    if (state.term.ws) {
      try { state.term.ws.close(); } catch {}
      state.term.ws = null;
    }
    if (state.term.resizeObs) {
      state.term.resizeObs.disconnect();
      state.term.resizeObs = null;
    }
    if (state.term.xterm) {
      state.term.xterm.dispose();
      state.term.xterm = null;
      state.term.fitAddon = null;
    }
  }

  function closeTerminal() {
    teardownTermSocket();
    state.term.open = false;
    state.term.pipeline = null;
    state.term.stage = null;
    state.term.job = null;
  }

  function findJobMeta(pipelineName, stageName, jobName) {
    const p = state.pipelines.find((x) => x.name === pipelineName);
    if (!p) return null;
    const st = p.stages.find((s) => s.name === stageName);
    if (!st) return null;
    const jb = st.jobs.find((j) => j.name === jobName);
    return jb ? { pipeline: p, stage: st, job: jb } : null;
  }

  async function openJobTerminal(pipelineName, stageName, jobName, preserveFollow = false) {
    teardownTermSocket();
    state.term.open = true;
    state.term.pipeline = pipelineName;
    state.term.stage = stageName;
    state.term.job = jobName;
    state.term.logQuery = "";
    state.term.logContent = "";
    state.term.logHasRaw = false;
    state.term.view = "terminal";
    state.term.result = null;
    if (!preserveFollow) state.term.followActive = false;

    const meta = findJobMeta(pipelineName, stageName, jobName);
    const liveStatuses = new Set(["RUNNING", "WAIT", "TIMEDOUT", "PENDING"]);
    const isLive = meta && meta.pipeline.is_active && liveStatuses.has(meta.job.status);
    state.term.mode = isLive ? "live" : "log";

    render();

    if (state.term.mode === "live") {
      mountLiveXterm(pipelineName, stageName, jobName);
    } else {
      await fetchJobLogs();
      renderTerminalBodyOnly();
    }
  }

  async function copyText(text) {
    if (!text) return false;
    // Try synchronous execCommand first while the user-gesture is active
    // (works on plain http:// and embedded browsers where clipboard API rejects).
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    document.body.removeChild(ta);
    if (ok) return true;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch {
      return false;
    }
    return false;
  }

  // Strip mouse-tracking mode changes, including combined modes such as
  // ?1000;1006h, so wheel events scroll xterm instead of entering the PTY.
  // Historical log terminals only: live terminals (interactive shells and
  // live job terminals) pass these sequences through untouched, so an
  // application that requests mouse tracking there (e.g. Copilot
  // interactive in a pipeline job) owns wheel/click events.
  const MOUSE_TRACKING_RE =
    /\x1b\[\?(?:1000|1002|1003|1006|1015)(?:;(?:1000|1002|1003|1006|1015))*[hl]/g;

  // VS Code-style hand-over: while an application owns the terminal
  // (alternate buffer, e.g. Copilot interactive), hide the viewport
  // scrollbar so it cannot steal wheel input from the application.
  // The scrollbar returns with the normal buffer.
  function watchTerminalAppControl(host, term) {
    const sync = () => {
      host.classList.toggle(
        "xterm-app-control", term.buffer.active.type === "alternate");
    };
    sync();
    term.buffer.onBufferChange(sync);
  }

  function getAllXtermText(term) {
    const buf = term.buffer.active;
    const lines = [];
    for (let i = 0; i < buf.length; i++) {
      const line = buf.getLine(i);
      if (line) lines.push(line.translateToString(true));
    }
    while (lines.length && lines[lines.length - 1] === "") lines.pop();
    return lines.join("\n");
  }

  function mountLiveXterm(pipelineName, stageName, jobName) {
    const host = document.getElementById("xterm-host");
    if (!host || !window.Terminal) return;

    const term = new window.Terminal({
      cursorBlink: true,
      fontSize: 12,
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      theme: { background: "#13151d", foreground: "#d8dee9" },
      convertEol: false,
      scrollback: 5000,
    });
    const fitAddon = window.FitAddon ? new window.FitAddon.FitAddon() : null;
    if (fitAddon) term.loadAddon(fitAddon);
    term.open(host);
    if (fitAddon) fitAddon.fit();
    watchTerminalAppControl(host, term);

    state.term.xterm = term;
    state.term.fitAddon = fitAddon;

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}/ws/pipelines/${encodeURIComponent(pipelineName)}/stages/${encodeURIComponent(stageName)}/jobs/${encodeURIComponent(jobName)}/terminal`;
    const ws = new WebSocket(wsUrl);
    state.term.ws = ws;

    term.attachCustomKeyEventHandler((ev) => {
      if (ev.type !== "keydown") return true;
      const key = ev.key.toLowerCase();
      if ((ev.ctrlKey || ev.metaKey) && key === "c" && (ev.shiftKey || term.hasSelection())) {
        const sel = term.getSelection();
        if (sel) {
          ev.preventDefault();
          ev.stopPropagation();
          copyText(sel).then((ok) => {
            showToast(ok ? "Copied selection" : "Copy failed");
            term.focus();
          });
        }
        return false;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && key === "v") {
        ev.preventDefault();
        if (navigator.clipboard && navigator.clipboard.readText) {
          navigator.clipboard.readText().then((txt) => {
            if (txt && ws.readyState === WebSocket.OPEN) {
              ws.send(JSON.stringify({ type: "input", data: txt }));
            }
          }).catch(() => {});
        }
        return false;
      }
      return true;
    });

    ws.onopen = () => {
      if (fitAddon) fitAddon.fit();
      ws.send(JSON.stringify({ type: "resize", rows: term.rows, cols: term.cols }));
    };
    ws.onmessage = (ev) => {
      term.write(ev.data);
      if (state.term.autoScroll) term.scrollToBottom();
    };
    term.onData((data) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "input", data }));
      }
    });
    term.onResize(({ rows, cols }) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "resize", rows, cols }));
      }
    });

    if (window.ResizeObserver && fitAddon) {
      const obs = new ResizeObserver(() => {
        try { fitAddon.fit(); } catch {}
      });
      obs.observe(host);
      state.term.resizeObs = obs;
    }
  }

  function mountHistoricalXterm(rawText) {
    if (state.term.resizeObs) {
      state.term.resizeObs.disconnect();
      state.term.resizeObs = null;
    }
    if (state.term.xterm) {
      state.term.xterm.dispose();
      state.term.xterm = null;
      state.term.fitAddon = null;
    }
    const host = document.getElementById("xterm-host");
    if (!host || !window.Terminal) return false;

    const term = new window.Terminal({
      disableStdin: true,
      cursorBlink: false,
      fontSize: 12,
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      theme: { background: "#13151d", foreground: "#d8dee9" },
      convertEol: false,
      scrollback: 5000,
    });
    const fitAddon = window.FitAddon ? new window.FitAddon.FitAddon() : null;
    if (fitAddon) term.loadAddon(fitAddon);
    term.open(host);
    if (fitAddon) fitAddon.fit();

    term.attachCustomKeyEventHandler((ev) => {
      if (ev.type !== "keydown") return true;
      const key = ev.key.toLowerCase();
      if ((ev.ctrlKey || ev.metaKey) && key === "c" && (ev.shiftKey || term.hasSelection())) {
        const sel = term.getSelection();
        if (sel) {
          ev.preventDefault();
          ev.stopPropagation();
          copyText(sel).then((ok) => {
            showToast(ok ? "Copied selection" : "Copy failed");
          });
        }
        return false;
      }
      return true;
    });

    state.term.xterm = term;
    state.term.fitAddon = fitAddon;

    const cleaned = String(rawText ?? "").replace(MOUSE_TRACKING_RE, "");
    term.write(cleaned, () => {
      if (state.term.autoScroll) term.scrollToBottom();
    });

    if (window.ResizeObserver && fitAddon) {
      const obs = new ResizeObserver(() => {
        try { fitAddon.fit(); } catch {}
      });
      obs.observe(host);
      state.term.resizeObs = obs;
    }
    return true;
  }

  async function showJobResult() {
    const t = state.term;
    teardownTermSocket();
    t.view = "result";
    const res = await api(
      `/api/pipelines/${encodeURIComponent(t.pipeline)}/stages/${encodeURIComponent(t.stage)}/jobs/${encodeURIComponent(t.job)}/result`
    );
    t.result = res.ok && res.data ? res.data : { missing: true };
    render();
  }

  async function fetchJobLogs() {
    const { pipeline, stage, job, logQuery } = state.term;
    if (!pipeline || !stage || !job) return;
    const wantRaw = !logQuery.trim();
    const qs = wantRaw ? "?raw=1" : `?q=${encodeURIComponent(logQuery)}`;
    const res = await api(
      `/api/pipelines/${encodeURIComponent(pipeline)}/stages/${encodeURIComponent(stage)}/jobs/${encodeURIComponent(job)}/logs${qs}`
    );
    if (res.ok && res.data) {
      const content = res.data.content || "";
      state.term.logHasRaw = wantRaw && content.length > 0;
      state.term.logContent = content || "(empty log)";
    } else {
      state.term.logHasRaw = false;
      state.term.logContent = res.data?.detail || "No logs available for this job yet.";
    }
  }

  function maybeFollowActiveJob() {
    if (!state.term.open || !state.term.followActive || !state.term.pipeline) return;
    const p = state.pipelines.find((x) => x.name === state.term.pipeline);
    if (!p) return;
    for (const st of p.stages) {
      for (const jb of st.jobs) {
        if (jb.status === "RUNNING" || jb.status === "WAIT") {
          if (st.name !== state.term.stage || jb.name !== state.term.job) {
            openJobTerminal(p.name, st.name, jb.name, true);
          }
          return;
        }
      }
    }
  }

  // -- Editor helpers ----------------------------------------------------

  function initNewEditor() {
    state.editor = {
      isNew: true,
      originalName: null,
      name: "",
      secrets: [],
      timeoutMinutes: 60,
      scheduleCron: "0 9 * * *",
      scheduleEnabled: false,
      stages: [
        {
          name: "build",
          jobs: [{ name: "compile", scriptText: "echo \"hello from sandfab\"", inputsText: "" }],
        },
      ],
      selectedStageIdx: 0,
      selectedJobIdx: 0,
      openStageMenu: null,
      railScrollTop: 0,
      railRevealPending: false,
      isActive: false,
      dirty: false,
      error: "",
      yamlModal: null,
    };
  }

  // Job inputs: null = default (previous stage), [] = none, else stage/job list.
  function inputsToText(inputs) {
    if (!Array.isArray(inputs)) return "";
    return inputs.length ? inputs.join(", ") : "none";
  }

  function textToInputs(text) {
    const value = (text || "").trim();
    if (!value) return null;
    if (value.toLowerCase() === "none") return [];
    return value.split(/[\s,]+/).filter(Boolean);
  }

  // Definition JSON -> editor state. Shared by loadEditor and YAML Apply
  // so Apply (Q12) is exactly the load mapping, dirty flag aside.
  function definitionToEditorState(d, base) {
    const stages = d.stages.map((stName) => ({
      name: stName,
      jobs: d.jobs
        .filter((j) => j.stage === stName)
        .map((j) => ({
          name: j.name,
          scriptText: (j.script || []).join("\n"),
          inputsText: inputsToText(j.inputs),
        })),
    }));
    return {
      isNew: base.isNew,
      originalName: base.originalName,
      name: d.name,
      secrets: Array.isArray(d.secrets) ? d.secrets : [],
      timeoutMinutes: Number.isInteger(d.timeout) && d.timeout > 0
        ? Math.max(1, Math.ceil(d.timeout / 60))
        : 60,
      scheduleCron: d.schedule?.cron || "0 9 * * *",
      scheduleEnabled: d.schedule?.enabled === true,
      stages,
      selectedStageIdx: 0,
      selectedJobIdx: 0,
      openStageMenu: null,
      railScrollTop: 0,
      railRevealPending: false,
      isActive: base.isActive,
      dirty: base.dirty,
      error: "",
      yamlModal: null,
    };
  }

  async function loadEditor(name) {
    const res = await api(`/api/pipelines/${encodeURIComponent(name)}`);
    if (!res.ok || !res.data) {
      showToast(res.data?.detail || `Pipeline '${name}' not found`);
      navigate("/pipelines");
      return;
    }
    const d = res.data;
    state.editor = definitionToEditorState(d, {
      isNew: false,
      originalName: d.name,
      isActive: Boolean(d.is_active),
      dirty: false,
    });
  }

  function syncSelectedJobFromForm() {
    const ed = state.editor;
    const stage = ed.stages[ed.selectedStageIdx];
    const job = stage && stage.jobs[ed.selectedJobIdx];
    if (!job) return;
    const nameInput = document.getElementById("ed-job-name");
    const stageSelect = document.getElementById("ed-job-stage");
    const scriptArea = document.getElementById("ed-job-script");
    const inputsInput = document.getElementById("ed-job-inputs");
    if (nameInput) job.name = nameInput.value.trim();
    if (scriptArea) job.scriptText = scriptArea.value;
    if (inputsInput) job.inputsText = inputsInput.value.trim();
    if (stageSelect) {
      const targetIdx = Number(stageSelect.value);
      if (!Number.isNaN(targetIdx) && targetIdx !== ed.selectedStageIdx && ed.stages[targetIdx]) {
        if (ed.stages[targetIdx].jobs.length >= 5) {
          ed.error = `Stage '${ed.stages[targetIdx].name}' already has 5 jobs (max).`;
          return;
        }
        stage.jobs.splice(ed.selectedJobIdx, 1);
        ed.stages[targetIdx].jobs.push(job);
        ed.selectedStageIdx = targetIdx;
        ed.selectedJobIdx = ed.stages[targetIdx].jobs.length - 1;
        ed.railRevealPending = true;
      }
    }
  }

  // Editor state -> PipelinePayload JSON. Shared by Save and YAML generate
  // so the modal shows exactly what Save would persist (Q1/Q15).
  function buildEditorPayload() {
    syncSelectedJobFromForm();
    const ed = state.editor;

    const nameEl = document.getElementById("ed-pipe-name");
    if (nameEl) ed.name = nameEl.value.trim();
    const cronEl = document.getElementById("ed-schedule-cron");
    const enabledEl = document.getElementById("ed-schedule-enabled");
    const timeoutEl = document.getElementById("ed-timeout-minutes");
    const timeoutMinutes = timeoutEl ? Number(timeoutEl.value) : ed.timeoutMinutes;
    const timeoutSeconds = Math.round(timeoutMinutes * 60);
    ed.timeoutMinutes = timeoutMinutes;
    const scheduleCron = cronEl ? cronEl.value.trim() : ed.scheduleCron;
    ed.scheduleCron = scheduleCron;
    ed.scheduleEnabled = enabledEl ? enabledEl.checked : ed.scheduleEnabled;

    const secrets = Array.isArray(ed.secrets) ? ed.secrets : [];

    const stages = ed.stages.map((s) => s.name.trim());
    const jobs = [];
    for (const st of ed.stages) {
      for (const jb of st.jobs) {
        const script = jb.scriptText
          .split("\n")
          .map((l) => l.trimEnd())
          .filter((l) => l.trim() !== "");
        jobs.push({
          name: jb.name.trim(),
          stage: st.name.trim(),
          script,
          inputs: textToInputs(jb.inputsText),
        });
      }
    }

    return {
      name: ed.name,
      stages,
      jobs,
      secrets,
      timeout: timeoutSeconds,
      schedule: scheduleCron ? { cron: scheduleCron, enabled: ed.scheduleEnabled } : null,
    };
  }

  async function saveEditor() {
    const ed = state.editor;
    ed.error = "";
    const payload = buildEditorPayload();
    const url = ed.isNew
      ? "/api/pipelines"
      : `/api/pipelines/${encodeURIComponent(ed.originalName)}`;
    const method = ed.isNew ? "POST" : "PUT";

    const res = await api(url, { method, body: JSON.stringify(payload) });
    if (!res.ok) {
      ed.error = typeof res.data?.detail === "string"
        ? res.data.detail
        : JSON.stringify(res.data?.detail || "Validation failed");
      render();
      return;
    }
    ed.dirty = false;
    showToast(ed.isNew ? `Created ${ed.name}` : `Saved ${ed.name}`);
    navigate("/pipelines");
  }

  // -- pipeline.yml modal (show/edit YAML, Apply only; Save persists) ----

  async function openYamlModal() {
    const ed = state.editor;
    const payload = buildEditorPayload();
    const modal = { text: "", originalText: "", error: "", loading: true };
    ed.yamlModal = modal;
    render();
    const res = await api("/api/pipeline-yaml/generate", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (state.editor !== ed || ed.yamlModal !== modal) return;
    if (!res.ok) {
      ed.yamlModal = null;
      ed.error = typeof res.data?.detail === "string"
        ? res.data.detail
        : "Could not generate pipeline.yml";
      render();
      return;
    }
    const text = res.data?.yaml || "";
    modal.text = text;
    modal.originalText = text;
    modal.loading = false;
    render();
  }

  function closeYamlModal() {
    const ed = state.editor;
    const modal = ed.yamlModal;
    if (!modal) return;
    const textarea = document.getElementById("ed-yaml-text");
    const current = textarea ? textarea.value : modal.text;
    if (!modal.loading
      && current !== modal.originalText
      && !window.confirm("Discard edited pipeline.yml?")) {
      return;
    }
    ed.yamlModal = null;
    render();
  }

  async function applyYamlModal() {
    const ed = state.editor;
    const modal = ed.yamlModal;
    if (!modal) return;
    const textarea = document.getElementById("ed-yaml-text");
    if (textarea) modal.text = textarea.value;
    const res = await api("/api/pipeline-yaml/validate", {
      method: "POST",
      body: JSON.stringify({ yaml: modal.text }),
    });
    if (state.editor !== ed || ed.yamlModal !== modal) return;
    if (!res.ok) {
      modal.error = typeof res.data?.detail === "string"
        ? res.data.detail
        : "Validation failed";
      render();
      return;
    }
    state.editor = definitionToEditorState(res.data, {
      isNew: ed.isNew,
      originalName: ed.originalName,
      isActive: ed.isActive,
      dirty: true,
    });
    render();
  }

  async function copyYamlModal() {
    const textarea = document.getElementById("ed-yaml-text");
    const text = textarea ? textarea.value : (state.editor.yamlModal?.text || "");
    const ok = await copyText(text);
    showToast(ok ? "Copied pipeline.yml" : "Copy failed");
  }

  // -- Renderers ---------------------------------------------------------

  function renderDashboardHtml() {
    const k = state.kpis;
    const pills = [
      ["all", `All (${k.total})`],
      ["running", `Running (${k.running})`],
      ["paused", `Paused (${k.paused})`],
      ["failed", `Failed (${k.failed})`],
      ["passed", `Passed (${k.passed})`],
      ["idle", `Idle (${k.idle})`],
    ];

    const rowsHtml = state.pipelines.length
      ? state.pipelines.map((p) => {
          const isSel = state.term.open && state.term.pipeline === p.name;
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

  function renderTerminalHtml() {
    const t = state.term;
    if (!t.open) return "";
    const meta = findJobMeta(t.pipeline, t.stage, t.job);
    const p = meta?.pipeline || state.pipelines.find((x) => x.name === t.pipeline);
    const jobStatus = meta?.job?.status || "PENDING";
    const workDir = meta?.job?.work_dir || "";

    const options = [];
    if (p) {
      p.stages.forEach((st, sIdx) => {
        st.jobs.forEach((jb) => {
          const val = `${st.name}::${jb.name}`;
          const sel = st.name === t.stage && jb.name === t.job ? "selected" : "";
          const num = String(sIdx + 1).padStart(2, "0");
          options.push(`<option value="${esc(val)}" ${sel}>${num} ${esc(st.name)} / ${esc(jb.name)} (${esc(jb.status)})</option>`);
        });
      });
    }

    return `
      <section class="bf-term" aria-label="Job terminal">
        <div class="bf-term-head">
          <div>
            <strong>&gt;_ Job terminal</strong>
            <span class="bf-badge ${jobStatus === "RUNNING" ? "st-running" : jobStatus === "FAILED" ? "st-failed" : jobStatus === "SUCCESS" ? "st-passed" : "st-paused"}" style="margin-left:8px;">${esc(jobStatus)}</span>
            <span class="bf-sm" style="margin-left:8px;">${esc(t.pipeline)} / ${esc(t.stage)} / ${esc(t.job)}</span>
            ${meta?.job?.reused ? `<span class="bf-badge st-paused" style="margin-left:8px;" title="Result kept from the previous run">reused</span>` : ""}
            ${(meta?.job?.warnings || []).map((w) => `<span class="bf-badge st-paused" style="margin-left:8px;">&#9888; ${esc(w)}</span>`).join("")}
            ${meta?.job?.error ? `<span class="bf-badge st-failed" style="margin-left:8px;">${esc(meta.job.error)}</span>` : ""}
          </div>
          <div class="bf-actions bf-wrap">
            <button class="bf-pill ${t.followActive ? "bf-pill-green" : ""}" id="btn-follow">
              &#9679; ${t.followActive ? "Following active job" : "Follow active job"}
            </button>
            <button class="bf-btn bf-btn-sm" id="btn-close-term">Close</button>
          </div>
        </div>

        <div class="bf-term-bar">
          <div class="bf-actions bf-wrap">
            <span class="bf-sm">Job:</span>
            <select class="bf-select" id="term-job-select">${options.join("")}</select>
          </div>
          <div class="bf-actions bf-wrap">
            <button class="bf-pill ${t.view === "result" ? "bf-pill-active" : ""}" id="btn-term-view" title="Switch between the terminal and the job's result.md">${t.view === "result" ? "Show terminal" : "Show result"}</button>
            ${t.mode === "log" && t.view === "terminal" ? `<input type="search" class="bf-search" style="max-width:180px;padding:3px 8px;" id="term-log-search" placeholder="Search logs..." value="${esc(t.logQuery)}" />` : ""}
            <button class="bf-pill" id="btn-copy-term" title="Copy selected text, or all output if nothing is selected">Copy</button>
            <button class="bf-pill ${t.autoScroll ? "bf-pill-active" : ""}" id="btn-autoscroll">Auto-scroll: ${t.autoScroll ? "On" : "Off"}</button>
          </div>
        </div>

        <div id="term-body-slot">
          ${t.view === "result" ? renderJobResult(t.result)
            : t.mode === "live" || (t.logHasRaw && !t.logQuery.trim() && window.Terminal)
            ? `<div class="bf-term-viewport" id="xterm-host"></div>`
            : `<pre class="bf-log-pre" id="log-pre">${esc(t.logContent)}</pre>`
          }
        </div>

        <div class="bf-term-foot">
          <span class="bf-mono">${esc(workDir)}</span>
          <span class="${t.mode === "live" ? "st-passed" : ""}">
            ${t.mode === "live" ? "&#9679; Live PTY (xterm.js) &middot; Interactive stdin enabled" : "Historical console.log"}
          </span>
        </div>
      </section>
    `;
  }

  function renderJobResult(result) {
    if (!result) return `<div class="bf-empty">Loading result...</div>`;
    if (result.missing) return `<div class="bf-empty">No result.md yet. It is written when the job ends.</div>`;
    return `<pre class="bf-log-pre" id="log-pre">${esc(result.content)}</pre>`;
  }

  function renderTerminalBodyOnly() {
    if (state.term.view === "result") return;
    const slot = document.getElementById("term-body-slot");
    if (!slot) return;
    const t = state.term;
    if (t.mode === "log" && t.logHasRaw && !t.logQuery.trim() && window.Terminal) {
      slot.innerHTML = `<div class="bf-term-viewport" id="xterm-host"></div>`;
      mountHistoricalXterm(t.logContent);
    } else {
      if (t.resizeObs) {
        t.resizeObs.disconnect();
        t.resizeObs = null;
      }
      if (t.xterm) {
        t.xterm.dispose();
        t.xterm = null;
        t.fitAddon = null;
      }
      let pre = document.getElementById("log-pre");
      if (!pre) {
        slot.innerHTML = `<pre class="bf-log-pre" id="log-pre"></pre>`;
        pre = document.getElementById("log-pre");
      }
      if (pre) pre.textContent = t.logContent;
    }
  }

  function renderDashboardTableOnly() {
    const k = state.kpis;
    const kpiBar = document.getElementById("kpi-bar");
    if (kpiBar) {
      kpiBar.innerHTML = `
        <div class="bf-kpi"><div class="bf-kpi-label">Total</div><div class="bf-kpi-val">${k.total}</div></div>
        <div class="bf-kpi"><div class="bf-kpi-label">Running</div><div class="bf-kpi-val st-running">${k.running}</div></div>
        <div class="bf-kpi"><div class="bf-kpi-label">Paused</div><div class="bf-kpi-val st-paused">${k.paused}</div></div>
        <div class="bf-kpi"><div class="bf-kpi-label">Failed</div><div class="bf-kpi-val st-failed">${k.failed}</div></div>
      `;
    }
    const pillsEl = document.getElementById("filter-pills");
    if (pillsEl) {
      const pills = [
        ["all", `All (${k.total})`],
        ["running", `Running (${k.running})`],
        ["paused", `Paused (${k.paused})`],
        ["failed", `Failed (${k.failed})`],
        ["passed", `Passed (${k.passed})`],
        ["idle", `Idle (${k.idle})`],
      ];
      pillsEl.innerHTML = pills
        .map(([val, lbl]) => `<button class="bf-pill ${state.statusFilter === val ? "bf-pill-active" : ""}" data-filter="${val}">${lbl}</button>`)
        .join("");
    }
    const tbody = document.getElementById("pipeline-tbody");
    if (tbody) {
      // Re-render only tbody so active xterm instance is never disturbed!
      const tmp = document.createElement("div");
      tmp.innerHTML = renderDashboardHtml();
      const freshTbody = tmp.querySelector("#pipeline-tbody");
      if (freshTbody) tbody.innerHTML = freshTbody.innerHTML;
    }
  }

  function renderEditorHtml() {
    const ed = state.editor;
    const curStage = ed.stages[ed.selectedStageIdx] || null;
    const curJob = curStage && curStage.jobs[ed.selectedJobIdx] ? curStage.jobs[ed.selectedJobIdx] : null;

    const stagesHtml = ed.stages.map((st, sIdx) => {
      const num = String(sIdx + 1).padStart(2, "0");
      const menuOpen = ed.openStageMenu === sIdx;
      const arrow = sIdx < ed.stages.length - 1 ? `<div class="ed-arrow" aria-hidden="true">&#8595;</div>` : "";
      const jobsHtml = st.jobs.map((jb, jIdx) => {
        const sel = sIdx === ed.selectedStageIdx && jIdx === ed.selectedJobIdx;
        const firstLine = (jb.scriptText || "").split("\n").find((l) => l.trim()) || "(empty)";
        return `
          <div class="ed-job ${sel ? "ed-job-sel" : ""}" data-select-job="${sIdx}:${jIdx}">
            <strong>${esc(jb.name || "(unnamed)")}</strong>
            <div class="bf-mono bf-sm">$ ${esc(firstLine)}</div>
          </div>
        `;
      }).join("");

      return `
        <div class="ed-stage" data-stage-card="${sIdx}">
          <div class="ed-stage-top">
            <span><span class="st-num">${num}</span> <strong>${esc(st.name)}</strong></span>
            <span class="bf-actions">
              <button class="bf-btn bf-btn-xs" data-stage-up="${sIdx}" ${sIdx === 0 ? "disabled" : ""}>&uarr;</button>
              <button class="bf-btn bf-btn-xs" data-stage-down="${sIdx}" ${sIdx === ed.stages.length - 1 ? "disabled" : ""}>&darr;</button>
              <span class="menu-wrap">
                <button class="bf-btn bf-btn-xs ${menuOpen ? "bf-btn-blue" : ""}" data-stage-menu="${sIdx}">&ctdot;</button>
                ${menuOpen ? `
                  <div class="menu-pop">
                    <button class="menu-item" data-stage-rename="${sIdx}">Rename stage</button>
                    <button class="menu-item st-failed" data-stage-delete="${sIdx}" ${ed.stages.length <= 1 ? "disabled" : ""}>Delete stage</button>
                  </div>
                ` : ""}
              </span>
            </span>
          </div>
          ${jobsHtml}
          <button class="bf-btn bf-btn-xs" style="align-self:flex-start;" data-add-job="${sIdx}" ${st.jobs.length >= 5 ? "disabled" : ""}>+ Add job (${st.jobs.length}/5)</button>
        </div>
        ${arrow}
      `;
    }).join("");

    return `
      <div class="bf-shell">
        <header class="bf-head">
          <div>
            <div class="bf-sm"><a href="/pipelines" id="ed-back-link" style="color:inherit;">&larr; Pipelines</a> / ${ed.isNew ? "New" : `${esc(ed.originalName)} / Edit`}</div>
            <h2 class="bf-title">${ed.isNew ? "Create pipeline" : `Edit pipeline: ${esc(ed.originalName)}`}</h2>
          </div>
          <div class="bf-actions bf-wrap">
            ${ed.dirty ? `<span class="bf-pill bf-pill-active">&#9679; Unsaved changes</span>` : ""}
            <button class="bf-btn" id="ed-show-yaml">Show pipeline.yml</button>
            <button class="bf-btn" id="ed-cancel">Cancel</button>
            <button class="bf-btn bf-btn-primary" id="ed-save">Save pipeline</button>
          </div>
        </header>

        ${ed.isActive ? `<div class="ed-banner"><strong>Active run notice:</strong> <code>${esc(ed.originalName)}</code> is currently active. Saved changes apply to the next run.</div>` : ""}
        ${ed.error ? `<div class="ed-error">${esc(ed.error)}</div>` : ""}

        <div class="ed-meta">
          <div>
            <div class="ed-label">Pipeline name ${ed.isActive ? `<span class="bf-sm">(cannot rename while active)</span>` : ""}</div>
            <input class="ed-input" id="ed-pipe-name" value="${esc(ed.name)}" placeholder="my-pipeline" ${ed.isActive ? "readonly" : ""} />
          </div>
          <div>
            <div class="ed-label">Cron schedule</div>
            <input class="ed-input" id="ed-schedule-cron" value="${esc(ed.scheduleCron)}" placeholder="0 9 * * *" />
            <div class="bf-sm">UTC; fields are minute, hour, day-of-month, month, day-of-week. Leave blank to disable scheduling. Default: <code>0 9 * * *</code> (daily at 09:00).</div>
            <div class="ed-schedule-row"><input id="ed-schedule-enabled" type="checkbox" ${ed.scheduleEnabled ? "checked" : ""} /><label class="ed-label" for="ed-schedule-enabled">Enabled</label></div>
          </div>
          <div>
            <div class="ed-label">Run timeout (minutes)</div>
            <input class="ed-input" id="ed-timeout-minutes" type="number" min="1" step="1" value="${esc(ed.timeoutMinutes)}" />
            <div class="bf-sm">The pipeline is marked timed out if it runs longer than this limit.</div>
          </div>
        </div>

        <div class="ed-grid">
          <aside class="ed-rail" aria-label="Vertical pipeline stages">
            <div class="ed-stage-top">
              <strong>Stages (top &rarr; bottom)</strong>
              <button class="bf-btn bf-btn-sm" id="ed-add-stage">+ Stage</button>
            </div>
            <div class="ed-rail-list">
              ${stagesHtml}
            </div>
          </aside>

          <section class="ed-main" aria-label="Edit selected job">
            ${curJob ? `
              <div>
                <strong>Edit job: ${esc(curJob.name || "(unnamed)")}</strong>
                <div class="bf-sm">Stage ${String(ed.selectedStageIdx + 1).padStart(2, "0")} &middot; ${esc(curStage.name)}</div>
              </div>
              <div class="ed-row-2">
                <div>
                  <div class="ed-label">Job name <span class="bf-sm">(letters, digits, . _ -)</span></div>
                  <input class="ed-input" id="ed-job-name" value="${esc(curJob.name)}" />
                </div>
                <div>
                  <div class="ed-label">Stage</div>
                  <select class="bf-select" id="ed-job-stage" style="width:100%;padding:6px 8px;">
                    ${ed.stages.map((s, idx) =>
                      `<option value="${idx}" ${idx === ed.selectedStageIdx ? "selected" : ""}>${String(idx + 1).padStart(2, "0")} ${esc(s.name)}</option>`
                    ).join("")}
                  </select>
                </div>
              </div>
              <div>
                <div class="ed-label">Script <span class="bf-sm">(runs sequentially with bash -e in the job directory)</span></div>
                <textarea class="ed-textarea" id="ed-job-script">${esc(curJob.scriptText)}</textarea>
              </div>
              <div>
                <div class="ed-label">Inputs <span class="bf-sm">(blank = previous stage's results; stage/job list, comma separated; "none" = no inputs)</span></div>
                <input class="ed-input" id="ed-job-inputs" value="${esc(curJob.inputsText)}" placeholder="previous stage" />
              </div>
              <div class="ed-foot">
                <button class="bf-btn bf-btn-danger" id="ed-delete-job" ${curStage.jobs.length <= 1 ? "disabled title='Stage must have at least 1 job'" : ""}>Delete job</button>
                <button class="bf-btn bf-btn-primary" id="ed-apply-job">Apply changes</button>
              </div>
            ` : `<div class="bf-empty">Select a job on the left to edit it.</div>`}
          </section>
        </div>

        ${ed.yamlModal ? `
        <div class="ed-modal-backdrop" id="ed-yaml-backdrop">
          <div class="ed-modal" role="dialog" aria-modal="true" aria-label="pipeline.yml">
            <div class="ed-modal-head">
              <strong>pipeline.yml</strong>
              <span class="bf-sm">Edit or paste a whole pipeline definition, then Apply. Nothing is saved until you press Save pipeline.</span>
            </div>
            ${ed.yamlModal.error ? `<div class="ed-error ed-modal-error">${esc(ed.yamlModal.error)}</div>` : ""}
            <textarea class="ed-textarea ed-yaml-textarea" id="ed-yaml-text" spellcheck="false">${esc(ed.yamlModal.loading ? "Generating pipeline.yml..." : ed.yamlModal.text)}</textarea>
            <div class="ed-modal-foot">
              <button class="bf-btn bf-btn-sm" id="ed-yaml-copy">Copy YAML</button>
              <span class="ed-modal-spacer"></span>
              <button class="bf-btn" id="ed-yaml-cancel">Cancel</button>
              <button class="bf-btn bf-btn-primary" id="ed-yaml-apply" ${ed.yamlModal.loading ? "disabled" : ""}>Apply YAML</button>
            </div>
          </div>
        </div>` : ""}
      </div>
    `;
  }

  // -- Interactive container shells (Sandfab Terminals view) --------------

  async function loadShells(autoCreate = false) {
    const res = await api("/api/terminals");
    if (res.ok && res.data && Array.isArray(res.data.terminals)) {
      state.shells.list = res.data.terminals;
    }
    if (autoCreate && state.shells.list.length === 0) {
      const created = await api("/api/terminals", { method: "POST", body: JSON.stringify({}) });
      if (created.ok && created.data) {
        state.shells.list = [created.data];
      }
    }
    if (!state.shells.list.some((s) => s.id === state.shells.activeId)) {
      state.shells.activeId = state.shells.list.length ? state.shells.list[0].id : null;
    }
  }

  function detachShellClient() {
    const sh = state.shells;
    if (sh.ws) {
      try { sh.ws.close(); } catch {}
      sh.ws = null;
    }
    if (sh.resizeObs) {
      sh.resizeObs.disconnect();
      sh.resizeObs = null;
    }
    if (sh.xterm) {
      sh.xterm.dispose();
      sh.xterm = null;
      sh.fitAddon = null;
    }
  }

  function updateShellStatusUI() {
    const pill = document.getElementById("sf-shell-pill");
    const restartBtn = document.getElementById("sf-shell-restart");
    const st = state.shells.status;
    if (pill) {
      const map = {
        connected: ["sf-shell-pill-ok", "&#9679; Connected"],
        connecting: ["sf-shell-pill-wait", "&#9679; Connecting"],
        exited: ["sf-shell-pill-exit", "&#9679; Exited"],
        disconnected: ["sf-shell-pill-off", "&#9679; Disconnected"],
      };
      const [cls, label] = map[st] || map.disconnected;
      pill.className = `sf-shell-pill ${cls}`;
      pill.innerHTML = label;
    }
    if (restartBtn) {
      restartBtn.style.display = (st === "exited" || st === "disconnected") ? "" : "none";
    }
  }

  function attachActiveShell() {
    detachShellClient();
    const active = state.shells.list.find((s) => s.id === state.shells.activeId);
    if (!active) {
      state.shells.status = "disconnected";
      return;
    }
    const host = document.getElementById("sf-shell-xterm");
    if (!host || !window.Terminal) return;

    const term = new window.Terminal({
      cursorBlink: true,
      fontSize: 13,
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      theme: { background: "#0b1024", foreground: "#e2e8f0", cursor: "#e2e8f0" },
      convertEol: false,
      scrollback: 5000,
    });
    const fitAddon = window.FitAddon ? new window.FitAddon.FitAddon() : null;
    if (fitAddon) term.loadAddon(fitAddon);
    term.open(host);
    if (fitAddon) fitAddon.fit();
    watchTerminalAppControl(host, term);

    state.shells.xterm = term;
    state.shells.fitAddon = fitAddon;
    state.shells.status = active.status === "exited" ? "exited" : "connecting";
    updateShellStatusUI();

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}/ws/terminals/${encodeURIComponent(active.id)}`;
    const ws = new WebSocket(wsUrl);
    state.shells.ws = ws;

    term.attachCustomKeyEventHandler((ev) => {
      if (ev.type !== "keydown") return true;
      const key = ev.key.toLowerCase();
      if ((ev.ctrlKey || ev.metaKey) && key === "c" && (ev.shiftKey || term.hasSelection())) {
        const sel = term.getSelection();
        if (sel) {
          ev.preventDefault();
          ev.stopPropagation();
          copyText(sel).then((ok) => {
            showToast(ok ? "Copied selection" : "Copy failed");
            term.focus();
          });
        }
        return false;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && key === "v") {
        ev.preventDefault();
        if (navigator.clipboard && navigator.clipboard.readText) {
          navigator.clipboard.readText().then((txt) => {
            if (txt && ws.readyState === WebSocket.OPEN) {
              ws.send(JSON.stringify({ type: "input", data: txt }));
            }
          }).catch(() => {});
        }
        return false;
      }
      return true;
    });

    const sendResize = () => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "resize", rows: term.rows, cols: term.cols }));
      }
    };

    ws.onopen = () => {
      if (state.shells.ws !== ws) return;
      state.shells.status = "connected";
      updateShellStatusUI();
      sendResize();
      term.focus();
    };
    ws.onmessage = (ev) => {
      if (state.shells.ws !== ws) return;
      if (typeof ev.data === "string") {
        term.write(ev.data);
      }
    };
    ws.onclose = async () => {
      if (state.shells.ws !== ws) return;
      await loadShells(false);
      const cur = state.shells.list.find((s) => s.id === active.id);
      state.shells.status = cur && cur.status === "exited" ? "exited" : "disconnected";
      updateShellStatusUI();
    };

    term.onData((data) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "input", data }));
      }
    });

    if (typeof ResizeObserver !== "undefined") {
      const obs = new ResizeObserver(() => {
        if (fitAddon) fitAddon.fit();
        sendResize();
      });
      obs.observe(host);
      state.shells.resizeObs = obs;
    }
  }

  async function createShell() {
    const res = await api("/api/terminals", { method: "POST", body: JSON.stringify({}) });
    if (!res.ok) {
      showToast(res.data?.detail || "Failed to create terminal");
      return;
    }
    state.shells.list.push(res.data);
    state.shells.activeId = res.data.id;
    render();
    attachActiveShell();
  }

  function selectShell(sessionId) {
    if (state.shells.activeId === sessionId) return;
    state.shells.activeId = sessionId;
    render();
    attachActiveShell();
  }

  async function closeShell(sessionId) {
    const idx = state.shells.list.findIndex((s) => s.id === sessionId);
    const res = await api(`/api/terminals/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
    if (!res.ok) {
      showToast(res.data?.detail || "Failed to close terminal");
      return;
    }
    state.shells.list = state.shells.list.filter((s) => s.id !== sessionId);
    if (state.shells.activeId === sessionId) {
      detachShellClient();
      const next = state.shells.list[Math.min(idx, state.shells.list.length - 1)] || null;
      state.shells.activeId = next ? next.id : null;
    }
    render();
    if (state.shells.activeId) attachActiveShell();
  }

  async function renameShell(sessionId) {
    const cur = state.shells.list.find((s) => s.id === sessionId);
    if (!cur) return;
    const next = window.prompt("Rename terminal tab:", cur.name);
    if (!next || !next.trim() || next.trim() === cur.name) return;
    const res = await api(`/api/terminals/${encodeURIComponent(sessionId)}`, {
      method: "PATCH",
      body: JSON.stringify({ name: next.trim() }),
    });
    if (!res.ok) {
      showToast(res.data?.detail || "Rename failed");
      return;
    }
    cur.name = res.data.name;
    // Update labels in DOM without disrupting live xterm.
    const tabLabel = document.querySelector(`[data-shell-label="${CSS.escape(sessionId)}"]`);
    if (tabLabel) tabLabel.textContent = cur.name;
    const headName = document.getElementById("sf-shell-active-name");
    if (headName && state.shells.activeId === sessionId) headName.textContent = cur.name;
  }

  async function restartShell(sessionId) {
    const res = await api(`/api/terminals/${encodeURIComponent(sessionId)}/restart`, { method: "POST" });
    if (!res.ok) {
      showToast(res.data?.detail || "Restart failed");
      return;
    }
    const idx = state.shells.list.findIndex((s) => s.id === sessionId);
    if (idx >= 0) state.shells.list[idx] = res.data;
    attachActiveShell();
  }

  function renderLayoutHtml(contentHtml) {
    const isPipes = state.view === "dashboard" || state.view === "editor";
    const isTerms = state.view === "terminals";
    const isAnalytics = state.view === "analytics";
    const crumb = isTerms
      ? "Terminals"
      : isAnalytics
        ? "Analytics"
        : state.view === "editor"
          ? `Pipelines / ${state.editor.isNew ? "New" : esc(state.editor.originalName)}`
          : "Pipelines";

    return `
      <aside class="sf-sidebar" aria-label="Primary navigation">
        <div>
          <div class="sf-sidebar-brand">
            <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true">
              <polygon points="12,2 21,7 21,17 12,22 3,17 3,7" fill="none" stroke="currentColor" stroke-width="2"/>
              <circle cx="12" cy="12" r="3" fill="currentColor"/>
            </svg>
            <span>Sandfab</span>
          </div>
          <nav class="sf-nav">
            <a href="/pipelines" class="sf-nav-item ${isPipes ? "active" : ""}" data-nav="/pipelines">
              <span class="sf-nav-icon">&#8883;</span>
              <span>Pipelines</span>
            </a>
            <a href="/terminals" class="sf-nav-item ${isTerms ? "active" : ""}" data-nav="/terminals">
              <span class="sf-nav-icon">&gt;_</span>
              <span>Terminals</span>
            </a>
            <a href="/analytics" class="sf-nav-item ${isAnalytics ? "active" : ""}" data-nav="/analytics">
              <span class="sf-nav-icon">&#9783;</span>
              <span>Analytics</span>
            </a>
          </nav>
        </div>
        <div class="sf-sidebar-foot" id="sidebar-sse-status">
          <span class="sf-dot ${state.sseConnected ? "sf-dot-ok" : "sf-dot-warn"}"></span>
          <span>${state.sseConnected ? "Connected" : "Connecting&hellip;"}</span>
        </div>
      </aside>
      <div class="sf-main">
        <div class="sf-topbar">
          <span>Workspace</span>
          <span>/</span>
          <strong>${crumb}</strong>
        </div>
        <main class="sf-content">
          ${contentHtml}
        </main>
      </div>
    `;
  }

  function renderTerminalsHtml() {
    const sh = state.shells;
    const active = sh.list.find((s) => s.id === sh.activeId) || null;
    const statusMap = {
      connected: ["sf-shell-pill-ok", "&#9679; Connected"],
      connecting: ["sf-shell-pill-wait", "&#9679; Connecting"],
      exited: ["sf-shell-pill-exit", "&#9679; Exited"],
      disconnected: ["sf-shell-pill-off", "&#9679; Disconnected"],
    };
    const [pillCls, pillLabel] = statusMap[sh.status] || statusMap.disconnected;

    return `
      <div class="sf-page-head">
        <h1 class="sf-page-title">Terminals</h1>
        <p class="sf-page-sub">Open an interactive shell in the Sandfab environment (e.g. authenticate CLIs, edit files, or debug).</p>
      </div>

      <div class="sf-term-tabs" role="tablist" aria-label="Terminal instances">
        ${sh.list.map((s) => `
          <div class="sf-term-tab ${s.id === sh.activeId ? "active" : ""}" role="tab" aria-selected="${s.id === sh.activeId}" data-shell-select="${esc(s.id)}" title="Double-click to rename">
            <span class="bf-mono">&gt;_</span>
            <span data-shell-label="${esc(s.id)}">${esc(s.name)}</span>
            <button class="sf-term-tab-close" data-shell-close="${esc(s.id)}" title="Close terminal" aria-label="Close ${esc(s.name)}">&times;</button>
          </div>
        `).join("")}
        <button class="sf-term-add" id="sf-shell-add" title="New terminal instance" aria-label="New terminal">+</button>
      </div>

      ${active ? `
        <section class="sf-shell-card" id="sf-shell-card" aria-label="Interactive terminal">
          <div class="sf-shell-head">
            <div class="sf-shell-meta">
              <span class="bf-mono">&gt;_</span>
              <span id="sf-shell-active-name">${esc(active.name)}</span>
              <span class="sf-shell-sep">|</span>
              <span class="sf-shell-pill ${pillCls}" id="sf-shell-pill">${pillLabel}</span>
            </div>
            <div class="bf-actions">
              <button class="sf-shell-btn" id="sf-shell-restart" style="${(sh.status === "exited" || sh.status === "disconnected") ? "" : "display:none;"}">&#8635; Restart</button>
            </div>
          </div>
          <div class="sf-shell-viewport" id="sf-shell-xterm"></div>
          <div class="sf-shell-foot">
            <span>&gt;_ Interactive shell &middot; <span class="bf-mono">${esc(active.cwd)}</span></span>
            <span>Double-click a tab to rename &middot; Sessions persist when switching views</span>
          </div>
        </section>
      ` : `
        <div class="bf-shell">
          <div class="bf-empty">
            No active terminal sessions. Click <strong>+</strong> above to open an interactive shell.
          </div>
        </div>
      `}
    `;
  }

  function renderAnalyticsHtml() {
    return `
      <div class="sf-page-head">
        <h1 class="sf-page-title">Analytics</h1>
        <p class="sf-page-sub">Pipeline insights and telemetry.</p>
      </div>
      <div class="sf-analytics-card">
        <span class="sf-analytics-badge">TODO</span>
        <h2>OpenUI Analytics</h2>
        <p>Placeholder view &mdash; OpenUI analytics will be wired in here.</p>
      </div>
    `;
  }

  // The stage menu lives inside the scrolling rail, where an absolutely
  // positioned popup is clipped at the scrollport edge. Pin it fixed,
  // placed by rail-scroll.js so it stays fully in the viewport.
  function positionOpenStageMenu() {
    const ed = state.editor;
    if (ed.openStageMenu === null || ed.openStageMenu === undefined) return;
    const btn = appEl.querySelector(`[data-stage-menu="${ed.openStageMenu}"]`);
    const pop = btn && btn.closest(".menu-wrap") && btn.closest(".menu-wrap").querySelector(".menu-pop");
    if (!btn || !pop) return;
    const btnRect = btn.getBoundingClientRect();
    const popRect = pop.getBoundingClientRect();
    const place = RailScroll.computeMenuPlacement({
      buttonTop: btnRect.top,
      buttonBottom: btnRect.bottom,
      buttonRight: btnRect.right,
      menuWidth: popRect.width,
      menuHeight: popRect.height,
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
    });
    pop.style.position = "fixed";
    pop.style.top = `${place.top}px`;
    pop.style.left = `${place.left}px`;
    pop.style.right = "auto";
    pop.style.zIndex = "60";
  }

  function render() {
    if (state.view === "editor") {
      const list = appEl.querySelector(".ed-rail-list");
      if (list) state.editor.railScrollTop = list.scrollTop;
    }
    let inner = "";
    if (state.view === "dashboard") {
      document.title = "Sandfab — Pipelines";
      inner = renderDashboardHtml();
    } else if (state.view === "editor") {
      document.title = `Sandfab — ${state.editor.isNew ? "New Pipeline" : state.editor.originalName}`;
      inner = renderEditorHtml();
    } else if (state.view === "terminals") {
      document.title = "Sandfab — Terminals";
      inner = renderTerminalsHtml();
    } else if (state.view === "analytics") {
      document.title = "Sandfab — Analytics";
      inner = renderAnalyticsHtml();
    }
    appEl.innerHTML = renderLayoutHtml(inner);
    if (state.view === "editor") {
      const list = appEl.querySelector(".ed-rail-list");
      if (list) {
        list.scrollTop = RailScroll.clampScrollTop(
          state.editor.railScrollTop || 0, list.scrollHeight, list.clientHeight);
        if (state.editor.railRevealPending) {
          state.editor.railRevealPending = false;
          const target = list.querySelector(
            `[data-select-job="${state.editor.selectedStageIdx}:${state.editor.selectedJobIdx}"]`)
            || list.querySelector(`[data-stage-card="${state.editor.selectedStageIdx}"]`);
          if (target) {
            const listRect = list.getBoundingClientRect();
            const targetRect = target.getBoundingClientRect();
            list.scrollTop = RailScroll.revealScrollTop({
              scrollTop: list.scrollTop,
              clientHeight: list.clientHeight,
              scrollHeight: list.scrollHeight,
              targetTop: list.scrollTop + (targetRect.top - listRect.top),
              targetHeight: targetRect.height,
            });
          }
        }
        state.editor.railScrollTop = list.scrollTop;
      }
      positionOpenStageMenu();
    }
    if (
      state.view === "dashboard" &&
      state.term.open &&
      state.term.mode === "log" &&
      state.term.logHasRaw &&
      !state.term.logQuery.trim()
    ) {
      mountHistoricalXterm(state.term.logContent);
    }
  }

  // -- Event delegation --------------------------------------------------

  appEl.addEventListener("click", async (ev) => {
    if (ev.target.id === "ed-yaml-backdrop") { closeYamlModal(); return; }
    const t = ev.target.closest("button, a, th, .ed-job, .bf-pipe-cell, .sf-term-tab");
    if (!t) {
      if (state.openMenu !== null || state.editor.openStageMenu !== null) {
        state.openMenu = null;
        state.editor.openStageMenu = null;
        render();
      }
      return;
    }

    if (t.dataset.nav) {
      ev.preventDefault();
      navigate(t.dataset.nav);
      return;
    }
    if (t.id === "sf-shell-add") { await createShell(); return; }
    if (t.dataset.shellClose) {
      ev.stopPropagation();
      await closeShell(t.dataset.shellClose);
      return;
    }
    if (t.dataset.shellSelect) {
      selectShell(t.dataset.shellSelect);
      return;
    }
    if (t.id === "sf-shell-restart") {
      if (state.shells.activeId) await restartShell(state.shells.activeId);
      return;
    }

    if (t.id === "btn-create") { navigate("/pipelines/new"); return; }
    if (t.id === "ed-cancel" || t.id === "ed-back-link") {
      ev.preventDefault();
      navigate("/pipelines");
      return;
    }
    if (t.id === "ed-save") { await saveEditor(); return; }
    if (t.id === "ed-show-yaml") { await openYamlModal(); return; }
    if (t.id === "ed-yaml-apply") { await applyYamlModal(); return; }
    if (t.id === "ed-yaml-copy") { await copyYamlModal(); return; }
    if (t.id === "ed-yaml-cancel") { closeYamlModal(); return; }
    if (t.id === "sort-name") {
      state.sortOrder = state.sortOrder === "asc" ? "desc" : "asc";
      await fetchPipelines();
      render();
      return;
    }
    if (t.dataset.filter) {
      state.statusFilter = t.dataset.filter;
      await fetchPipelines();
      render();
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
      render();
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
      const p = state.pipelines.find((x) => x.name === pName);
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
      const p = state.pipelines.find((x) => x.name === pName);
      const st = p && p.stages.find((s) => s.name === stName);
      if (st && st.jobs.length) {
        const activeJob = st.jobs.find((j) => j.status === "RUNNING" || j.status === "WAIT") || st.jobs[0];
        await openJobTerminal(pName, stName, activeJob.name, true);
      }
      return;
    }
    if (t.id === "btn-close-term") { closeTerminal(); render(); return; }
    if (t.id === "btn-term-view") {
      const term = state.term;
      if (term.view === "result") {
        await openJobTerminal(term.pipeline, term.stage, term.job, true);
      } else {
        await showJobResult();
      }
      return;
    }
    if (t.id === "btn-follow") {
      state.term.followActive = !state.term.followActive;
      render();
      if (state.term.mode === "live") {
        mountLiveXterm(state.term.pipeline, state.term.stage, state.term.job);
      }
      return;
    }
    if (t.id === "btn-copy-term") {
      let text = "";
      let label = "Copied output";
      if (state.term.xterm) {
        if (state.term.xterm.hasSelection()) {
          text = state.term.xterm.getSelection();
          label = "Copied selection";
        } else {
          text = getAllXtermText(state.term.xterm);
        }
      } else {
        const sel = window.getSelection && window.getSelection().toString();
        if (sel) {
          text = sel;
          label = "Copied selection";
        } else {
          text = state.term.logContent || "";
        }
      }
      const ok = await copyText(text);
      showToast(ok ? label : "Nothing to copy");
      return;
    }
    if (t.id === "btn-autoscroll") {
      state.term.autoScroll = !state.term.autoScroll;
      t.classList.toggle("bf-pill-active", state.term.autoScroll);
      t.textContent = `Auto-scroll: ${state.term.autoScroll ? "On" : "Off"}`;
      if (state.term.autoScroll && state.term.xterm) {
        state.term.xterm.scrollToBottom();
      }
      return;
    }

    // Editor actions
    const ed = state.editor;
    if (t.dataset.selectJob) {
      syncSelectedJobFromForm();
      const [sIdx, jIdx] = t.dataset.selectJob.split(":").map(Number);
      ed.selectedStageIdx = sIdx;
      ed.selectedJobIdx = jIdx;
      ed.openStageMenu = null;
      render();
      return;
    }
    if (t.id === "ed-add-stage") {
      syncSelectedJobFromForm();
      const name = window.prompt("New stage name (letters, digits, . _ -):", `stage-${ed.stages.length + 1}`);
      if (!name || !name.trim()) return;
      ed.stages.push({
        name: name.trim(),
        jobs: [{ name: "job-1", scriptText: "echo \"running\"", inputsText: "" }],
      });
      ed.selectedStageIdx = ed.stages.length - 1;
      ed.selectedJobIdx = 0;
      ed.railRevealPending = true;
      ed.dirty = true;
      render();
      return;
    }
    if (t.dataset.addJob !== undefined) {
      syncSelectedJobFromForm();
      const sIdx = Number(t.dataset.addJob);
      const st = ed.stages[sIdx];
      if (!st || st.jobs.length >= 5) return;
      st.jobs.push({ name: `job-${st.jobs.length + 1}`, scriptText: "echo \"running\"", inputsText: "" });
      ed.selectedStageIdx = sIdx;
      ed.selectedJobIdx = st.jobs.length - 1;
      ed.railRevealPending = true;
      ed.dirty = true;
      render();
      return;
    }
    if (t.dataset.stageUp !== undefined) {
      syncSelectedJobFromForm();
      const i = Number(t.dataset.stageUp);
      if (i > 0) {
        [ed.stages[i - 1], ed.stages[i]] = [ed.stages[i], ed.stages[i - 1]];
        ed.selectedStageIdx = i - 1;
        ed.railRevealPending = true;
        ed.dirty = true;
        render();
      }
      return;
    }
    if (t.dataset.stageDown !== undefined) {
      syncSelectedJobFromForm();
      const i = Number(t.dataset.stageDown);
      if (i < ed.stages.length - 1) {
        [ed.stages[i + 1], ed.stages[i]] = [ed.stages[i], ed.stages[i + 1]];
        ed.selectedStageIdx = i + 1;
        ed.railRevealPending = true;
        ed.dirty = true;
        render();
      }
      return;
    }
    if (t.dataset.stageMenu !== undefined) {
      const i = Number(t.dataset.stageMenu);
      ed.openStageMenu = ed.openStageMenu === i ? null : i;
      render();
      return;
    }
    if (t.dataset.stageRename !== undefined) {
      syncSelectedJobFromForm();
      const i = Number(t.dataset.stageRename);
      const next = window.prompt("Rename stage:", ed.stages[i].name);
      ed.openStageMenu = null;
      if (next && next.trim()) {
        ed.stages[i].name = next.trim();
        ed.dirty = true;
      }
      render();
      return;
    }
    if (t.dataset.stageDelete !== undefined) {
      syncSelectedJobFromForm();
      const i = Number(t.dataset.stageDelete);
      ed.openStageMenu = null;
      if (ed.stages.length <= 1) return;
      ed.stages.splice(i, 1);
      ed.selectedStageIdx = Math.max(0, Math.min(ed.selectedStageIdx, ed.stages.length - 1));
      ed.selectedJobIdx = 0;
      ed.dirty = true;
      render();
      return;
    }
    if (t.id === "ed-delete-job") {
      const st = ed.stages[ed.selectedStageIdx];
      if (!st || st.jobs.length <= 1) return;
      st.jobs.splice(ed.selectedJobIdx, 1);
      ed.selectedJobIdx = Math.max(0, ed.selectedJobIdx - 1);
      ed.dirty = true;
      render();
      return;
    }
    if (t.id === "ed-apply-job") {
      syncSelectedJobFromForm();
      ed.dirty = true;
      render();
      showToast("Job updated in draft");
      return;
    }
  });

  // Track rail scrolling (capture: scroll events do not bubble) so the
  // next re-render restores the position the user left the rail at.
  appEl.addEventListener("scroll", (ev) => {
    const list = ev.target && ev.target.closest ? ev.target.closest(".ed-rail-list") : null;
    if (!list) return;
    state.editor.railScrollTop = list.scrollTop;
    positionOpenStageMenu();
  }, true);

  window.addEventListener("resize", () => positionOpenStageMenu());

  appEl.addEventListener("input", async (ev) => {
    if (ev.target.id === "search-input") {
      state.q = ev.target.value;
      await fetchPipelines();
      renderDashboardTableOnly();
      return;
    }
    if (ev.target.id === "term-log-search") {
      state.term.logQuery = ev.target.value;
      await fetchJobLogs();
      renderTerminalBodyOnly();
      return;
    }
    if (ev.target.id === "ed-yaml-text") {
      if (state.editor.yamlModal) state.editor.yamlModal.text = ev.target.value;
      return;
    }
    if (ev.target.id === "ed-pipe-name") {
      state.editor.name = ev.target.value;
      state.editor.dirty = true;
      return;
    }
    if (ev.target.id && ev.target.id.startsWith("ed-")) {
      state.editor.dirty = true;
    }
  });

  appEl.addEventListener("dblclick", async (ev) => {
    const tab = ev.target.closest(".sf-term-tab");
    if (tab && tab.dataset.shellSelect && !ev.target.closest(".sf-term-tab-close")) {
      await renameShell(tab.dataset.shellSelect);
    }
  });

  appEl.addEventListener("change", async (ev) => {
    if (ev.target.id === "term-job-select") {
      const [stName, jbName] = ev.target.value.split("::");
      await openJobTerminal(state.term.pipeline, stName, jbName, false);
    }
  });

  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.editor.yamlModal) closeYamlModal();
  });

  connectSSE();
  syncRoute();
})();
