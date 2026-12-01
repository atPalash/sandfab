/* sandfab browser UI: status polling, graph recoloring, and the tabbed
 * xterm.js terminal panel. One WebSocket per open tab; several stay live. */
(function (global) {
  "use strict";

  function b64encode(bytes) {
    var binary = "";
    for (var i = 0; i < bytes.length; i++) {
      binary += String.fromCharCode(bytes[i]);
    }
    return global.btoa(binary);
  }

  function b64decode(str) {
    var binary = global.atob(str);
    var out = new Uint8Array(binary.length);
    for (var i = 0; i < binary.length; i++) {
      out[i] = binary.charCodeAt(i);
    }
    return out;
  }

  async function postRun(name, confirm) {
    var url = "/api/pipelines/" + encodeURIComponent(name) +
      "/run?confirm=" + (confirm ? "true" : "false");
    var resp = await fetch(url, { method: "POST" });
    var data = await resp.json().catch(function () { return {}; });
    if (resp.status === 409 && data.warning && !confirm) {
      if (global.confirm(data.warning)) {
        return postRun(name, true);
      }
      return;
    }
    if (!resp.ok) {
      global.alert(data.error || data.warning || "run failed");
    }
  }

  async function postResume(name) {
    var resp = await fetch(
      "/api/pipelines/" + encodeURIComponent(name) + "/resume",
      { method: "POST" }
    );
    if (!resp.ok) {
      var data = await resp.json().catch(function () { return {}; });
      global.alert(data.error || "resume failed");
    }
  }

  function initIndex() {
    document.querySelectorAll(".run-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        postRun(btn.dataset.name, false);
      });
    });
    var reloadBtn = document.getElementById("reload-btn");
    if (reloadBtn) {
      reloadBtn.addEventListener("click", async function () {
        var status = document.getElementById("reload-status");
        var resp = await fetch("/api/definitions/reload", { method: "POST" });
        var data = await resp.json().catch(function () { return {}; });
        var parts = ["loaded " + (data.loaded || []).length];
        if (data.errors && data.errors.length) {
          parts.push(
            "errors: " +
              data.errors
                .map(function (e) { return e.file + " (" + e.error + ")"; })
                .join("; ")
          );
        }
        if (status) { status.textContent = parts.join("; "); }
        global.setTimeout(function () { global.location.reload(); }, 800);
      });
    }
  }

  function TabManager(pipeline) {
    this.pipeline = pipeline;
    this.tabs = {};
    this.tabsEl = document.getElementById("tabs");
    this.bodiesEl = document.getElementById("tab-bodies");
  }

  TabManager.prototype.key = function (stage, job) {
    return stage + "/" + job;
  };

  TabManager.prototype.open = function (stage, job) {
    var key = this.key(stage, job);
    if (this.tabs[key]) {
      this.activate(key);
      return;
    }
    var self = this;

    var tab = document.createElement("div");
    tab.className = "tab";
    tab.textContent = stage + "/" + job;
    var close = document.createElement("button");
    close.className = "tab-close";
    close.textContent = "x";
    close.addEventListener("click", function (ev) {
      ev.stopPropagation();
      self.close(key);
    });
    tab.appendChild(close);
    tab.addEventListener("click", function () { self.activate(key); });
    this.tabsEl.appendChild(tab);

    var body = document.createElement("div");
    body.className = "tab-body";
    this.bodiesEl.appendChild(body);

    var term = new global.Terminal({ convertEol: true });
    var fit = new global.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(body);

    var proto = global.location.protocol === "https:" ? "wss" : "ws";
    var url = proto + "://" + global.location.host + "/ws/jobs/" +
      encodeURIComponent(this.pipeline) + "/" +
      encodeURIComponent(stage) + "/" + encodeURIComponent(job);
    var ws = new WebSocket(url);
    ws.binaryType = "arraybuffer";

    var entry = { tab: tab, body: body, term: term, fit: fit, ws: ws };
    this.tabs[key] = entry;

    ws.onmessage = function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === "data") {
        term.write(b64decode(msg.data));
      } else if (msg.type === "info" || msg.type === "error") {
        term.write("\r\n[" + msg.code + "] " + msg.message + "\r\n");
      }
    };
    ws.onopen = function () {
      try { fit.fit(); } catch (e) { /* not visible yet */ }
      self.sendResize(entry);
    };
    ws.onclose = function (ev) {
      if (ev.code === 4404 || ev.code === 4408) {
        var note = document.createElement("div");
        note.className = "terminal-closed";
        note.textContent = ev.code === 4404
          ? "terminal gone (job no longer exists)"
          : "terminal closed (consumer too slow)";
        body.appendChild(note);
      }
    };

    term.onData(function (data) {
      if (ws.readyState !== WebSocket.OPEN) { return; }
      var bytes = new TextEncoder().encode(data);
      ws.send(JSON.stringify({ type: "input", data: b64encode(bytes) }));
    });

    this.activate(key);
    global.addEventListener("resize", function () { self.sendResize(entry); });
  };

  TabManager.prototype.sendResize = function (entry) {
    if (entry.ws.readyState !== WebSocket.OPEN) { return; }
    try { entry.fit.fit(); } catch (e) { return; }
    entry.ws.send(JSON.stringify({
      type: "resize",
      rows: entry.term.rows,
      cols: entry.term.cols
    }));
  };

  TabManager.prototype.activate = function (key) {
    for (var k in this.tabs) {
      if (!this.tabs.hasOwnProperty(k)) { continue; }
      var active = k === key;
      this.tabs[k].tab.classList.toggle("active", active);
      this.tabs[k].body.classList.toggle("active", active);
    }
    var entry = this.tabs[key];
    if (entry) { this.sendResize(entry); }
  };

  TabManager.prototype.close = function (key) {
    var entry = this.tabs[key];
    if (!entry) { return; }
    try { entry.ws.close(); } catch (e) { /* ignore */ }
    entry.tab.remove();
    entry.body.remove();
    delete this.tabs[key];
  };

  function paintGraph(payload) {
    var statusEl = document.getElementById("pipeline-status");
    if (statusEl) {
      statusEl.textContent = payload.status;
      statusEl.className = "status status-" + payload.status.replace(/ /g, "-");
    }
    payload.stages.forEach(function (stage) {
      stage.jobs.forEach(function (job) {
        var btn = document.querySelector(
          '.job[data-stage="' + stage.name + '"][data-job="' + job.name + '"]'
        );
        if (btn) {
          btn.className = "job job-" + job.status;
        }
      });
    });
  }

  function initPipeline(name) {
    var manager = new TabManager(name);
    document.querySelectorAll(".job").forEach(function (btn) {
      btn.addEventListener("click", function () {
        manager.open(btn.dataset.stage, btn.dataset.job);
      });
    });
    var runBtn = document.getElementById("run-btn");
    if (runBtn) {
      runBtn.addEventListener("click", function () { postRun(name, false); });
    }
    var resumeBtn = document.getElementById("resume-btn");
    if (resumeBtn) {
      resumeBtn.addEventListener("click", function () { postResume(name); });
    }

    async function poll() {
      try {
        var resp = await fetch("/api/pipelines/" + encodeURIComponent(name));
        if (resp.ok) { paintGraph(await resp.json()); }
      } catch (e) { /* transient */ }
      global.setTimeout(poll, 1000);
    }
    poll();
  }

  global.sandfab = { initIndex: initIndex, initPipeline: initPipeline };
})(window);
