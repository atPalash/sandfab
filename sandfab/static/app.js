(() => {
  const appEl = document.getElementById("app");
  const toastEl = document.getElementById("toast");

  const state = {
    view: "dashboard", // "dashboard" | "editor"
    kpis: { total: 0, running: 0, paused: 0, failed: 0, passed: 0, idle: 0, cancelled: 0 },
    pipelines: [],
    q: "",
    statusFilter: "all",
    sortOrder: "asc",
    openMenu: null,
    // Docked terminal state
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
      stages: [], // [{ name, jobs: [{ name, scriptText, output }] }]
      selectedStageIdx: 0,
      selectedJobIdx: 0,
      openStageMenu: null,
      isActive: false,
      dirty: false,
      error: "",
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
    es.onmessage = (ev) => {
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
      es.close();
      setTimeout(connectSSE, 2000);
    };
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
    switch (p.status) {
      case "RUNNING":
        return `<span class="bf-badge st-running">&#9654; Running</span>` +
          (p.has_wait ? `<div class="bf-sm st-paused">&#9679; Waiting for input</div>` : "");
      case "TIMEDOUT":
        return `<span class="bf-badge st-paused">&#10074;&#10074; Paused</span>` +
          `<div class="bf-sm st-paused">Timeout reached</div>`;
      case "SUCCESS":
        return `<span class="bf-badge st-passed">&#10003; Passed</span>`;
      case "FAILED":
        return `<span class="bf-badge st-failed">&#10005; Failed</span>`;
      case "CANCELLED":
        return `<span class="bf-badge st-idle">&#9632; Cancelled</span>`;
      case "ORPHANED":
        return `<span class="bf-badge st-paused">&#9888; Orphaned</span>`;
      default:
        return `<span class="bf-badge st-idle">&#9675; Idle</span>`;
    }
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
    return `<button class="stage-dot ${cls} ${isSel ? "sd-active" : ""}" ` +
      `title="${esc(st.name)} (${esc(st.status)})" ` +
      `data-open-stage="${esc(p.name)}::${esc(st.name)}">${label}</button>`;
  }

  function primaryActionBtn(p) {
    if (p.status === "RUNNING") {
      return `<button class="bf-btn bf-btn-sm bf-btn-danger" data-action="cancel" data-name="${esc(p.name)}">Cancel</button>`;
    }
    if (p.status === "TIMEDOUT") {
      return `<button class="bf-btn bf-btn-sm" data-action="resume" data-name="${esc(p.name)}">Resume</button>`;
    }
    if (p.status === "FAILED") {
      return `<button class="bf-btn bf-btn-sm" data-action="run" data-name="${esc(p.name)}">Retry</button>`;
    }
    return `<button class="bf-btn bf-btn-sm" data-action="run" data-name="${esc(p.name)}">Run</button>`;
  }

  // -- Pipeline actions --------------------------------------------------

  async function handleRun(name) {
    let res = await api(`/api/pipelines/${encodeURIComponent(name)}/run`, {
      method: "POST",
      body: JSON.stringify({ confirm: false }),
    });
    if (res.status === 409 && res.data && res.data.needs_confirm) {
      if (!window.confirm(`Clear previous run of '${name}' and start a new run?`)) return;
      res = await api(`/api/pipelines/${encodeURIComponent(name)}/run`, {
        method: "POST",
        body: JSON.stringify({ confirm: true }),
      });
    }
    if (!res.ok) {
      showToast(res.data?.detail || "Failed to start pipeline");
      return;
    }
    showToast(`Started ${name}`);
    await fetchPipelines();
    render();
    // Auto-open terminal on first stage/job if user has none open
    const p = state.pipelines.find((x) => x.name === name);
    if (p && p.stages.length && p.stages[0].jobs.length) {
      openJobTerminal(name, p.stages[0].name, p.stages[0].jobs[0].name, true);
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

  // Strip xterm mouse-tracking enable sequences (?1000h/?1002h/?1003h/?1006h/?1015h)
  // so normal mouse drag always selects text in TUI apps like Copilot CLI.
  const MOUSE_TRACKING_RE = /\x1b\[\?(?:1000|1002|1003|1006|1015)h/g;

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
      const cleaned = typeof ev.data === "string"
        ? ev.data.replace(MOUSE_TRACKING_RE, "")
        : ev.data;
      term.write(cleaned);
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
      stages: [
        {
          name: "build",
          jobs: [{ name: "compile", scriptText: "echo \"hello from sandfab\"", output: "" }],
        },
      ],
      selectedStageIdx: 0,
      selectedJobIdx: 0,
      openStageMenu: null,
      isActive: false,
      dirty: false,
      error: "",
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
    const stages = d.stages.map((stName) => ({
      name: stName,
      jobs: d.jobs
        .filter((j) => j.stage === stName)
        .map((j) => ({
          name: j.name,
          scriptText: (j.script || []).join("\n"),
          output: j.output || "",
        })),
    }));
    state.editor = {
      isNew: false,
      originalName: d.name,
      name: d.name,
      secrets: Array.isArray(d.secrets) ? d.secrets : [],
      stages,
      selectedStageIdx: 0,
      selectedJobIdx: 0,
      openStageMenu: null,
      isActive: Boolean(d.is_active),
      dirty: false,
      error: "",
    };
  }

  function syncSelectedJobFromForm() {
    const ed = state.editor;
    const stage = ed.stages[ed.selectedStageIdx];
    const job = stage && stage.jobs[ed.selectedJobIdx];
    if (!job) return;
    const nameInput = document.getElementById("ed-job-name");
    const stageSelect = document.getElementById("ed-job-stage");
    const scriptArea = document.getElementById("ed-job-script");
    const outputInput = document.getElementById("ed-job-output");
    if (nameInput) job.name = nameInput.value.trim();
    if (scriptArea) job.scriptText = scriptArea.value;
    if (outputInput) job.output = outputInput.value.trim();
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
      }
    }
  }

  async function saveEditor() {
    syncSelectedJobFromForm();
    const ed = state.editor;
    ed.error = "";

    const nameEl = document.getElementById("ed-pipe-name");
    if (nameEl) ed.name = nameEl.value.trim();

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
          output: jb.output.trim() || null,
        });
      }
    }

    const payload = { name: ed.name, stages, jobs, secrets };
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
            ${t.mode === "log" ? `<input type="search" class="bf-search" style="max-width:180px;padding:3px 8px;" id="term-log-search" placeholder="Search logs..." value="${esc(t.logQuery)}" />` : ""}
            <button class="bf-pill" id="btn-copy-term" title="Copy selected text, or all output if nothing is selected">Copy</button>
            <button class="bf-pill ${t.autoScroll ? "bf-pill-active" : ""}" id="btn-autoscroll">Auto-scroll: ${t.autoScroll ? "On" : "Off"}</button>
          </div>
        </div>

        <div id="term-body-slot">
          ${t.mode === "live" || (t.logHasRaw && !t.logQuery.trim() && window.Terminal)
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

  function renderTerminalBodyOnly() {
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
        <div class="ed-stage">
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
        </div>

        <div class="ed-grid">
          <aside class="ed-rail" aria-label="Vertical pipeline stages">
            <div class="ed-stage-top">
              <strong>Stages (top &rarr; bottom)</strong>
              <button class="bf-btn bf-btn-sm" id="ed-add-stage">+ Stage</button>
            </div>
            ${stagesHtml}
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
                <div class="ed-label">Output file <span class="bf-sm">(optional relative path passed downstream via $PREV / $CONTEXT)</span></div>
                <input class="ed-input" id="ed-job-output" value="${esc(curJob.output)}" placeholder="artifact.txt" />
              </div>
              <div class="ed-foot">
                <button class="bf-btn bf-btn-danger" id="ed-delete-job" ${curStage.jobs.length <= 1 ? "disabled title='Stage must have at least 1 job'" : ""}>Delete job</button>
                <button class="bf-btn bf-btn-primary" id="ed-apply-job">Apply changes</button>
              </div>
            ` : `<div class="bf-empty">Select a job on the left to edit it.</div>`}
          </section>
        </div>
      </div>
    `;
  }

  function render() {
    if (state.view === "dashboard") {
      appEl.innerHTML = renderDashboardHtml();
      if (
        state.term.open &&
        state.term.mode === "log" &&
        state.term.logHasRaw &&
        !state.term.logQuery.trim()
      ) {
        mountHistoricalXterm(state.term.logContent);
      }
    } else {
      appEl.innerHTML = renderEditorHtml();
    }
  }

  // -- Event delegation --------------------------------------------------

  appEl.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button, a, th, .ed-job, .bf-pipe-cell");
    if (!t) {
      if (state.openMenu !== null || state.editor.openStageMenu !== null) {
        state.openMenu = null;
        state.editor.openStageMenu = null;
        render();
      }
      return;
    }

    if (t.id === "btn-create") { navigate("/pipelines/new"); return; }
    if (t.id === "ed-cancel" || t.id === "ed-back-link") {
      ev.preventDefault();
      navigate("/pipelines");
      return;
    }
    if (t.id === "ed-save") { await saveEditor(); return; }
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
        jobs: [{ name: "job-1", scriptText: "echo \"running\"", output: "" }],
      });
      ed.selectedStageIdx = ed.stages.length - 1;
      ed.selectedJobIdx = 0;
      ed.dirty = true;
      render();
      return;
    }
    if (t.dataset.addJob !== undefined) {
      syncSelectedJobFromForm();
      const sIdx = Number(t.dataset.addJob);
      const st = ed.stages[sIdx];
      if (!st || st.jobs.length >= 5) return;
      st.jobs.push({ name: `job-${st.jobs.length + 1}`, scriptText: "echo \"running\"", output: "" });
      ed.selectedStageIdx = sIdx;
      ed.selectedJobIdx = st.jobs.length - 1;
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
    if (ev.target.id === "ed-pipe-name") {
      state.editor.name = ev.target.value;
      state.editor.dirty = true;
      return;
    }
    if (ev.target.id && ev.target.id.startsWith("ed-")) {
      state.editor.dirty = true;
    }
  });

  appEl.addEventListener("change", async (ev) => {
    if (ev.target.id === "term-job-select") {
      const [stName, jbName] = ev.target.value.split("::");
      await openJobTerminal(state.term.pipeline, stName, jbName, false);
    }
  });

  connectSSE();
  syncRoute();
})();
