import { appEl, esc, navigate } from "./shared.js";
import { initNewEditor, loadEditor, closeYamlModal, renderEditorHtml, editorClick,
  editorTitle, dismissStageMenu, saveRailPosition, restoreRailPosition } from "./editor.js";
import { connectSSE, connected, renderDashboardHtml, pipelineClick, dismissPipelineMenu } from "./pipelines.js";
import { fetchPipelines } from "./data.js";
import { closeTerminal, restoreJobLog, loadShells, detachShellClient, attachActiveShell,
  renderTerminalsHtml, terminalClick } from "./terminals.js";
import { renderAnalyticsHtml } from "./analytics.js";

let view = "dashboard";

window.addEventListener("popstate", syncRoute);

async function syncRoute() {
  const path = window.location.pathname;
  if (path !== "/terminals") {
    detachShellClient();
  }
  if (path === "/terminals") {
    closeTerminal();
    view = "terminals";
    await loadShells(true);
    render();
    attachActiveShell();
    return;
  }
  if (path === "/analytics") {
    closeTerminal();
    view = "analytics";
    render();
    return;
  }
  if (path === "/pipelines/new") {
    closeTerminal();
    initNewEditor();
    view = "editor";
    render();
    return;
  }
  const editMatch = path.match(/^\/pipelines\/([^/]+)\/edit$/);
  if (editMatch) {
    closeTerminal();
    const name = decodeURIComponent(editMatch[1]);
    await loadEditor(name);
    view = "editor";
    render();
    return;
  }
  view = "dashboard";
  await fetchPipelines();
  render();
}

function renderLayoutHtml(contentHtml) {
  const isPipes = view === "dashboard" || view === "editor";
  const isTerms = view === "terminals";
  const isAnalytics = view === "analytics";
  const crumb = isTerms
    ? "Terminals"
    : isAnalytics
      ? "Analytics"
      : view === "editor"
        ? `Pipelines / ${esc(editorTitle())}`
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
        <span class="sf-dot ${connected() ? "sf-dot-ok" : "sf-dot-warn"}"></span>
        <span>${connected() ? "Connected" : "Connecting&hellip;"}</span>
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

function render() {
  if (view === "editor") saveRailPosition();
  let inner = "";
  if (view === "dashboard") {
    document.title = "Sandfab — Pipelines";
    inner = renderDashboardHtml();
  } else if (view === "editor") {
    document.title = `Sandfab — ${editorTitle()}`;
    inner = renderEditorHtml();
  } else if (view === "terminals") {
    document.title = "Sandfab — Terminals";
    inner = renderTerminalsHtml();
  } else if (view === "analytics") {
    document.title = "Sandfab — Analytics";
    inner = renderAnalyticsHtml();
  }
  appEl.innerHTML = renderLayoutHtml(inner);
  if (view === "editor") restoreRailPosition();
  if (view === "dashboard") restoreJobLog();
}

// -- Event delegation --------------------------------------------------

appEl.addEventListener("click", async (ev) => {
  if (ev.target.id === "ed-yaml-backdrop") { closeYamlModal(); return; }
  const t = ev.target.closest("button, a, th, .ed-job, .bf-pipe-cell, .sf-term-tab");
  if (!t) {
    if (view === "dashboard") dismissPipelineMenu();
    if (view === "editor") dismissStageMenu();
    return;
  }

  if (t.dataset.nav) {
    ev.preventDefault();
    navigate(t.dataset.nav);
    return;
  }

  if (view === "editor") return editorClick(t, ev);
  if (view === "terminals") return terminalClick(t, ev);
  if (view === "dashboard") return pipelineClick(t, ev);
});

appEl.addEventListener("render", render);
connectSSE();
syncRoute();
