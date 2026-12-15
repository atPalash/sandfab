import { appEl, showToast, esc, api, copyText, requestRender } from "./shared.js";

import { findPipeline } from "./data.js";

const state = {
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
};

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

export function closeTerminal() {
  teardownTermSocket();
  state.term.open = false;
  state.term.pipeline = null;
  state.term.stage = null;
  state.term.job = null;
}

function findJobMeta(pipelineName, stageName, jobName) {
  const p = findPipeline(pipelineName);
  if (!p) return null;
  const st = p.stages.find((s) => s.name === stageName);
  if (!st) return null;
  const jb = st.jobs.find((j) => j.name === jobName);
  return jb ? { pipeline: p, stage: st, job: jb } : null;
}

export async function openJobTerminal(pipelineName, stageName, jobName, preserveFollow = false) {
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

  requestRender();

  if (state.term.mode === "live") {
    mountLiveXterm(pipelineName, stageName, jobName);
  } else {
    await fetchJobLogs();
    renderTerminalBodyOnly();
  }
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
    if (state.term.ws !== ws) return;
    if (fitAddon) fitAddon.fit();
    ws.send(JSON.stringify({ type: "resize", rows: term.rows, cols: term.cols }));
  };
  ws.onmessage = (ev) => {
    if (state.term.ws !== ws) return;
    term.write(ev.data);
    if (state.term.xterm === term && state.term.autoScroll) term.scrollToBottom();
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
    if (state.term.xterm === term && state.term.autoScroll) term.scrollToBottom();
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
  requestRender();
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

export function maybeFollowActiveJob() {
  if (!state.term.open || !state.term.followActive || !state.term.pipeline) return;
  const p = findPipeline(state.term.pipeline);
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

export function renderTerminalHtml() {
  const t = state.term;
  if (!t.open) return "";
  const meta = findJobMeta(t.pipeline, t.stage, t.job);
  const p = meta?.pipeline || findPipeline(t.pipeline);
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

// -- Interactive container shells (Sandfab Terminals view) --------------

export async function loadShells(autoCreate = false) {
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

export function detachShellClient() {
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

export function attachActiveShell() {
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
  requestRender();
  attachActiveShell();
}

function selectShell(sessionId) {
  if (state.shells.activeId === sessionId) return;
  state.shells.activeId = sessionId;
  requestRender();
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
  requestRender();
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

export function renderTerminalsHtml() {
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

export async function terminalClick(t, ev) {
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

  if (t.id === "btn-close-term") { closeTerminal(); requestRender(); return; }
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
    requestRender();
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
}


export function isAttached(name, stage) {
  return state.term.open && state.term.pipeline === name && (!stage || state.term.stage === stage);
}

export function restoreJobLog() {
  const t = state.term;
  if (t.open && t.view === "terminal" && t.mode === "log" && t.logHasRaw && !t.logQuery.trim()) {
    mountHistoricalXterm(t.logContent);
  }
}

appEl.addEventListener("input", async (ev) => {
  if (ev.target.id === "term-log-search") {
    state.term.logQuery = ev.target.value;
    await fetchJobLogs();
    renderTerminalBodyOnly();
    return;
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
