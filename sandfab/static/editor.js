import { appEl, showToast, esc, api, copyText, navigate, requestRender } from "./shared.js";

let editor = { openStageMenu: null };

// -- Editor helpers ----------------------------------------------------

export function initNewEditor() {
  editor = {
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

export async function loadEditor(name) {
  const res = await api(`/api/pipelines/${encodeURIComponent(name)}`);
  if (!res.ok || !res.data) {
    showToast(res.data?.detail || `Pipeline '${name}' not found`);
    navigate("/pipelines");
    return;
  }
  const d = res.data;
  editor = definitionToEditorState(d, {
    isNew: false,
    originalName: d.name,
    isActive: Boolean(d.is_active),
    dirty: false,
  });
}

function syncSelectedJobFromForm() {
  const ed = editor;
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
  const ed = editor;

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
  const ed = editor;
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
    requestRender();
    return;
  }
  ed.dirty = false;
  showToast(ed.isNew ? `Created ${ed.name}` : `Saved ${ed.name}`);
  navigate("/pipelines");
}

// -- pipeline.yml modal (show/edit YAML, Apply only; Save persists) ----

async function openYamlModal() {
  const ed = editor;
  const payload = buildEditorPayload();
  const modal = { text: "", originalText: "", error: "", loading: true };
  ed.yamlModal = modal;
  requestRender();
  const res = await api("/api/pipeline-yaml/generate", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (editor !== ed || ed.yamlModal !== modal) return;
  if (!res.ok) {
    ed.yamlModal = null;
    ed.error = typeof res.data?.detail === "string"
      ? res.data.detail
      : "Could not generate pipeline.yml";
    requestRender();
    return;
  }
  const text = res.data?.yaml || "";
  modal.text = text;
  modal.originalText = text;
  modal.loading = false;
  requestRender();
}

export function closeYamlModal() {
  const ed = editor;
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
  requestRender();
}

async function applyYamlModal() {
  const ed = editor;
  const modal = ed.yamlModal;
  if (!modal) return;
  const textarea = document.getElementById("ed-yaml-text");
  if (textarea) modal.text = textarea.value;
  const res = await api("/api/pipeline-yaml/validate", {
    method: "POST",
    body: JSON.stringify({ yaml: modal.text }),
  });
  if (editor !== ed || ed.yamlModal !== modal) return;
  if (!res.ok) {
    modal.error = typeof res.data?.detail === "string"
      ? res.data.detail
      : "Validation failed";
    requestRender();
    return;
  }
  editor = definitionToEditorState(res.data, {
    isNew: ed.isNew,
    originalName: ed.originalName,
    isActive: ed.isActive,
    dirty: true,
  });
  requestRender();
}

async function copyYamlModal() {
  const textarea = document.getElementById("ed-yaml-text");
  const text = textarea ? textarea.value : (editor.yamlModal?.text || "");
  const ok = await copyText(text);
  showToast(ok ? "Copied pipeline.yml" : "Copy failed");
}

export function renderEditorHtml() {
  const ed = editor;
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

export async function editorClick(t, ev) {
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

  // Editor actions
  const ed = editor;
  if (t.dataset.selectJob) {
    syncSelectedJobFromForm();
    const [sIdx, jIdx] = t.dataset.selectJob.split(":").map(Number);
    ed.selectedStageIdx = sIdx;
    ed.selectedJobIdx = jIdx;
    ed.openStageMenu = null;
    requestRender();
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
    requestRender();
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
    requestRender();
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
      requestRender();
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
      requestRender();
    }
    return;
  }
  if (t.dataset.stageMenu !== undefined) {
    const i = Number(t.dataset.stageMenu);
    ed.openStageMenu = ed.openStageMenu === i ? null : i;
    requestRender();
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
    requestRender();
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
    requestRender();
    return;
  }
  if (t.id === "ed-delete-job") {
    const st = ed.stages[ed.selectedStageIdx];
    if (!st || st.jobs.length <= 1) return;
    st.jobs.splice(ed.selectedJobIdx, 1);
    ed.selectedJobIdx = Math.max(0, ed.selectedJobIdx - 1);
    ed.dirty = true;
    requestRender();
    return;
  }
  if (t.id === "ed-apply-job") {
    syncSelectedJobFromForm();
    ed.dirty = true;
    requestRender();
    showToast("Job updated in draft");
    return;
  }
}


export function editorTitle() {
  return editor.isNew ? "New Pipeline" : editor.originalName;
}

export function dismissStageMenu() {
  if (editor.openStageMenu == null) return;
  editor.openStageMenu = null;
  requestRender();
}

// The stage menu lives inside the scrolling rail, where an absolutely
// positioned popup is clipped at the scrollport edge. Pin it fixed,
// placed by rail-scroll.js so it stays fully in the viewport.
function positionOpenStageMenu() {
  const ed = editor;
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

export function saveRailPosition() {
  const list = appEl.querySelector(".ed-rail-list");
  if (list) editor.railScrollTop = list.scrollTop;
}

export function restoreRailPosition() {
  const list = appEl.querySelector(".ed-rail-list");
  if (list) {
    list.scrollTop = RailScroll.clampScrollTop(
      editor.railScrollTop || 0, list.scrollHeight, list.clientHeight);
    if (editor.railRevealPending) {
      editor.railRevealPending = false;
      const target = list.querySelector(
        `[data-select-job="${editor.selectedStageIdx}:${editor.selectedJobIdx}"]`)
        || list.querySelector(`[data-stage-card="${editor.selectedStageIdx}"]`);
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
    editor.railScrollTop = list.scrollTop;
  }
  positionOpenStageMenu();
}

// Track rail scrolling (capture: scroll events do not bubble) so the
// next re-render restores the position the user left the rail at.
appEl.addEventListener("scroll", (ev) => {
  const list = ev.target && ev.target.closest ? ev.target.closest(".ed-rail-list") : null;
  if (!list) return;
  editor.railScrollTop = list.scrollTop;
  positionOpenStageMenu();
}, true);

window.addEventListener("resize", () => positionOpenStageMenu());

appEl.addEventListener("input", (ev) => {
  if (ev.target.id === "ed-yaml-text") {
    if (editor.yamlModal) editor.yamlModal.text = ev.target.value;
    return;
  }
  if (ev.target.id === "ed-pipe-name") {
    editor.name = ev.target.value;
    editor.dirty = true;
    return;
  }
  if (ev.target.id && ev.target.id.startsWith("ed-")) {
    editor.dirty = true;
  }
});

window.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && editor.yamlModal) closeYamlModal();
});
