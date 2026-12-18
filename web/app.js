/* Forge workspace UI. Plain JavaScript, no build step, no dependencies. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var state = {
    info: null,
    files: [],
    taskId: null,
    since: 0,
    polling: false,
    bubbles: {},
    agentChips: {},
    pendingTools: [],
    phases: [],
    openFile: null,
    editorDirty: false,
    activeTab: "chat",
    running: false
  };

  // ---------- small helpers ----------
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function api(path, options) {
    options = options || {};
    var init = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      init.headers["content-type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    return fetch(path, init).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
        return data;
      });
    });
  }

  function fmtArgs(args) {
    var text;
    try { text = JSON.stringify(args || {}); } catch (e) { text = String(args); }
    return text.length > 140 ? text.slice(0, 137) + "..." : text;
  }

  function scrollFeed() {
    var feed = $("feed");
    feed.scrollTop = feed.scrollHeight;
  }

  function showTab(name) {
    state.activeTab = name;
    document.querySelectorAll(".tab").forEach(function (tab) {
      tab.classList.toggle("active", tab.dataset.tab === name);
    });
    $("chatView").hidden = name !== "chat";
    $("editorView").hidden = name !== "editor";
  }

  function setStat(text, cls) {
    var pill = $("statPill");
    pill.textContent = text;
    pill.className = "statpill" + (cls ? " " + cls : "");
  }

  function addToFeed(node) {
    var feed = $("feed");
    var empty = $("emptyState");
    if (empty) empty.remove();
    feed.appendChild(node);
    scrollFeed();
    return node;
  }

  // ---------- markdown-lite for reports ----------
  function renderReport(container, markdown) {
    var lines = String(markdown || "").split("\n");
    var i = 0;
    var list = null;
    while (i < lines.length) {
      var line = lines[i];
      if (line.indexOf("```") === 0) {
        var code = [];
        i += 1;
        while (i < lines.length && lines[i].indexOf("```") !== 0) { code.push(lines[i]); i += 1; }
        i += 1;
        list = null;
        container.appendChild(el("pre", "", code.join("\n")));
        continue;
      }
      if (/^#\s+/.test(line)) {
        list = null;
        container.appendChild(el("h3", "", line.replace(/^#\s+/, "")));
      } else if (/^##\s+/.test(line)) {
        list = null;
        container.appendChild(el("h4", "", line.replace(/^##\s+/, "")));
      } else if (/^###\s+/.test(line)) {
        list = null;
        container.appendChild(el("h4", "", line.replace(/^###\s+/, "")));
      } else if (/^\s*-\s+/.test(line)) {
        if (!list) { list = el("ul"); container.appendChild(list); }
        list.appendChild(el("li", "", line.replace(/^\s*-\s+/, "")));
      } else if (/^\|/.test(line)) {
        list = null;
        var table = [];
        while (i < lines.length && /^\|/.test(lines[i])) {
          if (!/^\|[\s\-|:]+\|?\s*$/.test(lines[i])) table.push(lines[i]);
          i += 1;
        }
        container.appendChild(el("pre", "", table.join("\n")));
        continue;
      } else if (line.trim() === "") {
        list = null;
      } else {
        list = null;
        container.appendChild(el("p", "", line));
      }
      i += 1;
    }
  }

  // ---------- progress ----------
  function resetProgress() {
    $("phases").innerHTML = "";
    $("agents").innerHTML = "";
    $("progress").hidden = false;
    state.agentChips = {};
    state.phases = [];
  }

  function phaseChip(name) {
    var current = document.querySelector("#phases .chip.active");
    if (current) {
      if (current.dataset.phase === name) return;
      current.classList.remove("active");
      current.classList.add("done");
    }
    var chip = el("span", "chip active", name);
    chip.dataset.phase = name;
    $("phases").appendChild(chip);
    state.phases.push(chip);
  }

  function finishProgress(failed) {
    state.phases.forEach(function (chip) {
      chip.classList.remove("active");
      if (!chip.classList.contains("done")) chip.classList.add(failed ? "fail" : "done");
    });
    Object.keys(state.agentChips).forEach(function (key) {
      var chip = state.agentChips[key];
      if (chip.classList.contains("active")) {
        chip.classList.remove("active");
        chip.classList.add(failed ? "fail" : "done");
      }
    });
  }

  function agentChip(label) {
    if (state.agentChips[label]) return state.agentChips[label];
    var chip = el("span", "chip active", label);
    $("agents").appendChild(chip);
    state.agentChips[label] = chip;
    return chip;
  }

  // ---------- event handling ----------
  function agentBubble(agent) {
    if (state.bubbles[agent]) return state.bubbles[agent];
    var bubble = el("div", "bubble agent streaming");
    var who = el("div", "who", agent || "agent");
    var body = el("div", "body");
    bubble.appendChild(who);
    bubble.appendChild(body);
    addToFeed(bubble);
    state.bubbles[agent] = { bubble: bubble, body: body, who: who };
    return state.bubbles[agent];
  }

  function onText(agent, delta) {
    var slot = agentBubble(agent);
    slot.body.textContent += delta;
    scrollFeed();
  }

  function onMessage(agent, text) {
    var slot = agentBubble(agent);
    if (!slot.body.textContent && text) slot.body.textContent = text;
    slot.bubble.classList.remove("streaming");
  }

  function onToolStart(ev) {
    var details = el("details", "tool-row running");
    var summary = el("summary");
    summary.appendChild(el("span", "tstate", "running"));
    summary.appendChild(el("span", "tname", ev.tool));
    summary.appendChild(el("span", "targs", fmtArgs(ev.args)));
    details.appendChild(summary);
    addToFeed(details);
    state.pendingTools.push({ name: ev.tool, args: fmtArgs(ev.args), node: details, summary: summary, done: false });
  }

  function onToolEnd(ev) {
    var key = fmtArgs(ev.args);
    var slot = null;
    for (var i = 0; i < state.pendingTools.length; i++) {
      var item = state.pendingTools[i];
      if (!item.done && item.name === ev.tool && item.args === key) { slot = item; break; }
    }
    if (!slot) {
      var details = el("details", "tool-row");
      var summary = el("summary");
      summary.appendChild(el("span", "tstate", ""));
      summary.appendChild(el("span", "tname", ev.tool));
      summary.appendChild(el("span", "targs", key));
      details.appendChild(summary);
      addToFeed(details);
      slot = { name: ev.tool, args: key, node: details, summary: summary, done: false };
      state.pendingTools.push(slot);
    }
    slot.done = true;
    var failed = !!ev.is_error;
    slot.node.classList.remove("running");
    slot.node.classList.add(failed ? "fail" : "ok");
    slot.summary.firstChild.textContent = failed ? "failed" : "done";
    var output = String(ev.output || "");
    var pre = el("pre", "", output.length > 8000 ? output.slice(0, 4000) + "\n...\n" + output.slice(-3500) : output);
    slot.node.appendChild(pre);
    if (failed) slot.node.open = true;
    scrollFeed();
  }

  function onApprovalRequest(ev) {
    var card = el("div", "card");
    card.appendChild(el("div", "title", (ev.destructive ? "Destructive action needs approval: " : "Approval needed: ") + (ev.action || "")));
    card.appendChild(el("pre", "", ev.detail || ""));
    var actions = el("div", "actions");
    var allow = el("button", "btn-allow", "Allow");
    var deny = el("button", "btn-deny", "Deny");
    allow.type = "button";
    deny.type = "button";
    var resolved = false;
    function answer(ok) {
      if (resolved) return;
      resolved = true;
      allow.disabled = true;
      deny.disabled = true;
      api("/api/approve", { method: "POST", body: { task_id: state.taskId, request_id: ev.request_id, allow: ok } })
        .then(function () { card.appendChild(el("span", "muted", ok ? " Allowed." : " Denied.")); })
        .catch(function (err) { card.appendChild(el("span", "muted", " Error: " + err.message)); });
    }
    allow.addEventListener("click", function () { answer(true); });
    deny.addEventListener("click", function () { answer(false); });
    actions.appendChild(allow);
    actions.appendChild(deny);
    card.appendChild(actions);
    card.dataset.requestId = ev.request_id;
    addToFeed(card);
    var pill = $("statPill");
    pill.className = "statpill busy";
    pill.textContent = "waiting for approval";
  }

  function onApprovalResult(ev) {
    document.querySelectorAll(".card").forEach(function (card) {
      if (card.dataset.requestId === ev.request_id) {
        card.style.opacity = "0.65";
        card.appendChild(el("div", "muted", ev.allowed ? "Allowed." : "Denied."));
      }
    });
  }

  function onVerify(ev) {
    var row = el("div", "verify-row " + (ev.ok ? "pass" : "fail"));
    var text = ev.ok ? "Verification passed" : "Verification failed";
    if (ev.command) text += " — tests: " + ev.command;
    else if (ev.test_found) text += " — tests were not run";
    else text += " — no test runner found";
    row.textContent = text;
    (ev.issues || []).forEach(function (issue) { row.appendChild(el("pre", "", issue)); });
    addToFeed(row);
  }

  function onPlan(ev) {
    var box = el("details", "plan-box");
    box.appendChild(el("summary", "", "Implementation plan"));
    box.appendChild(el("div", "body", ev.text || ""));
    box.open = true;
    addToFeed(box);
  }

  function onTaskEnd(ev) {
    var report = ev.report || {};
    finishProgress(report.status !== "completed");
    var wrapper = el("div", "report");
    renderReport(wrapper, report.report || report.summary || "(no report)");
    addToFeed(wrapper);
    state.bubbles = {};
    state.pendingTools = [];
    var stats = report.stats || {};
    setStat(
      (report.status || "done") + " · " + (stats.total_tokens || 0) + " tok · " +
      ((stats.latency_ms || 0) / 1000).toFixed(1) + "s",
      report.status === "completed" ? "ok" : "err"
    );
    state.running = false;
    $("sendBtn").disabled = false;
    refreshTasks();
    refreshFiles();
  }

  function handleEvent(ev) {
    var agent = ev.label || ev.agent || "agent";
    switch (ev.kind) {
      case "task_start":
        phaseChip("start");
        break;
      case "phase":
        phaseChip(ev.name === "repair" ? "repair " + (ev.attempt || "") : ev.name);
        break;
      case "agent_start":
        agentChip(agent);
        delete state.bubbles[agent];
        break;
      case "text":
        onText(agent, ev.text || "");
        break;
      case "message":
        onMessage(agent, ev.text || "");
        break;
      case "tool_start":
        onToolStart(ev);
        break;
      case "tool_end":
        onToolEnd(ev);
        break;
      case "approval_request":
        onApprovalRequest(ev);
        break;
      case "approval_result":
        onApprovalResult(ev);
        break;
      case "verify":
        onVerify(ev);
        break;
      case "plan":
        onPlan(ev);
        break;
      case "agent_end":
        var chip = state.agentChips[agent];
        if (chip) {
          chip.classList.remove("active");
          chip.classList.add(ev.ok ? "done" : "fail");
        }
        var slot = state.bubbles[agent];
        if (slot) slot.bubble.classList.remove("streaming");
        break;
      case "notice":
        addToFeed(el("div", "system-line", ev.message || ""));
        break;
      case "error":
        addToFeed(el("div", "bubble agent", "Error: " + (ev.message || "unknown error")));
        break;
      case "task_error":
        addToFeed(el("div", "bubble agent", "Task error: " + (ev.message || "unknown error")));
        finishProgress(true);
        break;
      case "task_end":
        onTaskEnd(ev);
        break;
    }
  }

  // ---------- polling ----------
  function pollTask() {
    if (!state.polling || !state.taskId) return;
    var taskId = state.taskId;
    api("/api/task?id=" + encodeURIComponent(taskId) + "&since=" + state.since)
      .then(function (data) {
        if (taskId !== state.taskId) return;
        (data.events || []).forEach(function (ev) {
          state.since = Math.max(state.since, ev.seq || 0);
          handleEvent(ev);
        });
        if (data.status === "running") {
          setTimeout(pollTask, 300);
        } else {
          state.polling = false;
          if (data.status === "error") {
            setStat("failed", "err");
            state.running = false;
            $("sendBtn").disabled = false;
            finishProgress(true);
          }
        }
      })
      .catch(function (err) {
        addToFeed(el("div", "system-line", "Connection problem: " + err.message));
        setTimeout(pollTask, 1500);
      });
  }

  function sendMessage(text) {
    if (state.running) return;
    text = (text || "").trim();
    if (!text) return;
    state.running = true;
    $("sendBtn").disabled = true;
    setStat("working...", "busy");
    state.bubbles = {};
    state.pendingTools = [];
    state.since = 0;
    state.taskId = null;
    var empty = $("emptyState");
    if (empty) empty.remove();
    document.querySelectorAll("#feed > *").forEach(function (node) { node.remove(); });
    addToFeed(el("div", "bubble user", text));
    resetProgress();
    phaseChip("thinking");
    api("/api/chat", {
      method: "POST",
      body: {
        message: text,
        mode: $("modeSelect").value,
        provider: $("providerSelect").value,
        model: $("modelInput").value.trim(),
        auto_approve: $("autoApprove").checked
      }
    }).then(function (data) {
      state.taskId = data.task_id;
      state.since = 0;
      state.polling = true;
      pollTask();
    }).catch(function (err) {
      state.running = false;
      $("sendBtn").disabled = false;
      setStat("error", "err");
      addToFeed(el("div", "bubble agent", "Cannot start task: " + err.message));
    });
  }

  // ---------- files & editor ----------
  function refreshFiles() {
    return api("/api/files").then(function (data) {
      state.files = data.files || [];
      renderFiles();
    }).catch(function () {});
  }

  function renderFiles() {
    var filter = $("fileFilter").value.trim().toLowerCase();
    var list = $("fileList");
    list.innerHTML = "";
    var shown = 0;
    state.files.forEach(function (file) {
      if (filter && file.path.toLowerCase().indexOf(filter) === -1) return;
      shown += 1;
      var row = el("div", "file-row" + (state.openFile === file.path ? " active" : ""));
      var slash = file.path.lastIndexOf("/");
      if (slash >= 0) row.appendChild(el("span", "dir", file.path.slice(0, slash + 1)));
      row.appendChild(document.createTextNode(file.path.slice(slash + 1)));
      row.title = file.path + " (" + file.size + " bytes)";
      row.addEventListener("click", function () { openFile(file.path); });
      list.appendChild(row);
      if (shown >= 400) list.appendChild(el("div", "muted", "... more files (use the filter)"));
    });
    if (!shown) list.appendChild(el("div", "muted", state.files.length ? "No files match." : "No files yet."));
  }

  function openFile(path) {
    api("/api/file?path=" + encodeURIComponent(path)).then(function (data) {
      state.openFile = data.path;
      state.editorDirty = false;
      $("editorPath").textContent = data.path;
      $("editorStatus").textContent = data.lang || "";
      $("editor").value = data.content;
      $("editor").disabled = false;
      $("editorDot").hidden = true;
      renderFiles();
      showTab("editor");
    }).catch(function (err) {
      setStat("cannot open file: " + err.message, "err");
    });
  }

  function saveFile() {
    if (!state.openFile) return;
    api("/api/file", { method: "POST", body: { path: state.openFile, content: $("editor").value } }).then(function (data) {
      state.editorDirty = false;
      $("editorDot").hidden = true;
      if (data.warning) {
        $("editorStatus").textContent = "saved with warning: " + data.warning;
        $("editorStatus").style.color = "var(--warn)";
      } else {
        $("editorStatus").textContent = "saved (" + data.bytes + " bytes)";
        $("editorStatus").style.color = "var(--ok)";
      }
      refreshFiles();
      refreshTasks();
    }).catch(function (err) {
      $("editorStatus").textContent = "save failed: " + err.message;
      $("editorStatus").style.color = "var(--err)";
    });
  }

  function reloadFile() {
    if (!state.openFile) return;
    if (state.editorDirty && !window.confirm("Discard unsaved changes?")) return;
    openFile(state.openFile);
  }

  // ---------- tasks ----------
  function refreshTasks() {
    return api("/api/tasks").then(function (data) {
      var list = $("taskList");
      list.innerHTML = "";
      var tasks = data.tasks || [];
      if (!tasks.length) {
        list.appendChild(el("div", "muted", "No tasks yet."));
        return;
      }
      tasks.slice(0, 12).forEach(function (task) {
        var row = el("div", "task-row");
        row.appendChild(el("div", "t", task.prompt || "(no prompt)"));
        var meta = el("div", "meta");
        meta.appendChild(el("span", "badge " + (task.status || ""), task.status || "done"));
        var when = new Date((task.time || 0) * 1000);
        meta.appendChild(el("span", "", when.toLocaleString()));
        row.appendChild(meta);
        row.title = task.summary || "";
        row.addEventListener("click", function () {
          showTab("chat");
          addToFeed(el("div", "bubble user", task.prompt || ""));
          var wrap = el("div", "report");
          renderReport(wrap, "## Summary\n" + (task.summary || "(no summary)") + "\n\n**Status:** " + (task.status || ""));
          addToFeed(wrap);
        });
        list.appendChild(row);
      });
    }).catch(function () {});
  }

  // ---------- terminal ----------
  function runTerminal(command, confirm) {
    var out = $("termOut");
    out.textContent += "$ " + command + "\n";
    out.scrollTop = out.scrollHeight;
    api("/api/terminal", { method: "POST", body: { command: command, confirm: !!confirm } })
      .then(function (data) {
        if (data.needs_confirm) {
          if (window.confirm("This command looks destructive:\n\n" + command + "\n\nRun it anyway?")) {
            runTerminal(command, true);
          } else {
            out.textContent += "(cancelled)\n";
          }
        } else {
          out.textContent += (data.output || "(no output)") + "\n\n";
        }
        out.scrollTop = out.scrollHeight;
      })
      .catch(function (err) {
        out.textContent += "Error: " + err.message + "\n\n";
        out.scrollTop = out.scrollHeight;
      });
  }

  // ---------- settings ----------
  function loadModels() {
    var provider = $("providerSelect").value;
    if (!provider) return;
    api("/api/models?provider=" + encodeURIComponent(provider)).then(function (data) {
      var list = $("modelList");
      list.innerHTML = "";
      (data.models || []).forEach(function (name) {
        var option = document.createElement("option");
        option.value = name;
        list.appendChild(option);
      });
    }).catch(function () {});
    updateActiveModel();
  }

  function updateActiveModel() {
    var provider = $("providerSelect").value;
    var info = state.info && state.info.providers ? state.info.providers[provider === "auto" ? "auto" : provider] : null;
    var resolved = provider;
    if (provider === "auto" && state.info && state.info.providers) {
      resolved = "ollama";
      ["anthropic", "openai", "gemini"].forEach(function (name) {
        if (resolved === "ollama" && state.info.providers[name] && state.info.providers[name].ready) resolved = name;
      });
    }
    var meta = state.info && state.info.providers ? state.info.providers[resolved] : null;
    var model = $("modelInput").value.trim() || (meta ? meta.default_model : "");
    $("modelInput").placeholder = meta ? meta.default_model : "default";
    $("activeModel").textContent = resolved + " / " + model;
  }

  function init() {
    api("/api/state").then(function (data) {
      state.info = data;
      $("rootName").textContent = data.root;
      $("termCwd").textContent = data.root_path;
      $("maxStepsInput").value = data.settings.max_steps || 25;
      $("autoApprove").checked = !!data.settings.auto_approve;
      $("modeSelect").value = data.settings.mode || "solo";

      var select = $("providerSelect");
      select.innerHTML = "";
      var autoOption = el("option", "", "auto");
      autoOption.value = "auto";
      select.appendChild(autoOption);
      var order = ["anthropic", "openai", "gemini", "ollama"];
      order.forEach(function (name) {
        var meta = data.providers[name];
        if (!meta) return;
        var option = el("option", "", name + (meta.ready ? "" : " (no key)"));
        option.value = name;
        select.appendChild(option);
      });
      select.value = data.settings.provider || "auto";
      if (select.value !== (data.settings.provider || "auto")) select.value = "auto";
      $("modelInput").value = data.settings.model || "";
      updateActiveModel();
      loadModels();
    }).catch(function (err) {
      setStat("server error: " + err.message, "err");
    });

    refreshFiles();
    refreshTasks();
    if (window.innerWidth > 900) $("input").focus();

    // tabs
    document.querySelectorAll(".tab").forEach(function (tab) {
      tab.addEventListener("click", function () { showTab(tab.dataset.tab); });
    });

    // composer
    $("composer").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var text = $("input").value;
      $("input").value = "";
      sendMessage(text);
    });
    $("input").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        $("composer").requestSubmit();
      }
    });

    // header controls
    $("providerSelect").addEventListener("change", function () {
      $("modelInput").value = "";
      updateActiveModel();
      loadModels();
    });
    $("modelInput").addEventListener("input", updateActiveModel);
    $("loadModels").addEventListener("click", loadModels);
    $("autoApprove").addEventListener("change", function () {
      api("/api/settings", { method: "POST", body: { auto_approve: $("autoApprove").checked } }).catch(function () {});
    });
    $("modeSelect").addEventListener("change", function () {
      api("/api/settings", { method: "POST", body: { mode: $("modeSelect").value } }).catch(function () {});
    });
    $("saveSettings").addEventListener("click", function () {
      api("/api/settings", {
        method: "POST",
        body: {
          provider: $("providerSelect").value,
          model: $("modelInput").value.trim(),
          mode: $("modeSelect").value,
          auto_approve: $("autoApprove").checked,
          max_steps: parseInt($("maxStepsInput").value, 10) || 25
        }
      }).then(function () {
        $("settingsMsg").textContent = "saved";
        setTimeout(function () { $("settingsMsg").textContent = ""; }, 2000);
      }).catch(function (err) {
        $("settingsMsg").textContent = "error: " + err.message;
      });
    });

    // explorer
    $("refreshFiles").addEventListener("click", refreshFiles);
    $("fileFilter").addEventListener("input", renderFiles);

    // editor
    $("saveFile").addEventListener("click", saveFile);
    $("reloadFile").addEventListener("click", reloadFile);
    $("editor").addEventListener("input", function () {
      if (!state.editorDirty) {
        state.editorDirty = true;
        $("editorDot").hidden = false;
      }
      $("editorStatus").textContent = "unsaved changes";
      $("editorStatus").style.color = "var(--warn)";
    });
    document.addEventListener("keydown", function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
        if (state.activeTab === "editor") {
          ev.preventDefault();
          saveFile();
        }
      }
    });

    // terminal
    $("termForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var command = $("termInput").value.trim();
      if (!command) return;
      $("termInput").value = "";
      runTerminal(command, false);
    });
    $("termClear").addEventListener("click", function () { $("termOut").textContent = ""; });

    window.addEventListener("beforeunload", function (ev) {
      if (state.editorDirty) {
        ev.preventDefault();
        ev.returnValue = "";
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
