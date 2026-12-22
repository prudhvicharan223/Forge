/* Forge workspace UI. Plain JavaScript, no build step, no dependencies. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var state = {
    info: null,
    files: [],
    tasks: [],
    taskId: null,
    since: 0,
    polling: false,
    bubbles: {},
    agentChips: {},
    pendingTools: [],
    phases: [],
    commMessages: [],
    conflicts: [],
    toolCount: 0,
    taskStartTs: 0,
    elapsedTimer: null,
    openFile: null,
    editorDirty: false,
    activeTab: "chat",
    running: false,
    termHistory: [],
    termHistIdx: -1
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
    $("intelView").hidden = name !== "intel";
    $("ollamaView").hidden = name !== "ollama";
    if (name === "intel") {
      refreshIndex();
      refreshMemory();
    }
    if (name === "ollama") {
      refreshOllamaPanel();
    }
  }

  function setStat(text, cls) {
    var pill = $("statPill");
    pill.textContent = text;
    pill.className = "statpill" + (cls ? " " + cls : "");
  }

  function setRunning(flag) {
    state.running = !!flag;
    $("sendBtn").disabled = !!flag;
    $("stopBtn").hidden = !flag;
    if (flag) {
      state.taskStartTs = Date.now();
      if (state.elapsedTimer) clearInterval(state.elapsedTimer);
      state.elapsedTimer = setInterval(updateLiveStats, 500);
    } else if (state.elapsedTimer) {
      clearInterval(state.elapsedTimer);
      state.elapsedTimer = null;
    }
  }

  function updateLiveStats(finalStats) {
    var box = $("liveStats");
    if (!box) return;
    if (finalStats) {
      var parts = [
        (finalStats.latency_ms / 1000).toFixed(1) + "s",
        (finalStats.llm_calls || 0) + " llm",
        (finalStats.tool_calls || 0) + " tools",
        (finalStats.total_tokens || 0) + " tok"
      ];
      if (finalStats.dedup_hits) parts.push(finalStats.dedup_hits + " dedup");
      if (finalStats.max_rss_mb) parts.push(finalStats.max_rss_mb + "MB");
      box.textContent = parts.join(" · ");
      return;
    }
    var elapsed = state.taskStartTs ? ((Date.now() - state.taskStartTs) / 1000).toFixed(1) : "0.0";
    box.textContent = elapsed + "s · " + state.toolCount + " tools · " + state.commMessages.length + " msgs";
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

  // ---------- progress & agent communication ----------
  function resetProgress() {
    $("phases").innerHTML = "";
    $("agents").innerHTML = "";
    $("commList").innerHTML = "";
    $("commCount").textContent = "0";
    $("conflictBadge").hidden = true;
    $("commPanel").hidden = true;
    $("commPanel").open = false;
    $("progress").hidden = false;
    state.agentChips = {};
    state.phases = [];
    state.commMessages = [];
    state.conflicts = [];
    state.toolCount = 0;
    updateLiveStats();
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

  function onAgentMessage(msg) {
    if (!msg) return;
    state.commMessages.push(msg);
    $("commPanel").hidden = false;
    $("commCount").textContent = String(state.commMessages.length);
    var item = el("div", "comm-item " + (msg.kind || ""));
    item.appendChild(el("span", "route", (msg.sender || "?") + " → " + (msg.recipient || "all") + " [" + (msg.kind || "info") + "]"));
    var text = (msg.subject ? msg.subject + " — " : "") + (msg.body || "").slice(0, 220);
    item.appendChild(document.createTextNode(text));
    $("commList").appendChild(item);
    updateLiveStats();
  }

  function onConflicts(list) {
    if (!list || !list.length) return;
    state.conflicts = list;
    $("commPanel").hidden = false;
    $("commPanel").open = true;
    var badge = $("conflictBadge");
    badge.hidden = false;
    badge.textContent = list.length + " conflict" + (list.length === 1 ? "" : "s");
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
    state.toolCount += 1;
    updateLiveStats();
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
    setStat("waiting for approval", "busy");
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
    if (ev.diagnosis && ev.diagnosis.brief) {
      row.appendChild(el("pre", "", ev.diagnosis.brief));
    }
    (ev.issues || []).forEach(function (issue) { row.appendChild(el("pre", "", issue)); });
    addToFeed(row);
  }

  function onPlan(ev) {
    var box = el("details", "plan-box");
    var label = "Implementation plan";
    if (ev.task_plan && ev.task_plan.specialists && ev.task_plan.specialists.length) {
      label += " (" + ev.task_plan.complexity + " · " + ev.task_plan.specialists.join(", ") + ")";
    }
    box.appendChild(el("summary", "", label));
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
    updateLiveStats(stats);
    setStat(
      (report.status || "done") + " · " + (stats.total_tokens || 0) + " tok · " +
      ((stats.latency_ms || 0) / 1000).toFixed(1) + "s",
      report.status === "completed" ? "ok" : "err"
    );
    setRunning(false);
    refreshTasks();
    refreshFiles();
    refreshRuntimeMeta();
  }

  function handleEvent(ev) {
    var agent = ev.label || ev.agent || "agent";
    switch (ev.kind) {
      case "task_start":
        phaseChip("start");
        if (ev.execution) updateExecBadge(ev.execution, ev.local_only);
        break;
      case "phase":
        phaseChip(ev.name === "repair" ? "repair " + (ev.attempt || "") : ev.name);
        break;
      case "agent_start":
        agentChip(agent);
        delete state.bubbles[agent];
        break;
      case "agent_message":
        onAgentMessage(ev.message);
        break;
      case "conflicts":
        onConflicts(ev.conflicts);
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
          setTimeout(pollTask, 280);
        } else {
          state.polling = false;
          if (data.status === "error") {
            setStat("failed", "err");
            setRunning(false);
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
    setRunning(true);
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
        auto_approve: $("autoApprove").checked,
        max_steps: parseInt($("maxStepsInput").value, 10) || 25,
        max_repairs: parseInt($("maxRepairsInput").value, 10)
      }
    }).then(function (data) {
      state.taskId = data.task_id;
      state.since = 0;
      state.polling = true;
      pollTask();
    }).catch(function (err) {
      setRunning(false);
      setStat("error", "err");
      addToFeed(el("div", "bubble agent", "Cannot start task: " + err.message));
    });
  }

  function cancelTask() {
    if (!state.taskId) return;
    $("stopBtn").disabled = true;
    api("/api/cancel", { method: "POST", body: { task_id: state.taskId } })
      .then(function () { setStat("stopping...", "busy"); })
      .catch(function () {})
      .finally(function () { $("stopBtn").disabled = false; });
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

  function updateEditorGutter() {
    var editor = $("editor");
    var count = (editor.value || "").split("\n").length;
    var lines = [];
    for (var i = 1; i <= count; i++) lines.push(String(i));
    $("editorGutter").textContent = lines.join("\n");
  }

  function updateCursorPos() {
    var editor = $("editor");
    var before = (editor.value || "").slice(0, editor.selectionStart || 0).split("\n");
    $("editorCursor").textContent = "Ln " + before.length + ", Col " + (before[before.length - 1].length + 1);
  }

  function showEditorBanner(text, cls) {
    var banner = $("editorBanner");
    if (!text) {
      banner.hidden = true;
      banner.textContent = "";
      return;
    }
    banner.hidden = false;
    banner.className = "editor-banner" + (cls ? " " + cls : "");
    banner.textContent = text;
  }

  function openFile(path) {
    api("/api/file?path=" + encodeURIComponent(path)).then(function (data) {
      state.openFile = data.path;
      state.editorDirty = false;
      $("editorPath").textContent = data.path;
      $("editorStatus").textContent = (data.lang || "text") + " · " + data.size + "B";
      $("editorStatus").style.color = "";
      $("editor").value = data.content;
      $("editor").disabled = false;
      $("editorDot").hidden = true;
      updateEditorGutter();
      updateCursorPos();
      showEditorBanner("");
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
        $("editorStatus").textContent = "saved with warning";
        $("editorStatus").style.color = "var(--warn)";
        showEditorBanner("Syntax warning: " + data.warning, "warn");
      } else {
        $("editorStatus").textContent = "saved (" + data.bytes + " bytes)";
        $("editorStatus").style.color = "var(--ok)";
        showEditorBanner("");
      }
      refreshFiles();
      refreshTasks();
    }).catch(function (err) {
      $("editorStatus").textContent = "save failed";
      $("editorStatus").style.color = "var(--err)";
      showEditorBanner("Save failed: " + err.message, "warn");
    });
  }

  function reloadFile() {
    if (!state.openFile) return;
    if (state.editorDirty && !window.confirm("Discard unsaved changes?")) return;
    openFile(state.openFile);
  }

  function checkImpact() {
    if (!state.openFile) return;
    api("/api/impact?path=" + encodeURIComponent(state.openFile)).then(function (data) {
      var parts = ["Impact for " + state.openFile + ":"];
      parts.push("deps=" + ((data.dependencies || []).join(", ") || "none"));
      parts.push("direct dependents=" + ((data.direct || []).join(", ") || "none"));
      if (data.transitive && data.transitive.length) parts.push("transitive=" + data.transitive.join(", "));
      if (data.affected_tests && data.affected_tests.length) parts.push("tests=" + data.affected_tests.join(", "));
      showEditorBanner(parts.join("  |  "), "ok");
    }).catch(function (err) {
      showEditorBanner("Impact error: " + err.message, "warn");
    });
  }

  // ---------- code intelligence & memory ----------
  function runCodeSearch(query) {
    var box = $("searchResults");
    box.innerHTML = "";
    query = (query || "").trim();
    if (!query) return;
    api("/api/search?q=" + encodeURIComponent(query)).then(function (data) {
      var matches = data.matches || [];
      if (!matches.length) {
        box.appendChild(el("div", "muted", "No relevant files found."));
        return;
      }
      matches.forEach(function (m) {
        var row = el("div", "intel-row clickable");
        var head = el("div", "row-head");
        head.appendChild(el("span", "path", m.path));
        head.appendChild(el("span", "score", "score " + m.score));
        row.appendChild(head);
        if (m.matched && m.matched.length) {
          row.appendChild(el("div", "meta", "matched: " + m.matched.join(", ")));
        }
        row.addEventListener("click", function () { openFile(m.path); });
        box.appendChild(row);
      });
    }).catch(function (err) {
      box.appendChild(el("div", "muted", "Search error: " + err.message));
    });
  }

  function refreshIndex() {
    var box = $("archSummary");
    box.innerHTML = "";
    api("/api/index").then(function (data) {
      box.appendChild(el("div", "intel-row", data.summary || ""));
      var arch = data.architecture || {};
      if (arch.hubs && arch.hubs.length) {
        var hubsRow = el("div", "intel-row");
        hubsRow.appendChild(el("strong", "", "Core hub modules: "));
        hubsRow.appendChild(document.createTextNode(
          arch.hubs.map(function (h) { return h[0] + " (" + h[1] + " refs)"; }).join(", ")
        ));
        box.appendChild(hubsRow);
      }
      if (arch.cycles && arch.cycles.length) {
        var cycRow = el("div", "intel-row");
        cycRow.appendChild(el("strong", "", "Circular imports: "));
        cycRow.appendChild(document.createTextNode(
          arch.cycles.map(function (c) { return c.join(" → "); }).join(" | ")
        ));
        box.appendChild(cycRow);
      } else {
        box.appendChild(el("div", "intel-row meta", "No circular imports detected."));
      }
    }).catch(function (err) {
      box.appendChild(el("div", "muted", "Index error: " + err.message));
    });
  }

  function refreshMemory() {
    var box = $("memoryList");
    box.innerHTML = "";
    api("/api/memory").then(function (data) {
      var notes = data.notes || {};
      var arch = data.architecture || {};
      var prefs = data.preferences || {};
      var empty = true;
      Object.keys(arch).sort().forEach(function (k) {
        empty = false;
        var row = el("div", "intel-row");
        var head = el("div", "row-head");
        head.appendChild(el("span", "path", "[arch] " + k));
        row.appendChild(head);
        row.appendChild(el("div", "meta", arch[k]));
        box.appendChild(row);
      });
      Object.keys(prefs).sort().forEach(function (k) {
        empty = false;
        var row = el("div", "intel-row");
        row.appendChild(el("span", "path", "[pref] " + k + ": "));
        row.appendChild(document.createTextNode(prefs[k]));
        box.appendChild(row);
      });
      Object.keys(notes).sort().forEach(function (k) {
        empty = false;
        var row = el("div", "intel-row");
        var head = el("div", "row-head");
        head.appendChild(el("span", "path", k));
        var del = el("button", "ghost small", "Delete");
        del.type = "button";
        del.addEventListener("click", function () {
          api("/api/memory", { method: "POST", body: { action: "delete", key: k } })
            .then(refreshMemory).catch(function () {});
        });
        head.appendChild(del);
        row.appendChild(head);
        row.appendChild(el("div", "meta", notes[k]));
        box.appendChild(row);
      });
      if (empty) box.appendChild(el("div", "muted", "No saved memory notes yet."));
    }).catch(function (err) {
      box.appendChild(el("div", "muted", "Memory error: " + err.message));
    });
  }

  function refreshRuntimeMeta() {
    api("/api/stats").then(function (data) {
      var cache = data.cache || {};
      var mem = data.memory || {};
      $("runtimeMeta").textContent =
        "v" + (data.version || "?") +
        " · cache " + (cache.hits || 0) + "h/" + (cache.misses || 0) + "m" +
        " · mem " + (mem.notes || 0) + "n/" + (mem.tasks || 0) + "t";
    }).catch(function () {});
  }

  // ---------- tasks ----------
  function refreshTasks() {
    return api("/api/tasks").then(function (data) {
      state.tasks = data.tasks || [];
      renderTasks();
    }).catch(function () {});
  }

  function renderTasks() {
    var filter = ($("taskFilter").value || "").trim().toLowerCase();
    var list = $("taskList");
    list.innerHTML = "";
    var shown = state.tasks.filter(function (t) {
      if (!filter) return true;
      return (t.prompt || "").toLowerCase().indexOf(filter) !== -1 ||
             (t.status || "").toLowerCase().indexOf(filter) !== -1;
    });
    if (!shown.length) {
      list.appendChild(el("div", "muted", state.tasks.length ? "No tasks match." : "No tasks yet."));
      return;
    }
    shown.slice(0, 15).forEach(function (task) {
      var row = el("div", "task-row");
      row.appendChild(el("div", "t", task.prompt || "(no prompt)"));
      var meta = el("div", "meta");
      meta.appendChild(el("span", "badge " + (task.status || ""), task.status || "done"));
      if (task.mode) meta.appendChild(el("span", "", task.mode));
      var st = task.stats || {};
      if (st.total_tokens) meta.appendChild(el("span", "", st.total_tokens + "t"));
      row.appendChild(meta);
      row.title = task.summary || "";
      row.addEventListener("click", function () {
        showTab("chat");
        addToFeed(el("div", "bubble user", task.prompt || ""));
        var wrap = el("div", "report");
        var md = "## Summary\n" + (task.summary || "(no summary)") + "\n\n**Status:** " + (task.status || "");
        if (task.changed && task.changed.length) md += "\n\n## Changed files\n" + task.changed.map(function (f) { return "- " + f; }).join("\n");
        renderReport(wrap, md);
        addToFeed(wrap);
      });
      list.appendChild(row);
    });
  }

  // ---------- terminal ----------
  function runTerminal(command, confirm) {
    if (!confirm && command) {
      if (!state.termHistory.length || state.termHistory[state.termHistory.length - 1] !== command) {
        state.termHistory.push(command);
        if (state.termHistory.length > 50) state.termHistory.shift();
      }
      state.termHistIdx = state.termHistory.length;
    }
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

  function updateExecBadge(mode, localOnly) {
    var badge = $("execBadge");
    if (!badge) return;
    var isLocal = mode === "local";
    badge.textContent = isLocal ? (localOnly ? "LOCAL · PRIV" : "LOCAL") : "CLOUD";
    badge.className = "exec-badge " + (isLocal ? "local" : "cloud");
    badge.title = isLocal
      ? "Prompts stay on your configured local Ollama server"
      : "Prompts are sent to the selected cloud provider API";
  }

  function updateActiveModel() {
    var provider = $("providerSelect").value;
    var resolved = provider;
    if (provider === "auto" && state.info && state.info.providers) {
      resolved = "ollama";
      ["anthropic", "openai", "gemini"].forEach(function (name) {
        if (resolved === "ollama" && state.info.providers[name] && state.info.providers[name].ready) resolved = name;
      });
    }
    var meta = state.info && state.info.providers ? state.info.providers[resolved] : null;
    var localOnly = !!(state.info && state.info.settings && state.info.settings.local_only);
    if (localOnly) resolved = "ollama";
    var model = $("modelInput").value.trim() || (meta ? meta.default_model : "");
    $("modelInput").placeholder = meta ? meta.default_model : "default";
    $("activeModel").textContent = resolved + " / " + model;
    var isLocal = meta ? !!meta.is_local : resolved === "ollama";
    updateExecBadge(isLocal ? "local" : "cloud", localOnly);
  }

  // ---------- local ai / ollama ----------
  var pullState = { id: null, timer: null };

  function fillOllamaConfig(settings) {
    if (!settings) return;
    $("cfgOllamaHost").value = settings.ollama_host || "";
    $("cfgOllamaTemp").value = settings.ollama_temperature !== undefined ? settings.ollama_temperature : 0.2;
    $("cfgOllamaTopP").value = settings.ollama_top_p !== undefined ? settings.ollama_top_p : 0.9;
    $("cfgOllamaCtx").value = settings.ollama_num_ctx || 0;
    $("cfgOllamaMaxTok").value = settings.ollama_max_tokens || 4096;
    $("cfgOllamaTimeout").value = settings.ollama_timeout || 600;
    $("cfgOllamaKeepAlive").value = settings.ollama_keep_alive || "5m";
    $("cfgOllamaParallel").value = settings.ollama_parallel || 1;
    $("cfgOllamaToolMode").value = settings.ollama_tool_mode || "auto";
    $("cfgLocalOnly").checked = !!settings.local_only;
  }

  function refreshOllamaPanel() {
    loadOllamaStatus();
    loadHardwareInfo();
    loadOllamaModels();
  }

  function loadOllamaStatus() {
    var box = $("ollamaStatusBody");
    box.innerHTML = "";
    box.appendChild(el("div", "muted", "Checking Ollama…"));
    return api("/api/ollama/status").then(function (st) {
      box.innerHTML = "";
      var row = el("div", "intel-row");
      var head = el("div", "row-head");
      head.appendChild(el("span", "path", st.url));
      head.appendChild(el("span", "tier-chip " + (st.running ? "" : "warn"),
        st.running ? ("running" + (st.version ? " v" + st.version : "")) : "offline"));
      row.appendChild(head);
      row.appendChild(el("div", "meta",
        "CLI installed: " + (st.installed ? "yes" : "no") +
        " · Local endpoint: " + (st.is_local ? "yes (private)" : "no (remote URL)") +
        " · Installed models: " + (st.models_count || 0) +
        " · Loaded in memory: " + (st.running_count || 0)));
      if (st.guidance) row.appendChild(el("div", "meta", st.guidance));
      box.appendChild(row);
    }).catch(function (err) {
      box.innerHTML = "";
      box.appendChild(el("div", "intel-row", "Error checking Ollama: " + err.message));
    });
  }

  function loadHardwareInfo() {
    var box = $("hardwareBody");
    return api("/api/hardware").then(function (data) {
      var hw = data.hardware || {};
      var rec = data.recommendations || {};
      var g = hw.gpu || {};
      box.innerHTML = "";
      var row = el("div", "intel-row");
      var ram = hw.ram_total_gb ? (hw.ram_total_gb + " GB RAM (" + (hw.ram_available_gb || "?") + " GB free)") : "RAM unknown";
      var gpu = g.available
        ? ((g.name || g.vendor || "GPU") + (g.vram_gb ? " (" + g.vram_gb + " GB VRAM)" : "") + " · " + (g.backend || "GPU"))
        : "No dedicated GPU detected (CPU mode)";
      row.appendChild(el("div", "path", (hw.os || "OS") + " · " + (hw.cpu_count || "?") + " CPU cores · " + ram));
      row.appendChild(el("div", "meta", "Compute: " + gpu + (hw.disk_free_gb ? " · Free disk: " + hw.disk_free_gb + " GB" : "")));
      row.appendChild(el("div", "meta", "Recommended tier: " + (rec.tier || "?") +
        " · Suggested ctx: " + (rec.recommended_ctx || 4096) + " tokens · Parallel: " + (rec.recommended_parallel || 1)));
      if (rec.execution_guidance) row.appendChild(el("div", "meta", rec.execution_guidance));
      box.appendChild(row);
      (rec.recommended_models || []).forEach(function (item) {
        var r = el("div", "intel-row");
        var h = el("div", "row-head");
        h.appendChild(el("span", "path", item.name));
        var useBtn = el("button", "ghost small", "Pull");
        useBtn.type = "button";
        useBtn.addEventListener("click", function () {
          $("pullModelInput").value = item.name;
          startPull(item.name);
        });
        h.appendChild(useBtn);
        r.appendChild(h);
        r.appendChild(el("div", "meta", (item.size_label || "") + (item.ram_gb ? " (~" + item.ram_gb + " GB RAM)" : "") + " — " + (item.note || "")));
        box.appendChild(r);
      });
    }).catch(function () {
      box.textContent = "Could not detect hardware info.";
    });
  }

  function loadOllamaModels() {
    var box = $("ollamaModelsList");
    var meta = $("ollamaModelsMeta");
    return api("/api/ollama/models").then(function (data) {
      var models = data.models || [];
      var running = data.running || [];
      meta.textContent = models.length + " installed · " + running.length + " loaded";
      box.innerHTML = "";
      if (!models.length) {
        box.appendChild(el("div", "muted", "No local models installed yet. Pull a model above to get started."));
        return;
      }
      models.forEach(function (m) {
        var row = el("div", "intel-row");
        var head = el("div", "row-head");
        var title = el("span", "path", m.name);
        head.appendChild(title);
        var actions = el("div", "model-actions");
        if (m.loaded) {
          actions.appendChild(el("span", "tier-chip loaded", "loaded · " + (m.processor || "CPU")));
        }
        var useBtn = el("button", "primary small", "Use");
        useBtn.type = "button";
        useBtn.addEventListener("click", function () {
          $("providerSelect").value = "ollama";
          $("modelInput").value = m.name;
          api("/api/settings", { method: "POST", body: { provider: "ollama", model: m.name } })
            .then(function () {
              if (state.info && state.info.settings) {
                state.info.settings.provider = "ollama";
                state.info.settings.model = m.name;
              }
              updateActiveModel();
              setStat("model: " + m.name, "ok");
            }).catch(function () {});
        });
        var infoBtn = el("button", "ghost small", "Info");
        infoBtn.type = "button";
        infoBtn.addEventListener("click", function () { showOllamaModelInfo(m.name); });
        var delBtn = el("button", "danger small", "Delete");
        delBtn.type = "button";
        delBtn.addEventListener("click", function () { deleteOllamaModel(m.name); });
        actions.appendChild(useBtn);
        actions.appendChild(infoBtn);
        actions.appendChild(delBtn);
        head.appendChild(actions);
        row.appendChild(head);
        var details = [m.size_label || ""];
        if (m.family) details.push(m.family);
        if (m.parameter_size) details.push(m.parameter_size);
        if (m.quantization_level) details.push(m.quantization_level);
        if (m.loaded && m.context_length) details.push("ctx " + m.context_length);
        row.appendChild(el("div", "meta", details.filter(Boolean).join(" · ")));
        box.appendChild(row);
      });
    }).catch(function (err) {
      meta.textContent = "offline";
      box.innerHTML = "";
      box.appendChild(el("div", "intel-row", err.message));
    });
  }

  function showOllamaModelInfo(name) {
    $("ollamaInfoCard").hidden = false;
    $("ollamaInfoTitle").textContent = "Model Info — " + name;
    $("ollamaInfoBody").textContent = "Loading /api/show…";
    api("/api/ollama/show?name=" + encodeURIComponent(name)).then(function (data) {
      var lines = [
        "Name:            " + data.name,
        "Family:          " + (data.family || "?"),
        "Parameters:      " + (data.parameter_size || "?"),
        "Quantization:    " + (data.quantization_level || "?"),
        "Context window:  " + (data.context_length || "unknown"),
        "Capabilities:    " + ((data.capabilities || []).join(", ") || "not reported"),
        "Native tools:    " + (data.supports_tools === true ? "yes" : data.supports_tools === false ? "no (Forge will use structured fallback)" : "unknown")
      ];
      if (data.parameters) lines.push("\nDefault parameters:\n" + data.parameters);
      $("ollamaInfoBody").textContent = lines.join("\n");
    }).catch(function (err) {
      $("ollamaInfoBody").textContent = "Error: " + err.message;
    });
  }

  function deleteOllamaModel(name) {
    if (!window.confirm("Delete local Ollama model '" + name + "'? This frees disk space and can be re-downloaded later.")) return;
    api("/api/ollama/delete", { method: "POST", body: { name: name, confirm: true } })
      .then(function () {
        loadOllamaModels();
        loadOllamaStatus();
        loadModels();
      }).catch(function (err) {
        window.alert("Delete failed: " + err.message);
      });
  }

  function startPull(name) {
    name = (name || "").trim();
    if (!name) return;
    $("pullProgress").hidden = false;
    $("pullFill").style.width = "0%";
    $("pullLabel").textContent = "Starting download of " + name + "…";
    $("pullModelBtn").disabled = true;
    $("cancelPullBtn").hidden = false;
    api("/api/ollama/pull", { method: "POST", body: { name: name } }).then(function (job) {
      pullState.id = job.id;
      pollPull();
    }).catch(function (err) {
      $("pullLabel").textContent = "Error: " + err.message;
      $("pullModelBtn").disabled = false;
      $("cancelPullBtn").hidden = true;
    });
  }

  function pollPull() {
    if (!pullState.id) return;
    api("/api/ollama/pull?id=" + encodeURIComponent(pullState.id)).then(function (job) {
      $("pullFill").style.width = (job.percent || 0) + "%";
      var label = (job.status || "") + " · " + (job.percent || 0) + "%";
      if (job.total > 0) label += " (" + job.completed_label + " / " + job.total_label + ")";
      if (job.error) label += " — " + job.error;
      $("pullLabel").textContent = label;
      if (job.done) {
        pullState.id = null;
        $("pullModelBtn").disabled = false;
        $("cancelPullBtn").hidden = true;
        loadOllamaModels();
        loadOllamaStatus();
        loadModels();
      } else {
        pullState.timer = setTimeout(pollPull, 350);
      }
    }).catch(function (err) {
      $("pullLabel").textContent = "Error: " + err.message;
      $("pullModelBtn").disabled = false;
      $("cancelPullBtn").hidden = true;
    });
  }

  function saveOllamaConfig() {
    var payload = {
      ollama_host: $("cfgOllamaHost").value.trim(),
      ollama_temperature: parseFloat($("cfgOllamaTemp").value),
      ollama_top_p: parseFloat($("cfgOllamaTopP").value),
      ollama_num_ctx: parseInt($("cfgOllamaCtx").value, 10) || 0,
      ollama_max_tokens: parseInt($("cfgOllamaMaxTok").value, 10) || 4096,
      ollama_timeout: parseInt($("cfgOllamaTimeout").value, 10) || 600,
      ollama_keep_alive: $("cfgOllamaKeepAlive").value.trim() || "5m",
      ollama_parallel: parseInt($("cfgOllamaParallel").value, 10) || 1,
      ollama_tool_mode: $("cfgOllamaToolMode").value,
      local_only: $("cfgLocalOnly").checked
    };
    api("/api/settings", { method: "POST", body: payload }).then(function (res) {
      if (state.info) state.info.settings = res.settings;
      if (payload.local_only) $("providerSelect").value = "ollama";
      $("ollamaCfgStatus").textContent = "saved";
      updateActiveModel();
      refreshOllamaPanel();
      setTimeout(function () { $("ollamaCfgStatus").textContent = ""; }, 2000);
    }).catch(function (err) {
      $("ollamaCfgStatus").textContent = "error: " + err.message;
    });
  }

  function init() {
    api("/api/state").then(function (data) {
      state.info = data;
      $("rootName").textContent = data.root;
      $("termCwd").textContent = data.root_path;
      $("maxStepsInput").value = data.settings.max_steps || 25;
      $("maxRepairsInput").value = data.settings.max_repairs !== undefined ? data.settings.max_repairs : 2;
      $("autoApprove").checked = !!data.settings.auto_approve;
      $("modeSelect").value = data.settings.mode || "solo";

      var select = $("providerSelect");
      select.innerHTML = "";
      var autoOption = el("option", "", "auto");
      autoOption.value = "auto";
      select.appendChild(autoOption);
      ["anthropic", "openai", "gemini", "ollama"].forEach(function (name) {
        var meta = data.providers[name];
        if (!meta) return;
        var option = el("option", "", name + (meta.ready ? "" : " (no key)"));
        option.value = name;
        select.appendChild(option);
      });
      select.value = data.settings.provider || "auto";
      if (select.value !== (data.settings.provider || "auto")) select.value = "auto";
      $("modelInput").value = data.settings.model || "";
      fillOllamaConfig(data.settings);
      updateActiveModel();
      loadModels();
      refreshRuntimeMeta();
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
    $("stopBtn").addEventListener("click", cancelTask);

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
      var repairs = parseInt($("maxRepairsInput").value, 10);
      if (isNaN(repairs)) repairs = 2;
      api("/api/settings", {
        method: "POST",
        body: {
          provider: $("providerSelect").value,
          model: $("modelInput").value.trim(),
          mode: $("modeSelect").value,
          auto_approve: $("autoApprove").checked,
          max_steps: parseInt($("maxStepsInput").value, 10) || 25,
          max_repairs: repairs
        }
      }).then(function () {
        $("settingsMsg").textContent = "saved";
        setTimeout(function () { $("settingsMsg").textContent = ""; }, 2000);
      }).catch(function (err) {
        $("settingsMsg").textContent = "error: " + err.message;
      });
    });

    // explorer & tasks
    $("refreshFiles").addEventListener("click", refreshFiles);
    $("fileFilter").addEventListener("input", renderFiles);
    $("taskFilter").addEventListener("input", renderTasks);

    // editor
    $("saveFile").addEventListener("click", saveFile);
    $("reloadFile").addEventListener("click", reloadFile);
    $("impactBtn").addEventListener("click", checkImpact);
    $("editor").addEventListener("input", function () {
      if (!state.editorDirty) {
        state.editorDirty = true;
        $("editorDot").hidden = false;
      }
      $("editorStatus").textContent = "unsaved changes";
      $("editorStatus").style.color = "var(--warn)";
      updateEditorGutter();
      updateCursorPos();
    });
    $("editor").addEventListener("scroll", function () {
      $("editorGutter").scrollTop = $("editor").scrollTop;
    });
    $("editor").addEventListener("click", updateCursorPos);
    $("editor").addEventListener("keyup", updateCursorPos);
    $("editor").addEventListener("keydown", function (ev) {
      if (ev.key === "Tab") {
        ev.preventDefault();
        var editor = $("editor");
        var start = editor.selectionStart;
        var end = editor.selectionEnd;
        editor.value = editor.value.slice(0, start) + "    " + editor.value.slice(end);
        editor.selectionStart = editor.selectionEnd = start + 4;
        editor.dispatchEvent(new Event("input"));
      }
    });
    document.addEventListener("keydown", function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
        if (state.activeTab === "editor") {
          ev.preventDefault();
          saveFile();
        }
      }
    });

    // code & memory tab
    $("searchForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      runCodeSearch($("searchInput").value);
    });
    $("refreshIndex").addEventListener("click", refreshIndex);
    $("refreshMemory").addEventListener("click", refreshMemory);
    $("memoryForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var key = $("memKey").value.trim();
      var val = $("memVal").value.trim();
      if (!key || !val) return;
      api("/api/memory", {
        method: "POST",
        body: { action: $("memAction").value, key: key, value: val }
      }).then(function () {
        $("memKey").value = "";
        $("memVal").value = "";
        refreshMemory();
        refreshRuntimeMeta();
      }).catch(function () {});
    });

    // local ai / ollama tab
    $("ollamaRefreshBtn").addEventListener("click", refreshOllamaPanel);
    $("pullForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      startPull($("pullModelInput").value);
    });
    $("cancelPullBtn").addEventListener("click", function () {
      if (!pullState.id) return;
      api("/api/ollama/pull/cancel", { method: "POST", body: { id: pullState.id } }).catch(function () {});
    });
    $("closeInfoBtn").addEventListener("click", function () { $("ollamaInfoCard").hidden = true; });
    $("saveOllamaCfgBtn").addEventListener("click", saveOllamaConfig);

    // terminal with command history
    $("termForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var command = $("termInput").value.trim();
      if (!command) return;
      $("termInput").value = "";
      runTerminal(command, false);
    });
    $("termInput").addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowUp") {
        if (!state.termHistory.length) return;
        ev.preventDefault();
        state.termHistIdx = Math.max(0, state.termHistIdx - 1);
        $("termInput").value = state.termHistory[state.termHistIdx] || "";
      } else if (ev.key === "ArrowDown") {
        if (!state.termHistory.length) return;
        ev.preventDefault();
        state.termHistIdx = Math.min(state.termHistory.length, state.termHistIdx + 1);
        $("termInput").value = state.termHistory[state.termHistIdx] || "";
      }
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
