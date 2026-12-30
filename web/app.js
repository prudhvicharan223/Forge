/* Forge — Precision AI Software Engineering Workspace UI.
   Plain ES5/ES6 JavaScript. Zero external dependencies. Offline-ready. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };

  var CORE_AGENTS = [
    { key: "architect", label: "Architect", desc: "Plans system structure, module boundaries, and DAG execution." },
    { key: "planner", label: "Planner", desc: "Decomposes complex work into ordered subtasks and file ownership." },
    { key: "developer", label: "Developer", desc: "Implements clean, minimal code changes using workspace tools." },
    { key: "frontend", label: "Frontend", desc: "Builds UI markup, styling, interactions, and accessibility." },
    { key: "backend", label: "Backend", desc: "Implements APIs, services, concurrency, and business logic." },
    { key: "database", label: "Database", desc: "Designs schemas, migrations, indexing, and query safety." },
    { key: "devops", label: "DevOps", desc: "Handles Docker, CI/CD, deployment config, and infrastructure files." },
    { key: "debugger", label: "Debugger", desc: "Diagnoses failures and executes root-cause repair loops." },
    { key: "tester", label: "Tester", desc: "Runs checks, unit tests, and regression verification." },
    { key: "reviewer", label: "Reviewer", desc: "Audits correctness, edge cases, and maintainability." },
    { key: "security", label: "Security", desc: "Scans permissions, injection risks, secrets, and paths." },
    { key: "optimizer", label: "Optimizer", desc: "Reviews complexity, performance, and resource usage." }
  ];

  var VIEW_LABELS = {
    workspace: "Workspace",
    pipeline: "Agent Pipeline",
    code: "Code Studio",
    models: "AI Models",
    intel: "Intelligence",
    settings: "Settings"
  };

  var state = {
    info: null,
    view: "workspace",
    mode: "solo",
    files: [],
    tasks: [],
    taskId: null,
    since: 0,
    polling: false,
    running: false,
    taskStartTs: 0,
    elapsedTimer: null,
    currentPhase: "idle",
    activeOp: "Idle",
    // Real live metrics accumulated strictly from backend events
    tokensIn: 0,
    tokensOut: 0,
    totalTokens: 0,
    latencyMs: 0,
    modelCtx: 0,
    agents: {},       // key -> { status, startTs, endTs, ms, tokens, ok, reason }
    extraAgents: [],  // specialist roles dynamically emitted
    commMessages: [],
    conflicts: [],
    modifiedFiles: [],
    bubbles: {},
    pendingTools: [],
    attachments: [],  // workspace-relative file paths attached to composer
    // Code Studio
    openTabs: [],     // [{ path, content, savedContent, dirty }]
    activeTabPath: null,
    diffMode: "unified",
    diffFiles: [],
    activeDiffPath: null,
    termHistory: [],
    termHistIdx: -1,
    // Ollama pull polling
    pullJobId: null,
    pullTimer: null,
    // Command palette
    cmdkItems: [],
    cmdkIdx: 0
  };

  // ---------- DOM & API helpers ----------
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function escHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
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

  function toast(msg, kind) {
    var host = $("toastHost");
    if (!host) return;
    var node = el("div", "toast" + (kind ? " " + kind : ""), msg);
    host.appendChild(node);
    setTimeout(function () {
      node.style.opacity = "0";
      setTimeout(function () { node.remove(); }, 200);
    }, 2800);
  }

  function fmtArgs(args) {
    var t;
    try { t = JSON.stringify(args || {}); } catch (e) { t = String(args); }
    return t.length > 120 ? t.slice(0, 117) + "…" : t;
  }

  function fmtDuration(ms) {
    if (!ms || ms < 0) return "0.0s";
    return ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : Math.round(ms) + "ms";
  }

  function scrollFeed() {
    var box = $("feedScroll");
    if (box) box.scrollTop = box.scrollHeight;
  }

  function clearEmptyState() {
    var empty = $("emptyState");
    if (empty) empty.remove();
  }

  // ---------- Lightweight Offline Syntax Highlighter ----------
  function detectLang(path) {
    var p = String(path || "").toLowerCase();
    if (/\.py$/.test(p)) return "py";
    if (/\.(js|mjs|cjs|jsx|ts|tsx)$/.test(p)) return "js";
    if (/\.json$/.test(p)) return "json";
    if (/\.(html?|xml|svg)$/.test(p)) return "html";
    if (/\.css$/.test(p)) return "css";
    if (/\.(sh|bash|zsh)$/.test(p)) return "sh";
    if (/\.(ya?ml|toml|ini)$/.test(p)) return "yaml";
    if (/\.sql$/.test(p)) return "sql";
    return "plain";
  }

  function highlightCode(text, path) {
    var lang = detectLang(path);
    var src = String(text || "");
    if (lang === "plain" || src.length > 80000) return escHtml(src) + "\n";
    var tokens = [];
    var stash = function (html) {
      tokens.push(html);
      return "\u0001" + (tokens.length - 1) + "\u0002";
    };
    var out = escHtml(src);
    if (lang === "py" || lang === "sh" || lang === "yaml") {
      out = out.replace(/(&quot;(?:\\.|[^&]|&(?!quot;))*?&quot;|'(?:\\.|[^'\\])*?')/g, function (m) {
        return stash('<span class="hl-str">' + m + "</span>");
      });
      out = out.replace(/(#[^\n]*)/g, function (m) {
        return stash('<span class="hl-com">' + m + "</span>");
      });
    } else if (lang === "js" || lang === "css" || lang === "sql") {
      out = out.replace(/(&quot;(?:\\.|[^&]|&(?!quot;))*?&quot;|'(?:\\.|[^'\\])*?'|`[\s\S]*?`)/g, function (m) {
        return stash('<span class="hl-str">' + m + "</span>");
      });
      out = out.replace(/(\/\*[\s\S]*?\*\/|\/\/[^\n]*)/g, function (m) {
        return stash('<span class="hl-com">' + m + "</span>");
      });
    } else if (lang === "json") {
      out = out.replace(/(&quot;(?:\\.|[^&]|&(?!quot;))*?&quot;)(\s*:)?/g, function (_, s, colon) {
        return stash('<span class="' + (colon ? "hl-attr" : "hl-str") + '">' + s + "</span>" + (colon || ""));
      });
    } else if (lang === "html") {
      out = out.replace(/(&lt;!--[\s\S]*?--&gt;)/g, function (m) {
        return stash('<span class="hl-com">' + m + "</span>");
      });
      out = out.replace(/(&lt;\/?)([A-Za-z][\w:-]*)([\s\S]*?)(\/?&gt;)/g, function (_, o, tag, attrs, c) {
        var styledAttrs = attrs.replace(/([\w:-]+)(=)(&quot;.*?&quot;|'.*?')/g,
          '<span class="hl-attr">$1</span>$2<span class="hl-str">$3</span>');
        return stash(o + '<span class="hl-tag">' + tag + "</span>" + styledAttrs + c);
      });
    }

    var kw = null;
    if (lang === "py") kw = /\b(def|class|return|import|from|as|if|elif|else|for|while|in|not|and|or|try|except|finally|with|yield|lambda|pass|break|continue|raise|True|False|None|async|await|self)\b/g;
    else if (lang === "js") kw = /\b(function|var|let|const|return|if|else|for|while|do|switch|case|break|continue|try|catch|finally|throw|new|this|class|extends|import|export|from|default|async|await|true|false|null|undefined|typeof|instanceof)\b/g;
    else if (lang === "json") kw = /\b(true|false|null)\b/g;
    else if (lang === "sql") kw = /\b(SELECT|FROM|WHERE|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|TABLE|INDEX|JOIN|LEFT|RIGHT|INNER|ON|GROUP|BY|ORDER|LIMIT|AS|AND|OR|NOT|NULL|PRIMARY|KEY)\b/gi;
    else if (lang === "sh") kw = /\b(if|then|else|elif|fi|for|do|done|while|case|esac|export|local|return|exit|echo|cd|set)\b/g;

    if (kw) out = out.replace(kw, '<span class="hl-kw">$1</span>');
    if (lang === "py" || lang === "js") {
      out = out.replace(/\b([A-Za-z_]\w*)(?=\s*\()/g, '<span class="hl-fn">$1</span>');
    }
    out = out.replace(/\b(\d+(?:\.\d+)?)\b/g, '<span class="hl-num">$1</span>');
    out = out.replace(/\u0001(\d+)\u0002/g, function (_, idx) { return tokens[+idx]; });
    return out + "\n";
  }

  // ---------- View & Shell Navigation ----------
  function showView(name) {
    if (!VIEW_LABELS[name]) name = "workspace";
    state.view = name;
    document.querySelectorAll(".nav-item[data-view]").forEach(function (btn) {
      btn.classList.toggle("active", btn.dataset.view === name);
    });
    Object.keys(VIEW_LABELS).forEach(function (key) {
      var section = $("view-" + key);
      if (section) section.hidden = key !== name;
    });
    $("crumbView").textContent = VIEW_LABELS[name];
    $("appShell").classList.remove("nav-mobile-open");
    if (name === "pipeline") renderPipeline();
    if (name === "code" && !state.files.length) refreshFiles();
    if (name === "models") refreshModelsCenter();
    if (name === "intel") { refreshIndex(); refreshMemory(); refreshGraph(); refreshFailures(); }
    if (name === "settings") refreshRuntimeMeta();
  }

  function resetTaskState() {
    state.agents = {};
    state.extraAgents = [];
    state.commMessages = [];
    state.conflicts = [];
    state.modifiedFiles = [];
    state.tokensIn = 0;
    state.tokensOut = 0;
    state.totalTokens = 0;
    state.latencyMs = 0;
    state.currentPhase = "start";
    state.activeOp = "Initializing…";
    state.bubbles = {};
    state.pendingTools = [];
    CORE_AGENTS.forEach(function (a) {
      state.agents[a.key] = { status: "pending", startTs: 0, endTs: 0, ms: 0, tokens: 0, ok: null, reason: "" };
    });
    renderPipeline();
    renderRail();
  }

  function setMode(mode) {
    state.mode = mode === "team" ? "team" : "solo";
    document.querySelectorAll(".seg-btn[data-mode]").forEach(function (b) {
      b.classList.toggle("active", b.dataset.mode === state.mode);
    });
    var chip = $("pipelineModeChip");
    if (chip) chip.textContent = "mode: " + state.mode;
    api("/api/settings", { method: "POST", body: { mode: state.mode } }).catch(function () {});
  }

  function setStat(text, cls) {
    var pill = $("statPill");
    if (!pill) return;
    pill.textContent = text;
    pill.className = "statpill tnum" + (cls ? " " + cls : "");
  }

  function setRunning(flag) {
    state.running = !!flag;
    $("sendBtn").disabled = !!flag;
    $("stopBtn").hidden = !flag;
    $("railStatusDot").className = "status-dot" + (flag ? " running" : "");
    var badge = $("navAgentBadge");
    if (badge) { badge.className = "nav-badge" + (flag ? " live" : ""); badge.textContent = String(CORE_AGENTS.length); }
    if (flag) {
      state.taskStartTs = Date.now();
      if (state.elapsedTimer) clearInterval(state.elapsedTimer);
      state.elapsedTimer = setInterval(function () {
        $("railElapsed").textContent = fmtDuration(Date.now() - state.taskStartTs);
      }, 250);
    } else if (state.elapsedTimer) {
      clearInterval(state.elapsedTimer);
      state.elapsedTimer = null;
    }
  }

  function updateExecBadge(execMode, localOnly) {
    var badge = $("execBadge");
    var isLocal = execMode === "local";
    if (badge) {
      badge.textContent = isLocal ? (localOnly ? "LOCAL · PRIV" : "LOCAL") : "CLOUD";
      badge.className = "exec-badge " + (isLocal ? "local" : "cloud");
      badge.title = isLocal
        ? "Prompts stay on your configured local Ollama server"
        : "Prompts are sent to the configured cloud provider API";
    }
    var kpiExec = $("kpiExecMode");
    if (kpiExec) kpiExec.textContent = isLocal ? "Local" : "Cloud";
    var kpiPriv = $("kpiPrivacySub");
    if (kpiPriv) kpiPriv.textContent = isLocal ? (localOnly ? "local-only enforced" : "private local host") : "external cloud API";
    $("railExec").textContent = isLocal ? (localOnly ? "local (private)" : "local") : "cloud";
  }

  function resolvedProviderInfo() {
    var selected = $("providerSelect").value || "auto";
    var localOnly = !!(state.info && state.info.settings && state.info.settings.local_only);
    var resolved = selected;
    if (localOnly) {
      resolved = "ollama";
    } else if (selected === "auto" && state.info && state.info.providers) {
      resolved = "ollama";
      ["anthropic", "openai", "gemini"].forEach(function (name) {
        if (resolved === "ollama" && state.info.providers[name] && state.info.providers[name].ready) resolved = name;
      });
    }
    var meta = state.info && state.info.providers ? state.info.providers[resolved] : null;
    var model = $("modelInput").value.trim() || (meta ? meta.default_model : "");
    var isLocal = meta ? !!meta.is_local : resolved === "ollama";
    return { provider: resolved, model: model, isLocal: isLocal, localOnly: localOnly, meta: meta };
  }

  function updateActiveModelUI() {
    var info = resolvedProviderInfo();
    $("modelInput").placeholder = info.meta ? info.meta.default_model : "default model";
    $("navModelBadge").textContent = info.provider;
    $("railProvider").textContent = info.provider;
    $("railModel").textContent = info.model || "—";
    $("kpiActiveModel").textContent = info.model || "—";
    $("kpiActiveProvider").textContent = info.provider + (info.meta && !info.meta.ready ? " (key missing)" : "");
    updateExecBadge(info.isLocal ? "local" : "cloud", info.localOnly);
    var ctx = state.modelCtx || (state.info && state.info.settings && state.info.settings.ollama_num_ctx) || 0;
    $("railCtxLabel").textContent = ctx ? (state.totalTokens + " / " + ctx) : (state.totalTokens + " tok");
  }

  // ---------- Right Intelligence Panel & Pipeline Renderers ----------
  function ensureAgentSlot(role) {
    var key = String(role || "agent").toLowerCase();
    if (!state.agents[key]) {
      state.agents[key] = { status: "pending", startTs: 0, endTs: 0, ms: 0, tokens: 0, ok: null, reason: "" };
      if (!CORE_AGENTS.some(function (a) { return a.key === key; })) {
        state.extraAgents.push({ key: key, label: role, desc: "Specialist agent dispatched by the orchestrator." });
      }
    }
    return state.agents[key];
  }

  function renderRail() {
    $("railPhase").textContent = state.currentPhase || "idle";
    $("railTotalTok").textContent = state.totalTokens.toLocaleString();
    $("railInOutTok").textContent = state.tokensIn.toLocaleString() + " / " + state.tokensOut.toLocaleString();
    $("kpiTokens").textContent = state.totalTokens.toLocaleString();

    var speedText = "—";
    if (state.tokensOut > 0 && state.latencyMs > 100) {
      speedText = (state.tokensOut / (state.latencyMs / 1000)).toFixed(1) + " tok/s";
    }
    $("railSpeed").textContent = speedText;
    $("kpiSpeed").textContent = "speed: " + speedText;

    var ctx = state.modelCtx || (state.info && state.info.settings && state.info.settings.ollama_num_ctx) || 0;
    var pct = ctx > 0 ? Math.min(100, Math.round((state.totalTokens / ctx) * 100)) : 0;
    var bar = $("railCtxBar");
    bar.style.width = pct + "%";
    bar.className = "meter-fill" + (pct > 85 ? " err" : pct > 65 ? " warn" : "");
    $("railCtxLabel").textContent = ctx > 0 ? (pct + "% of " + ctx) : (state.totalTokens + " tok");
    $("railRunningOp").textContent = state.activeOp || "Idle";

    var agentsBox = $("railAgents");
    agentsBox.innerHTML = "";
    CORE_AGENTS.concat(state.extraAgents).forEach(function (def) {
      var a = state.agents[def.key] || { status: "pending", ms: 0 };
      var row = el("div", "rail-agent-row");
      var dotCls = a.status === "active" ? "running" : a.status === "done" ? "ok" : a.status === "fail" ? "err" : "";
      row.appendChild(el("span", "status-dot " + dotCls));
      row.appendChild(el("span", "", def.label));
      row.appendChild(el("span", "ms tnum", a.ms ? fmtDuration(a.ms) : a.status));
      agentsBox.appendChild(row);
    });

    var filesBox = $("railFiles");
    filesBox.innerHTML = "";
    if (!state.modifiedFiles.length) {
      filesBox.appendChild(el("span", "mono faint", "None yet"));
    } else {
      state.modifiedFiles.forEach(function (p) {
        var btn = el("button", "rail-file", "• " + p);
        btn.type = "button";
        btn.addEventListener("click", function () { openDiffForFile(p); });
        filesBox.appendChild(btn);
      });
    }
    var diffBadge = $("navDiffBadge");
    if (diffBadge) {
      diffBadge.hidden = !state.modifiedFiles.length;
      diffBadge.textContent = String(state.modifiedFiles.length);
    }
  }

  function renderPipelineStrip() {
    var strip = $("pipelineStrip");
    strip.innerHTML = "";
    var list = CORE_AGENTS.concat(state.extraAgents);
    var anyActive = list.some(function (d) {
      var a = state.agents[d.key];
      return a && a.status !== "pending";
    });
    strip.hidden = !state.running && !anyActive;
    list.forEach(function (def, i) {
      var a = state.agents[def.key] || { status: "pending" };
      if (i > 0) strip.appendChild(el("span", "pipe-arrow", "›"));
      var node = el("span", "pipe-node " + a.status);
      var dotCls = a.status === "active" ? "running" : a.status === "done" ? "ok" : a.status === "fail" ? "err" : "";
      node.appendChild(el("span", "status-dot " + dotCls));
      node.appendChild(document.createTextNode(def.label));
      strip.appendChild(node);
    });
  }

  function renderPipeline() {
    $("pipelinePhaseChip").textContent = "phase: " + (state.currentPhase || "idle");
    $("pipelineModeChip").textContent = "mode: " + state.mode;
    var grid = $("pipelineGrid");
    grid.innerHTML = "";
    CORE_AGENTS.concat(state.extraAgents).forEach(function (def) {
      var a = state.agents[def.key] || { status: "pending", ms: 0, tokens: 0, reason: "" };
      var card = el("div", "agent-card " + a.status);
      var top = el("div", "agent-card-top");
      var title = el("div", "agent-card-title");
      var dotCls = a.status === "active" ? "running" : a.status === "done" ? "ok" : a.status === "fail" ? "err" : "";
      title.appendChild(el("span", "status-dot " + dotCls));
      title.appendChild(document.createTextNode(def.label));
      top.appendChild(title);
      top.appendChild(el("span", "agent-state-pill", a.status));
      card.appendChild(top);
      card.appendChild(el("div", "agent-card-desc", a.reason || def.desc));
      var metrics = el("div", "agent-card-metrics tnum");
      metrics.appendChild(el("span", "", "time: " + (a.ms ? fmtDuration(a.ms) : "—")));
      metrics.appendChild(el("span", "", "tok: " + (a.tokens || 0)));
      card.appendChild(metrics);
      grid.appendChild(card);
    });

    $("commCountChip").textContent = state.commMessages.length + " messages";
    var commBox = $("commFeed");
    commBox.innerHTML = "";
    if (!state.commMessages.length) {
      commBox.appendChild(el("div", "faint mono", "No messages emitted in the current task yet."));
    } else {
      state.commMessages.slice(-40).forEach(function (m) {
        var row = el("div", "comm-row");
        row.appendChild(el("div", "comm-meta", (m.sender || "agent") + " → " + (m.recipient || "all") + " · " + (m.kind || "msg")));
        row.appendChild(el("div", "", m.summary || JSON.stringify(m.payload || {})));
        commBox.appendChild(row);
      });
    }

    $("conflictCountChip").textContent = state.conflicts.length + " conflicts";
    var confBox = $("conflictFeed");
    confBox.innerHTML = "";
    if (!state.conflicts.length) {
      confBox.appendChild(el("div", "faint mono", "No conflicts or repair cycles recorded."));
    } else {
      state.conflicts.forEach(function (c) {
        var row = el("div", "comm-row conflict");
        row.appendChild(el("div", "comm-meta", c.type || "conflict"));
        row.appendChild(el("div", "", c.detail || JSON.stringify(c)));
        confBox.appendChild(row);
      });
    }
  }

  // ---------- Event Stream Handler (required contract: handleEvent) ----------
  function appendFeed(node) {
    clearEmptyState();
    $("feed").appendChild(node);
    scrollFeed();
  }

  function getAgentEntry(agent) {
    var key = String(agent || "developer").toLowerCase();
    var slot = state.bubbles[key];
    if (!slot) {
      var wrap = el("div", "exec-entry agent-entry");
      var head = el("div", "agent-entry-head");
      head.appendChild(el("span", "role-tag " + key, agent || "developer"));
      head.appendChild(el("span", "faint", "streaming"));
      var body = el("div", "agent-entry-body streaming-cursor");
      wrap.appendChild(head);
      wrap.appendChild(body);
      appendFeed(wrap);
      slot = { wrap: wrap, head: head, body: body, text: "" };
      state.bubbles[key] = slot;
    }
    return slot;
  }

  function renderReport(container, md) {
    container.innerHTML = "";
    var lines = String(md || "").split("\n");
    var inCode = false, codeLines = [], list = null;
    lines.forEach(function (line) {
      if (line.trim().indexOf("```") === 0) {
        if (inCode) {
          container.appendChild(el("pre", "mono", codeLines.join("\n")));
          codeLines = [];
          inCode = false;
        } else {
          list = null;
          inCode = true;
        }
        return;
      }
      if (inCode) { codeLines.push(line); return; }
      if (/^#{1,3}\s+/.test(line)) {
        list = null;
        container.appendChild(el("h3", "", line.replace(/^#{1,3}\s+/, "")));
      } else if (/^[-*]\s+/.test(line)) {
        if (!list) { list = el("ul"); container.appendChild(list); }
        list.appendChild(el("li", "", line.replace(/^[-*]\s+/, "")));
      } else if (line.trim()) {
        list = null;
        container.appendChild(el("p", "", line));
      }
    });
    if (inCode && codeLines.length) container.appendChild(el("pre", "mono", codeLines.join("\n")));
  }

  function handleEvent(ev) {
    if (!ev || !ev.kind) return;
    var agent = ev.agent || ev.label || "";
    switch (ev.kind) {
      case "task_start":
        state.currentPhase = "start";
        state.activeOp = "Starting " + (ev.mode || state.mode) + " task";
        if (ev.execution) updateExecBadge(ev.execution, ev.local_only);
        if (ev.provider) $("railProvider").textContent = ev.provider;
        if (ev.model) $("railModel").textContent = ev.model;
        renderPipelineStrip();
        renderRail();
        break;
      case "phase":
        state.currentPhase = ev.name === "repair" ? "repair " + (ev.attempt || "") : (ev.name || "");
        state.activeOp = "Phase: " + state.currentPhase;
        if (ev.name === "repair") {
          state.conflicts.push({ type: "repair attempt " + (ev.attempt || 1), detail: "Verification failed — entering Debugger repair cycle." });
        }
        renderRail();
        renderPipeline();
        break;
      case "agent_start":
        var slotA = ensureAgentSlot(agent);
        slotA.status = "active";
        slotA.startTs = Date.now();
        state.activeOp = (agent || "agent") + " running";
        delete state.bubbles[String(agent).toLowerCase()];
        renderPipelineStrip();
        renderPipeline();
        renderRail();
        break;
      case "agent_end":
        var slotE = ensureAgentSlot(agent);
        slotE.status = ev.ok ? "done" : "fail";
        slotE.endTs = Date.now();
        slotE.ms = (ev.stats && ev.stats.latency_ms) || (slotE.startTs ? slotE.endTs - slotE.startTs : 0);
        slotE.tokens = (ev.stats && ev.stats.total_tokens) || 0;
        slotE.ok = !!ev.ok;
        slotE.reason = ev.reason || "";
        if (ev.stats) {
          state.tokensIn += ev.stats.input_tokens || 0;
          state.tokensOut += ev.stats.output_tokens || 0;
          state.totalTokens = Math.max(state.totalTokens, state.tokensIn + state.tokensOut);
          state.latencyMs += ev.stats.latency_ms || 0;
        }
        var b = state.bubbles[String(agent).toLowerCase()];
        if (b) {
          b.body.classList.remove("streaming-cursor");
          b.head.lastChild.textContent = (ev.ok ? "completed" : "stopped") + (slotE.ms ? " · " + fmtDuration(slotE.ms) : "");
        }
        renderPipelineStrip();
        renderPipeline();
        renderRail();
        break;
      case "agent_message":
        if (ev.message) state.commMessages.push(ev.message);
        if (state.view === "pipeline") renderPipeline();
        break;
      case "conflicts":
        (ev.conflicts || []).forEach(function (c) {
          state.conflicts.push({ type: "conflict", detail: typeof c === "string" ? c : (c.summary || JSON.stringify(c)) });
        });
        if (state.view === "pipeline") renderPipeline();
        break;
      case "text":
        var st = getAgentEntry(agent);
        st.text += ev.text || "";
        st.body.textContent = st.text;
        scrollFeed();
        break;
      case "message":
        if (ev.text) {
          var sm = getAgentEntry(agent);
          sm.text = ev.text;
          sm.body.textContent = ev.text;
          sm.body.classList.remove("streaming-cursor");
        }
        break;
      case "tool_start":
        state.activeOp = "Tool: " + (ev.tool || "tool");
        var tc = el("details", "tool-card");
        var sum = el("summary");
        sum.appendChild(el("span", "status-dot running"));
        sum.appendChild(el("span", "tool-name", ev.tool || "tool"));
        sum.appendChild(el("span", "tool-args", fmtArgs(ev.args)));
        tc.appendChild(sum);
        tc.appendChild(el("pre", "", "running…"));
        appendFeed(tc);
        state.pendingTools.push({ node: tc, sum: sum, tool: ev.tool, args: ev.args });
        renderRail();
        break;
      case "tool_end":
        var pt = state.pendingTools.shift();
        if (pt) {
          pt.sum.firstChild.className = "status-dot " + (ev.is_error ? "err" : "ok");
          if (ev.is_error) pt.node.classList.add("err");
          pt.node.lastChild.textContent = String(ev.output || "(no output)").slice(0, 6000);
        }
        if (!ev.is_error && ev.args && ev.args.path && /^(write_file|edit_file|delete_file|move_file)$/.test(ev.tool || "")) {
          if (state.modifiedFiles.indexOf(ev.args.path) === -1) state.modifiedFiles.push(ev.args.path);
          renderRail();
        }
        break;
      case "approval_request":
        var ac = el("div", "approval-card" + (ev.destructive ? " destructive" : ""));
        ac.appendChild(el("h4", "", (ev.destructive ? "Destructive action approval: " : "Approval required: ") + (ev.action || "")));
        ac.appendChild(el("pre", "mono", ev.detail || ""));
        var actions = el("div", "approval-actions");
        var allowBtn = el("button", "primary small", "Allow");
        var denyBtn = el("button", "danger small", "Deny");
        allowBtn.type = "button"; denyBtn.type = "button";
        allowBtn.addEventListener("click", function () { submitApproval(ev.request_id, true, ac, allowBtn, denyBtn); });
        denyBtn.addEventListener("click", function () { submitApproval(ev.request_id, false, ac, allowBtn, denyBtn); });
        actions.appendChild(allowBtn);
        actions.appendChild(denyBtn);
        ac.appendChild(actions);
        appendFeed(ac);
        setStat("awaiting approval", "busy");
        state.activeOp = "Waiting for user approval";
        renderRail();
        break;
      case "approval_result":
        appendFeed(el("div", "system-note", "Approval " + (ev.allowed ? "granted." : "denied.")));
        break;
      case "verify":
        var vc = el("div", "verify-card " + (ev.ok ? "pass" : "fail"));
        vc.textContent = (ev.ok ? "✓ Verification passed" : "✕ Verification failed") +
          (ev.command ? " — " + ev.command : ev.test_found ? " — tests not run" : " — no test runner found");
        if (ev.diagnosis && ev.diagnosis.brief) vc.appendChild(el("pre", "mono", ev.diagnosis.brief));
        (ev.issues || []).forEach(function (iss) { vc.appendChild(el("pre", "mono", iss)); });
        appendFeed(vc);
        break;
      case "model_route":
        appendFeed(el("div", "system-note", "· route " + agent + ": " + (ev.provider || "") + "/" + (ev.model || "") + (ev.complexity ? " (" + ev.complexity + ")" : "")));
        break;
      case "execution_start":
        state.activeOp = "Executing: " + (ev.command || ev.kind || "command");
        renderRail();
        break;
      case "execution_result":
        var er = ev.result || {};
        appendFeed(el("div", "system-note", "· execution " + (er.kind || "") + " " + (er.status || "") + (er.duration_ms ? " · " + Math.round(er.duration_ms) + "ms" : "")));
        break;
      case "static_review":
        var srFindings = ev.findings || [];
        state.lastFindings = srFindings;
        if (srFindings.length) appendFeed(el("div", "system-note", "· static review: " + srFindings.length + " finding(s)"));
        break;
      case "supervisor":
        var sup = ev.supervisor || {};
        appendFeed(el("div", "system-note", "· supervisor: " + (sup.status || "") + ((sup.reasons || []).length ? " — " + sup.reasons.join("; ") : "")));
        break;
      case "repair_plan":
        if (ev.plan && ev.plan.strategy) appendFeed(el("div", "system-note", "· repair plan: " + ev.plan.strategy));
        break;
      case "rollback":
        var rb = ev.rollback || {};
        appendFeed(el("div", "system-note", "· rollback of ineffective repair: " + (rb.passed ? "done" : "failed")));
        break;
      case "plan":
        if (ev.task_plan) {
          state.activeTaskPlan = ev.task_plan;
          renderPlanTracker();
        }
        if (ev.text) {
          var pc = el("details", "plan-card");
          pc.open = true;
          var label = "Implementation plan";
          if (ev.task_plan && ev.task_plan.complexity) label += " · " + ev.task_plan.complexity;
          pc.appendChild(el("summary", "", label));
          pc.appendChild(el("div", "body", ev.text));
          appendFeed(pc);
        }
        break;
      case "subtask_update":
        if (state.activeTaskPlan && state.activeTaskPlan.subtasks) {
          state.activeTaskPlan.subtasks.forEach(function (st) {
            if (st.id === ev.subtask_id) st.status = ev.status;
          });
          renderPlanTracker();
        }
        break;
      case "notice":
        appendFeed(el("div", "system-note", "· " + (ev.message || "")));
        break;
      case "error":
      case "task_error":
        appendFeed(el("div", "verify-card fail", ev.message || "Execution error"));
        if (ev.kind === "task_error") {
          setRunning(false);
          setStat("failed", "err");
          state.activeOp = "Failed";
          state.currentPhase = "error";
          renderRail();
        }
        break;
      case "task_end":
        var report = ev.report || {};
        var stats = report.stats || {};
        if (stats.total_tokens) state.totalTokens = stats.total_tokens;
        if (stats.input_tokens) state.tokensIn = stats.input_tokens;
        if (stats.output_tokens) state.tokensOut = stats.output_tokens;
        if (stats.latency_ms) state.latencyMs = stats.latency_ms;
        if (Array.isArray(report.changed)) {
          report.changed.forEach(function (f) {
            if (state.modifiedFiles.indexOf(f) === -1) state.modifiedFiles.push(f);
          });
        }
        var rc = el("div", "report-card");
        renderReport(rc, report.report || report.summary || "(no report)");
        appendFeed(rc);
        state.currentPhase = report.status || "done";
        state.activeOp = "Idle";
        setRunning(false);
        setStat((report.status || "done") + " · " + state.totalTokens + " tok", report.status === "completed" ? "ok" : "err");
        renderRail();
        renderPipeline();
        renderPipelineStrip();
        refreshTasks();
        refreshFiles();
        break;
    }
  }

  function submitApproval(rid, allow, card, aBtn, dBtn) {
    aBtn.disabled = true; dBtn.disabled = true;
    api("/api/approve", { method: "POST", body: { request_id: rid, allow: allow } })
      .then(function () { card.style.opacity = "0.65"; })
      .catch(function (err) { toast("Approval error: " + err.message, "err"); });
  }

  function pollTask() {
    if (!state.taskId) return;
    api("/api/task?id=" + encodeURIComponent(state.taskId) + "&since=" + state.since)
      .then(function (data) {
        (data.events || []).forEach(function (ev) { handleEvent(ev); });
        state.since = data.last_seq || state.since;
        if (data.status === "running") {
          setTimeout(pollTask, 260);
        } else {
          state.polling = false;
          if (data.status === "error") {
            setRunning(false);
            setStat("failed", "err");
          }
        }
      }).catch(function () {
        setTimeout(pollTask, 1200);
      });
  }

  function sendTask(text) {
    if (state.running) return;
    text = (text || "").trim();
    if (!text) return;
    showView("workspace");
    resetTaskState();
    setRunning(true);
    setStat("running…", "busy");
    $("feed").innerHTML = "";
    var taskCard = el("div", "exec-entry exec-task");
    taskCard.appendChild(el("div", "exec-task-head", "Task · " + state.mode));
    taskCard.appendChild(el("div", "exec-task-body", text));
    if (state.attachments.length) {
      var pills = el("div", "attached-pills");
      state.attachments.forEach(function (f) { pills.appendChild(el("span", "file-chip", f)); });
      taskCard.appendChild(pills);
    }
    appendFeed(taskCard);
    var contextFiles = state.attachments.slice();
    state.attachments = [];
    renderAttachments();

    api("/api/chat", {
      method: "POST",
      body: {
        message: text,
        mode: state.mode,
        provider: $("providerSelect").value,
        model: $("modelInput").value.trim(),
        auto_approve: $("autoApprove").checked,
        max_steps: parseInt($("maxStepsInput").value, 10) || 25,
        max_repairs: parseInt($("maxRepairsInput").value, 10),
        context_files: contextFiles,
        resume_task_id: state.resumeTaskId || undefined
      }
    }).then(function (data) {
      state.resumeTaskId = null;
      state.taskId = data.task_id;
      state.since = 0;
      state.polling = true;
      pollTask();
    }).catch(function (err) {
      setRunning(false);
      setStat("error", "err");
      appendFeed(el("div", "verify-card fail", "Cannot start task: " + err.message));
      toast(err.message, "err");
    });
  }

  function cancelTask() {
    if (!state.taskId) return;
    api("/api/cancel", { method: "POST", body: { task_id: state.taskId } })
      .then(function () { setStat("stopping…", "busy"); toast("Cancellation requested"); })
      .catch(function (err) { toast(err.message, "err"); });
  }

  // ---------- Composer File Attachments ----------
  function renderAttachments() {
    var box = $("composerAttachments");
    box.innerHTML = "";
    box.hidden = !state.attachments.length;
    state.attachments.forEach(function (path) {
      var chip = el("span", "file-chip");
      chip.appendChild(document.createTextNode(path));
      var rm = el("button", "", "×");
      rm.type = "button";
      rm.addEventListener("click", function () {
        state.attachments = state.attachments.filter(function (f) { return f !== path; });
        renderAttachments();
      });
      chip.appendChild(rm);
      box.appendChild(chip);
    });
  }

  function renderAttachList() {
    var q = $("attachSearch").value.trim().toLowerCase();
    var list = $("attachList");
    list.innerHTML = "";
    state.files.filter(function (f) { return !q || f.path.toLowerCase().indexOf(q) !== -1; }).slice(0, 60).forEach(function (f) {
      var btn = el("button", "attach-opt", f.path);
      btn.type = "button";
      btn.addEventListener("click", function () {
        if (state.attachments.indexOf(f.path) === -1 && state.attachments.length < 6) {
          state.attachments.push(f.path);
          renderAttachments();
        }
        $("attachPopover").hidden = true;
      });
      list.appendChild(btn);
    });
  }

  // ---------- Code Studio (Explorer, Multi-tab Syntax Editor, Diff, Terminal) ----------
  function refreshFiles() {
    return api("/api/files").then(function (data) {
      state.files = data.files || [];
      renderFiles();
    }).catch(function () {});
  }

  function renderFiles() {
    var filter = ($("fileFilter").value || "").trim().toLowerCase();
    var list = $("fileList");
    list.innerHTML = "";
    state.files.filter(function (f) { return !filter || f.path.toLowerCase().indexOf(filter) !== -1; }).slice(0, 400).forEach(function (f) {
      var row = el("div", "file-row" + (state.activeTabPath === f.path ? " active" : ""));
      var idx = f.path.lastIndexOf("/");
      if (idx >= 0) row.appendChild(el("span", "dir", f.path.slice(0, idx + 1)));
      row.appendChild(document.createTextNode(f.path.slice(idx + 1)));
      row.title = f.path;
      row.addEventListener("click", function () { openFile(f.path); });
      list.appendChild(row);
    });
  }

  function getTab(path) {
    return state.openTabs.find(function (t) { return t.path === path; }) || null;
  }

  function renderTabs() {
    var bar = $("editorTabs");
    bar.innerHTML = "";
    state.openTabs.forEach(function (tab) {
      var node = el("div", "editor-tab" + (tab.path === state.activeTabPath ? " active" : ""));
      if (tab.dirty) node.appendChild(el("span", "unsaved-dot"));
      var name = tab.path.split("/").pop();
      node.appendChild(document.createTextNode(name));
      var x = el("span", "tab-close", "×");
      x.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (tab.dirty && !window.confirm("Discard unsaved changes in " + tab.path + "?")) return;
        state.openTabs = state.openTabs.filter(function (t) { return t.path !== tab.path; });
        if (state.activeTabPath === tab.path) {
          state.activeTabPath = state.openTabs.length ? state.openTabs[state.openTabs.length - 1].path : null;
        }
        renderTabs();
        syncEditorToActiveTab();
      });
      node.appendChild(x);
      node.title = tab.path;
      node.addEventListener("click", function () {
        state.activeTabPath = tab.path;
        $("diffPane").hidden = true;
        $("codeEditorPane").style.display = "flex";
        renderTabs();
        syncEditorToActiveTab();
      });
      bar.appendChild(node);
    });
  }

  function syncEditorHighlight() {
    var ed = $("editor");
    var hl = $("editorHighlight");
    hl.innerHTML = highlightCode(ed.value, state.activeTabPath);
    var lines = (ed.value || "").split("\n").length;
    var nums = [];
    for (var i = 1; i <= Math.max(1, lines); i++) nums.push(i);
    $("editorGutter").textContent = nums.join("\n");
  }

  function updateCursorPos() {
    var ed = $("editor");
    var pos = ed.selectionStart || 0;
    var before = ed.value.slice(0, pos).split("\n");
    $("editorCursor").textContent = "Ln " + before.length + ", Col " + (before[before.length - 1].length + 1);
  }

  function syncEditorToActiveTab() {
    var tab = getTab(state.activeTabPath);
    var ed = $("editor");
    if (!tab) {
      ed.value = "";
      ed.disabled = true;
      $("editorPath").textContent = "No file open";
      $("editorStatus").textContent = "";
      $("editorHighlight").innerHTML = "";
      $("editorGutter").textContent = "1";
      return;
    }
    ed.disabled = false;
    ed.value = tab.content;
    $("editorPath").textContent = tab.path;
    $("editorStatus").textContent = tab.dirty ? "unsaved" : "saved";
    $("editorStatus").style.color = tab.dirty ? "var(--warn)" : "var(--text-tertiary)";
    syncEditorHighlight();
    updateCursorPos();
    renderFiles();
  }

  function openFile(path) {
    showView("code");
    $("diffPane").hidden = true;
    $("codeEditorPane").style.display = "flex";
    var existing = getTab(path);
    if (existing) {
      state.activeTabPath = path;
      renderTabs();
      syncEditorToActiveTab();
      return;
    }
    api("/api/file?path=" + encodeURIComponent(path)).then(function (data) {
      var content = data.content || "";
      state.openTabs.push({ path: path, content: content, savedContent: content, dirty: false });
      state.activeTabPath = path;
      renderTabs();
      syncEditorToActiveTab();
      $("editorBanner").hidden = true;
    }).catch(function (err) { toast("Open failed: " + err.message, "err"); });
  }

  function renderPlanTracker() {
    var box = $("planTracker");
    var plan = state.activeTaskPlan;
    if (!box) return;
    if (!plan || !plan.subtasks || !plan.subtasks.length) { box.hidden = true; return; }
    box.hidden = false;
    $("planComplexityChip").textContent = (plan.complexity || "plan") + (plan.replanned ? " · replanned ×" + plan.replanned : "");
    var done = plan.subtasks.filter(function (s) { return s.status === "completed"; }).length;
    $("planProgressText").textContent = done + "/" + plan.subtasks.length;
    var wrap = $("planSteps");
    wrap.innerHTML = "";
    plan.subtasks.forEach(function (s) {
      var chip = el("span", "plan-step " + (s.status || "pending"));
      chip.title = (s.role ? s.role + ": " : "") + (s.title || s.id);
      chip.appendChild(el("span", "plan-dot"));
      chip.appendChild(el("span", "", s.title || s.id));
      wrap.appendChild(chip);
    });
  }

  function loadWorkflows() {
    var grid = $("workflowsGrid");
    if (!grid) return;
    api("/api/workflows").then(function (data) {
      grid.innerHTML = "";
      (data.workflows || []).forEach(function (wf) {
        var b = el("button", "wf-chip");
        b.type = "button";
        b.appendChild(el("span", "", wf.title));
        b.appendChild(el("span", "wf-mode", wf.mode));
        b.addEventListener("click", function () {
          state.mode = wf.mode === "team" ? "team" : "solo";
          document.querySelectorAll(".seg-btn[data-mode]").forEach(function (sb) {
            sb.classList.toggle("active", sb.getAttribute("data-mode") === state.mode);
          });
          $("taskInput").value = wf.prompt;
          $("taskInput").focus();
        });
        grid.appendChild(b);
      });
    }).catch(function () {});
  }

  function loadGitStatus() {
    var strip = $("gitStatusStrip");
    if (!strip) return;
    api("/api/git/status").then(function (data) {
      if (!data.is_git) { strip.hidden = true; return; }
      strip.hidden = false;
      $("gitBranchLabel").textContent = data.branch || "HEAD";
      var files = data.files || [];
      $("gitCountChip").textContent = String(files.length);
      var list = $("gitChangedList");
      list.innerHTML = "";
      files.slice(0, 20).forEach(function (f) {
        var btn = el("button", "git-file-btn");
        btn.type = "button";
        btn.appendChild(el("span", "git-code", f.code || "M"));
        btn.appendChild(el("span", "", f.path));
        btn.addEventListener("click", function () { openDiffForFile(f.path); });
        list.appendChild(btn);
      });
    }).catch(function () { strip.hidden = true; });
  }

  function jumpToLine(lineNum) {
    var ed = $("editor");
    if (!ed || ed.disabled) return;
    var target = Math.max(1, parseInt(lineNum, 10) || 1);
    var lines = ed.value.split("\n");
    var pos = 0;
    for (var i = 0; i < Math.min(target - 1, lines.length); i++) pos += lines[i].length + 1;
    ed.focus();
    ed.setSelectionRange(pos, pos);
    updateCursorPos();
  }

  function saveActiveFile() {
    var tab = getTab(state.activeTabPath);
    if (!tab) return;
    api("/api/file", { method: "POST", body: { path: tab.path, content: tab.content } })
      .then(function (data) {
        tab.savedContent = tab.content;
        tab.dirty = false;
        renderTabs();
        syncEditorToActiveTab();
        var banner = $("editorBanner");
        if (data.warning) {
          banner.hidden = false;
          banner.className = "editor-banner warn";
          banner.innerHTML = "";
          banner.appendChild(el("span", "", data.warning));
          var diag = (data.diagnostics || [])[0];
          if (diag && diag.line) {
            var j = el("span", "diag-jump", "Jump to line " + diag.line);
            j.addEventListener("click", function () { jumpToLine(diag.line); });
            banner.appendChild(j);
          }
        } else {
          banner.hidden = false;
          banner.className = "editor-banner ok";
          banner.textContent = "Saved " + tab.path;
          setTimeout(function () { banner.hidden = true; }, 2200);
        }
        loadGitStatus();
        toast("Saved " + tab.path, "ok");
      }).catch(function (err) { toast("Save failed: " + err.message, "err"); });
  }

  function openDiffForFile(path) {
    showView("code");
    $("codeEditorPane").style.display = "none";
    $("diffPane").hidden = false;
    api("/api/diff").then(function (data) {
      state.diffFiles = data.files || [];
      renderDiffFileStrip();
      var target = path || (state.diffFiles[0] ? state.diffFiles[0].path : null);
      if (target) loadFileDiff(target);
      else {
        $("diffSourceChip").textContent = data.is_git ? "clean" : "no backups";
        $("diffUnified").innerHTML = "";
        $("diffUnified").appendChild(el("div", "diff-line meta", "No modified files detected."));
      }
    }).catch(function (err) { toast("Diff failed: " + err.message, "err"); });
  }

  function renderDiffFileStrip() {
    var strip = $("diffFileStrip");
    strip.innerHTML = "";
    state.diffFiles.forEach(function (f) {
      var btn = el("button", "chip" + (state.activeDiffPath === f.path ? " info" : ""), (f.status || "M") + " " + f.path);
      btn.type = "button";
      btn.addEventListener("click", function () { loadFileDiff(f.path); });
      strip.appendChild(btn);
    });
  }

  function loadFileDiff(path) {
    state.activeDiffPath = path;
    renderDiffFileStrip();
    api("/api/diff?path=" + encodeURIComponent(path)).then(function (d) {
      $("diffSourceChip").textContent = d.source + " · " + d.path;
      var uni = $("diffUnified");
      uni.innerHTML = "";
      var lines = (d.unified || "").split("\n");
      if (!d.unified) {
        uni.appendChild(el("div", "diff-line meta", "No line differences against " + d.source + "."));
      } else {
        lines.forEach(function (line) {
          var cls = line.indexOf("@@") === 0 ? "hunk" : line.indexOf("+++") === 0 || line.indexOf("---") === 0 ? "meta" : line[0] === "+" ? "add" : line[0] === "-" ? "del" : "";
          uni.appendChild(el("div", "diff-line " + cls, line));
        });
      }
      var bef = $("diffBefore"), aft = $("diffAfter");
      bef.innerHTML = ""; aft.innerHTML = "";
      bef.appendChild(el("pre", "diff-body", d.before || "(empty)"));
      aft.appendChild(el("pre", "diff-body", d.after || "(empty)"));
    }).catch(function (err) { toast(err.message, "err"); });
  }

  function runTerminal(cmd, confirmed) {
    var out = $("termOut");
    out.textContent += "$ " + cmd + "\n";
    if (!confirmed) {
      state.termHistory.push(cmd);
      state.termHistIdx = state.termHistory.length;
    }
    api("/api/terminal", { method: "POST", body: { command: cmd, confirm: !!confirmed } })
      .then(function (data) {
        if (data.needs_confirm) {
          if (window.confirm("This command looks destructive:\n\n" + cmd + "\n\nRun it anyway?")) {
            runTerminal(cmd, true);
          } else {
            out.textContent += "[cancelled]\n";
          }
          return;
        }
        if (data.output) out.textContent += data.output + (data.output.endsWith("\n") ? "" : "\n");
        if (data.exit_code !== undefined && data.exit_code !== 0) {
          out.textContent += "[exit " + data.exit_code + "]\n";
        }
        out.scrollTop = out.scrollHeight;
      }).catch(function (err) {
        out.textContent += "[error] " + err.message + "\n";
      });
  }

  // ---------- AI Model Control Center ----------
  function refreshModelsCenter() {
    renderCloudProviders();
    loadOllamaStatus();
    loadHardwareInfo();
    loadOllamaModels();
  }

  function renderCloudProviders() {
    var box = $("cloudProvidersList");
    box.innerHTML = "";
    var provs = (state.info && state.info.providers) || {};
    ["anthropic", "openai", "gemini"].forEach(function (name) {
      var p = provs[name];
      if (!p) return;
      var row = el("div", "item-row");
      var head = el("div", "item-row-head");
      head.appendChild(el("span", "item-path", name));
      var actions = el("div", "row-actions");
      actions.appendChild(el("span", "chip " + (p.ready ? "ok" : "warn"), p.ready ? "configured" : "no key"));
      if (p.ready) {
        var btn = el("button", "ghost small", "Use");
        btn.type = "button";
        btn.addEventListener("click", function () {
          $("providerSelect").value = name;
          $("modelInput").value = "";
          updateActiveModelUI();
          loadModelsDropdown();
          toast("Switched provider to " + name, "ok");
        });
        actions.appendChild(btn);
      }
      head.appendChild(actions);
      row.appendChild(head);
      row.appendChild(el("div", "item-meta", "default: " + p.default_model + " · env: " + p.key_env));
      box.appendChild(row);
    });
  }

  function loadOllamaStatus() {
    return api("/api/ollama/status").then(function (st) {
      $("kpiOllamaState").textContent = st.running ? ("v" + (st.version || "online")) : "Offline";
      var scopeLabel = st.host_scope || (st.is_local ? "local" : "public");
      $("kpiOllamaMeta").textContent = st.url + " [" + scopeLabel + "]" + (st.running ? " · " + st.models_count + " models" : " · not reachable");
      if ($("endpointScopeChip")) {
        $("endpointScopeChip").textContent = "endpoint: " + scopeLabel;
        $("endpointScopeChip").className = "chip " + (scopeLabel === "public" ? "warn" : "ok");
      }
      if (st.guidance && !st.running) {
        $("ollamaModelsList").innerHTML = "";
        $("ollamaModelsList").appendChild(el("div", "item-row", st.guidance));
      }
    }).catch(function () {});
  }

  function loadHardwareInfo() {
    var box = $("hardwareBody");
    return api("/api/hardware").then(function (data) {
      var hw = data.hardware || {};
      var rec = data.recommendations || {};
      var g = hw.gpu || {};
      box.innerHTML = "";
      var main = el("div", "item-row");
      main.appendChild(el("div", "item-path",
        (hw.os || "OS") + " · " + (hw.cpu_count || "?") + " cores · " + (hw.ram_total_gb || "?") + " GB RAM"));
      var compute = g.available ? ((g.name || g.vendor) + (g.vram_gb ? " (" + g.vram_gb + " GB VRAM)" : "")) : "CPU only (no GPU detected)";
      main.appendChild(el("div", "item-meta", compute + " · tier: " + rec.tier + " · ctx: " + rec.recommended_ctx));
      if (rec.execution_guidance) main.appendChild(el("div", "item-meta", rec.execution_guidance));
      box.appendChild(main);
      if (rec.skipped_models && rec.skipped_models.length) {
        var skip = el("div", "item-row");
        skip.appendChild(el("div", "item-meta", "Filtered to prevent OOM/disk exhaustion: " +
          rec.skipped_models.map(function (s) { return s.name + " (" + s.reason + ")"; }).join(", ")));
        box.appendChild(skip);
      }
      (rec.recommended_models || []).forEach(function (m) {
        var r = el("div", "item-row");
        var h = el("div", "item-row-head");
        h.appendChild(el("span", "item-path", m.name));
        var pull = el("button", "ghost small", "Pull");
        pull.type = "button";
        pull.addEventListener("click", function () { $("pullModelInput").value = m.name; startPull(m.name); });
        h.appendChild(pull);
        r.appendChild(h);
        r.appendChild(el("div", "item-meta", (m.size_label || "") + " — " + (m.note || "")));
        box.appendChild(r);
      });
    }).catch(function () { box.textContent = "Hardware detection unavailable."; });
  }

  function loadOllamaModels() {
    var box = $("ollamaModelsList");
    return api("/api/ollama/models").then(function (data) {
      var models = data.models || [];
      $("ollamaModelsMeta").textContent = models.length + " installed · " + (data.running || []).length + " loaded";
      box.innerHTML = "";
      if (!models.length) {
        box.appendChild(el("div", "faint mono", "No local models installed yet. Pull one above."));
        return;
      }
      models.forEach(function (m) {
        var row = el("div", "item-row");
        var head = el("div", "item-row-head");
        head.appendChild(el("span", "item-path", m.name));
      var actions = el("div", "row-actions");
        if (m.loaded) actions.appendChild(el("span", "chip info", "loaded · " + (m.processor || "CPU") + (m.gpu_percent ? " " + m.gpu_percent + "%" : "")));
        var loadBtn = el("button", "ghost small", m.loaded ? "Unload" : "Load");
        loadBtn.type = "button";
        loadBtn.addEventListener("click", function () {
          loadBtn.disabled = true;
          var ep = m.loaded ? "/api/ollama/unload" : "/api/ollama/load";
          api(ep, { method: "POST", body: { name: m.name } })
            .then(function () {
              toast((m.loaded ? "Unloaded " : "Loaded ") + m.name, "ok");
              loadOllamaModels();
              loadOllamaStatus();
            })
            .catch(function (err) { toast(err.message, "err"); })
            .finally(function () { loadBtn.disabled = false; });
        });
        var useBtn = el("button", "primary small", "Use");
        useBtn.type = "button";
        useBtn.addEventListener("click", function () {
          $("providerSelect").value = "ollama";
          $("modelInput").value = m.name;
          api("/api/settings", { method: "POST", body: { provider: "ollama", model: m.name } }).then(function () {
            if (state.info && state.info.settings) { state.info.settings.provider = "ollama"; state.info.settings.model = m.name; }
            state.modelCtx = m.context_length || state.modelCtx;
            updateActiveModelUI();
            renderRail();
            toast("Active model: " + m.name, "ok");
          });
        });
        var infoBtn = el("button", "ghost small", "Info");
        infoBtn.type = "button";
        infoBtn.addEventListener("click", function () { showModelInfo(m.name); });
        var delBtn = el("button", "danger small", "Delete");
        delBtn.type = "button";
        delBtn.addEventListener("click", function () {
          if (!window.confirm("Delete local Ollama model '" + m.name + "'?")) return;
          api("/api/ollama/delete", { method: "POST", body: { name: m.name, confirm: true } })
            .then(function () { toast("Deleted " + m.name, "ok"); loadOllamaModels(); loadOllamaStatus(); loadModelsDropdown(); })
            .catch(function (err) { toast(err.message, "err"); });
        });
        actions.appendChild(loadBtn); actions.appendChild(useBtn); actions.appendChild(infoBtn); actions.appendChild(delBtn);
        head.appendChild(actions);
        row.appendChild(head);
        row.appendChild(el("div", "item-meta", [m.size_label, m.family, m.parameter_size, m.quantization_level].filter(Boolean).join(" · ")));
        box.appendChild(row);
      });
    }).catch(function () {});
  }

  function showModelInfo(name) {
    $("ollamaInfoCard").hidden = false;
    $("ollamaInfoTitle").textContent = "Model Info — " + name;
    $("ollamaInfoBody").textContent = "Loading /api/show…";
    api("/api/ollama/show?name=" + encodeURIComponent(name)).then(function (d) {
      if (d.context_length) state.modelCtx = d.context_length;
      $("ollamaInfoBody").textContent = [
        "Name:            " + d.name,
        "Family:          " + (d.family || "?"),
        "Parameters:      " + (d.parameter_size || "?"),
        "Quantization:    " + (d.quantization_level || "?"),
        "Context window:  " + (d.context_length || "unknown"),
        "Capabilities:    " + ((d.capabilities || []).join(", ") || "not reported"),
        "Native tools:    " + (d.supports_tools === true ? "yes" : d.supports_tools === false ? "no (structured fallback enabled)" : "unknown"),
        d.parameters ? "\nDefault parameters:\n" + d.parameters : ""
      ].join("\n");
      renderRail();
    }).catch(function (err) { $("ollamaInfoBody").textContent = "Error: " + err.message; });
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
      state.pullJobId = job.id;
      pollPull();
    }).catch(function (err) {
      $("pullLabel").textContent = "Error: " + err.message;
      $("pullModelBtn").disabled = false;
      $("cancelPullBtn").hidden = true;
    });
  }

  function pollPull() {
    if (!state.pullJobId) return;
    api("/api/ollama/pull?id=" + encodeURIComponent(state.pullJobId)).then(function (job) {
      $("pullFill").style.width = (job.percent || 0) + "%";
      $("pullLabel").textContent = job.status + " · " + job.percent + "%" +
        (job.total > 0 ? " (" + job.completed_label + " / " + job.total_label + ")" : "") +
        (job.error ? " — " + job.error : "");
      if (job.done) {
        state.pullJobId = null;
        $("pullModelBtn").disabled = false;
        $("cancelPullBtn").hidden = true;
        toast(job.error ? ("Pull failed: " + job.error) : ("Downloaded " + job.model), job.error ? "err" : "ok");
        loadOllamaModels(); loadOllamaStatus(); loadModelsDropdown();
      } else {
        state.pullTimer = setTimeout(pollPull, 350);
      }
    }).catch(function () {});
  }

  function fillOllamaConfig(s) {
    if (!s) return;
    $("cfgOllamaHost").value = s.ollama_host || "";
    $("cfgOllamaTemp").value = s.ollama_temperature !== undefined ? s.ollama_temperature : 0.2;
    $("cfgOllamaTopP").value = s.ollama_top_p !== undefined ? s.ollama_top_p : 0.9;
    $("cfgOllamaCtx").value = s.ollama_num_ctx || 0;
    $("cfgOllamaMaxTok").value = s.ollama_max_tokens || 4096;
    $("cfgOllamaTimeout").value = s.ollama_timeout || 600;
    $("cfgOllamaKeepAlive").value = s.ollama_keep_alive || "5m";
    $("cfgOllamaParallel").value = s.ollama_parallel || 1;
    $("cfgOllamaToolMode").value = s.ollama_tool_mode || "auto";
    $("cfgLocalOnly").checked = !!s.local_only;
    if ($("quickLocalOnlyToggle")) $("quickLocalOnlyToggle").checked = !!s.local_only;
  }

  // ---------- Intelligence (Search, Architecture, Memory) ----------
  function severityChip(sev) {
    var cls = sev === "critical" || sev === "high" ? "err" : sev === "medium" ? "warn" : sev === "low" ? "info" : "ok";
    return el("span", "chip " + cls, sev || "info");
  }

  function refreshIndex() {
    api("/api/index").then(function (data) {
      var box = $("archSummary");
      box.innerHTML = "";
      var profile = data.profile || {};
      var arch = data.architecture || {};
      function addRow(title, meta, path) {
        var row = el("div", "item-row" + (path ? " clickable" : ""));
        row.appendChild(el("div", "item-path", title));
        if (meta) row.appendChild(el("div", "item-meta", meta));
        if (path) row.addEventListener("click", function () { openFile(path); });
        box.appendChild(row);
        return row;
      }
      var langs = profile.languages || {};
      var langText = Object.keys(langs).map(function (k) { return k + ":" + langs[k]; }).join(", ");
      addRow((profile.files || arch.files || 0) + " files indexed · " + (profile.project_type || "project"),
             data.summary || langText);
      if (langText) addRow("Languages", langText);
      if ((profile.frameworks || []).length) addRow("Frameworks", profile.frameworks.join(", "));
      (profile.entry_points || []).forEach(function (ep) { addRow("Entry point: " + ep, "", ep); });
      (profile.execution_flow || []).forEach(function (f) {
        addRow("Flow: " + f.entry, "imports: " + ((f.imports || []).join(", ") || "—"), f.entry);
      });
      (profile.hubs || arch.hubs || []).forEach(function (h) {
        if (Array.isArray(h)) addRow(h[0], h[1] + " dependent(s)", h[0]);
        else addRow(h.file, (h.dependents || 0) + " dependent(s)", h.file);
      });
      addRow("Tests", (profile.test_count || 0) + " test file(s) detected");
      (profile.problems || []).forEach(function (pr) {
        addRow(pr.kind + " (" + (pr.severity || "") + ")", pr.detail, (pr.files || [])[0] || "");
      });
      ((profile.cycles || arch.cycles) || []).forEach(function (c) {
        addRow("Cycle", Array.isArray(c) ? c.join(" → ") : String(c));
      });
      if (!box.children.length) addRow("No architecture data yet", "Open a project with source files.");
    }).catch(function () {});
  }

  function refreshGraph() {
    var box = $("graphResults");
    if (!box) return;
    box.innerHTML = "";
    api("/api/graph?limit=180").then(function (data) {
      var graph = data.graph || {};
      var nodes = graph.nodes || [];
      var edges = graph.edges || [];
      var head = el("div", "item-row");
      head.appendChild(el("div", "item-path", nodes.length + " node(s) · " + edges.length + " edge(s)"));
      head.appendChild(el("div", "item-meta", "Top hubs by dependents; click a file to open it."));
      box.appendChild(head);
      nodes.slice(0, 14).forEach(function (n) {
        var row = el("div", "item-row clickable");
        var h = el("div", "item-row-head");
        h.appendChild(el("span", "item-path", n.id));
        h.appendChild(el("span", "chip info", n.lang || n.kind || ""));
        row.appendChild(h);
        var syms = (n.symbols || []).map(function (s) { return s.name; }).slice(0, 5).join(", ");
        row.appendChild(el("div", "item-meta", (n.dependents || 0) + " dependent(s)" + (syms ? " · " + syms : "")));
        row.addEventListener("click", function () { openFile(n.id); });
        box.appendChild(row);
      });
    }).catch(function () {});
  }

  function renderFindings(box, findings) {
    box.innerHTML = "";
    if (!findings || !findings.length) {
      box.appendChild(el("div", "item-row", "No deterministic issues found."));
      return;
    }
    findings.slice(0, 20).forEach(function (f) {
      var row = el("div", "item-row clickable");
      var h = el("div", "item-row-head");
      h.appendChild(el("span", "item-path", (f.file || "") + ":" + (f.line || 1)));
      h.appendChild(severityChip(f.severity));
      row.appendChild(h);
      row.appendChild(el("div", "item-meta", "[" + (f.category || "") + "] " + (f.message || "")));
      if (f.suggestion) row.appendChild(el("div", "item-meta", "Fix: " + f.suggestion));
      row.addEventListener("click", function () { if (f.file) openFile(f.file); });
      box.appendChild(row);
    });
  }

  function refreshReview() {
    var box = $("reviewResults");
    if (!box) return;
    box.innerHTML = "";
    box.appendChild(el("div", "item-row", "Running deterministic static review on changed files…"));
    api("/api/review", { method: "POST", body: {} }).then(function (data) {
      state.lastFindings = data.findings || [];
      renderFindings(box, data.findings || []);
    }).catch(function (err) {
      box.innerHTML = "";
      box.appendChild(el("div", "item-row", "Review failed: " + err.message));
    });
  }

  function runVerifyNow() {
    var box = $("execResults");
    if (!box) return;
    box.innerHTML = "";
    box.appendChild(el("div", "item-row", "Running compile + targeted tests + build detection…"));
    api("/api/execute", { method: "POST", body: { action: "verify" } }).then(function (data) {
      box.innerHTML = "";
      var sup = data.supervisor || {};
      var head = el("div", "item-row");
      head.appendChild(el("div", "item-path", "Supervisor: " + (sup.status || (data.ok ? "pass" : "fail"))));
      head.appendChild(el("div", "item-meta", ((sup.reasons || []).join("; ") || (data.ok ? "Verification passed." : "Verification failed."))));
      box.appendChild(head);
      (data.steps || []).forEach(function (s) {
        var row = el("div", "item-row");
        var h = el("div", "item-row-head");
        h.appendChild(el("span", "item-path", s.kind || "step"));
        h.appendChild(el("span", "chip " + (s.status === "passed" ? "ok" : s.status === "skipped" ? "info" : "err"), s.status || ""));
        row.appendChild(h);
        if (s.command) row.appendChild(el("div", "item-meta", s.command));
        box.appendChild(row);
      });
      var rb = $("reviewResults");
      if (rb) renderFindings(rb, data.findings || []);
    }).catch(function (err) {
      box.innerHTML = "";
      box.appendChild(el("div", "item-row", "Verification failed to start: " + err.message));
    });
  }

  function refreshFailures() {
    var box = $("failureList");
    if (!box) return;
    box.innerHTML = "";
    api("/api/failures").then(function (data) {
      var any = false;
      [["Decisions", data.decisions], ["Known bugs", data.bugs], ["Failed approaches", data.failures]].forEach(function (pair) {
        var entries = pair[1] || {};
        Object.keys(entries).forEach(function (k) {
          any = true;
          var row = el("div", "item-row");
          row.appendChild(el("div", "item-path", pair[0] + ": " + k));
          row.appendChild(el("div", "item-meta", String(entries[k]).slice(0, 400)));
          box.appendChild(row);
        });
      });
      if (!any) box.appendChild(el("div", "item-row", "No decisions, bugs, or failed approaches recorded yet."));
    }).catch(function () {});
  }

  function runCodeSearch(q) {
    q = (q || "").trim();
    if (!q) return;
    api("/api/search?q=" + encodeURIComponent(q)).then(function (data) {
      var box = $("searchResults");
      box.innerHTML = "";
      (data.results || []).forEach(function (r) {
        var row = el("div", "item-row clickable");
        var h = el("div", "item-row-head");
        h.appendChild(el("span", "item-path", r.path));
        h.appendChild(el("span", "chip ok", Number(r.score || 0).toFixed(2)));
        row.appendChild(h);
        if (r.summary) row.appendChild(el("div", "item-meta", r.summary));
        row.addEventListener("click", function () { openFile(r.path); });
        box.appendChild(row);
      });
    }).catch(function () {});
  }

  function refreshMemory() {
    api("/api/memory").then(function (data) {
      var box = $("memoryList");
      box.innerHTML = "";
      function renderBucket(title, entries, bucket) {
        entries = entries || {};
        var keys = Object.keys(entries);
        if (!keys.length) return;
        var head = el("div", "item-row");
        head.appendChild(el("div", "item-path", title));
        box.appendChild(head);
        keys.forEach(function (k) {
          var row = el("div", "item-row");
          var h = el("div", "item-row-head");
          h.appendChild(el("span", "item-path", k));
          var del = el("button", "danger small", "Delete");
          del.type = "button";
          del.addEventListener("click", function () {
            var body = { action: "delete", key: k };
            if (bucket) body.bucket = bucket;
            api("/api/memory", { method: "POST", body: body }).then(function () { refreshMemory(); refreshFailures(); });
          });
          h.appendChild(del);
          row.appendChild(h);
          row.appendChild(el("div", "item-meta", String(entries[k]).slice(0, 600)));
          box.appendChild(row);
        });
      }
      renderBucket("Notes", data.notes, "");
      renderBucket("Architecture", data.architecture, "architecture");
      renderBucket("Preferences", data.preferences, "preferences");
      renderBucket("Decisions", data.decisions, "decisions");
      renderBucket("Known bugs", data.bugs, "bugs");
      renderBucket("Failed approaches", data.failures, "failures");
      if (!box.children.length) box.appendChild(el("div", "item-row", "No memory saved yet."));
    }).catch(function () {});
  }

  function refreshRuntimeMeta() {
    api("/api/stats").then(function (data) {
      $("runtimeMeta").textContent = JSON.stringify(data, null, 2);
    }).catch(function () {});
  }

  // ---------- Tasks & Models Dropdown ----------
  function refreshTasks() {
    return api("/api/tasks").then(function (data) {
      state.tasks = data.tasks || [];
      $("taskCountLabel").textContent = String(state.tasks.length);
      renderTasks();
    }).catch(function () {});
  }

  function renderTasks() {
    var q = ($("taskFilter").value || "").trim().toLowerCase();
    var box = $("taskList");
    box.innerHTML = "";
    state.tasks.filter(function (t) { return !q || (t.task || "").toLowerCase().indexOf(q) !== -1; }).slice(0, 40).forEach(function (t) {
      var btn = el("button", "task-item");
      btn.type = "button";
      btn.appendChild(el("div", "task-item-title", t.task || "(untitled task)"));
      var meta = el("div", "task-item-meta");
      meta.appendChild(el("span", "status-dot " + (t.status || "")));
      meta.appendChild(document.createTextNode((t.mode || "solo") + " · " + (t.status || "done")));
      btn.appendChild(meta);
      btn.addEventListener("click", function () {
        showView("workspace");
        clearEmptyState();
        var rc = el("div", "report-card");
        renderReport(rc, t.report || t.summary || t.task);
        $("feed").innerHTML = "";
        $("feed").appendChild(rc);
      });
      box.appendChild(btn);
    });
  }

  function loadModelsDropdown() {
    var provider = $("providerSelect").value || "auto";
    api("/api/models?provider=" + encodeURIComponent(provider)).then(function (data) {
      var dl = $("modelList");
      dl.innerHTML = "";
      (data.models || []).forEach(function (name) {
        var opt = document.createElement("option");
        opt.value = name;
        dl.appendChild(opt);
      });
    }).catch(function () {});
    updateActiveModelUI();
  }

  // ---------- Command Palette (Ctrl/Cmd+K) ----------
  function openCmdK() {
    $("cmdkBackdrop").hidden = false;
    $("cmdkInput").value = "";
    renderCmdK();
    $("cmdkInput").focus();
  }

  function closeCmdK() { $("cmdkBackdrop").hidden = true; }

  function renderCmdK() {
    var q = $("cmdkInput").value.trim().toLowerCase();
    var items = [
      { label: "New Task", hint: "Workspace", run: function () { showView("workspace"); $("taskInput").focus(); } },
      { label: "View: Agent Pipeline", hint: "2", run: function () { showView("pipeline"); } },
      { label: "View: Code Studio", hint: "3", run: function () { showView("code"); } },
      { label: "View: Diff Viewer", hint: "Code", run: function () { openDiffForFile(null); } },
      { label: "View: AI Model Control Center", hint: "4", run: function () { showView("models"); } },
      { label: "View: Code Intelligence & Memory", hint: "5", run: function () { showView("intel"); } },
      { label: "View: Settings", hint: "6", run: function () { showView("settings"); } },
      { label: "Toggle Left Sidebar", hint: "[", run: function () { $("appShell").classList.toggle("nav-collapsed"); } },
      { label: "Toggle Right Intelligence Panel", hint: "]", run: function () { $("appShell").classList.toggle("rail-collapsed"); } }
    ];
    state.files.slice(0, 60).forEach(function (f) {
      items.push({ label: "Open " + f.path, hint: "File", run: function () { openFile(f.path); } });
    });
    state.cmdkItems = items.filter(function (i) { return !q || i.label.toLowerCase().indexOf(q) !== -1; }).slice(0, 20);
    state.cmdkIdx = 0;
    var list = $("cmdkList");
    list.innerHTML = "";
    state.cmdkItems.forEach(function (item, idx) {
      var btn = el("button", "cmdk-item" + (idx === 0 ? " active" : ""));
      btn.type = "button";
      btn.appendChild(document.createTextNode(item.label));
      btn.appendChild(el("span", "hint", item.hint));
      btn.addEventListener("click", function () { closeCmdK(); item.run(); });
      list.appendChild(btn);
    });
  }

  // ---------- Boot & Listeners ----------
  function init() {
    CORE_AGENTS.forEach(function (a) {
      state.agents[a.key] = { status: "pending", startTs: 0, endTs: 0, ms: 0, tokens: 0, ok: null, reason: "" };
    });
    if ($("navAgentBadge")) $("navAgentBadge").textContent = String(CORE_AGENTS.length);

    api("/api/state").then(function (data) {
      state.info = data;
      $("rootName").textContent = data.root;
      $("rootPath").textContent = data.root_path;
      $("crumbRoot").textContent = data.root;
      $("termCwd").textContent = data.root_path;
      $("brandVersion").textContent = "v" + (data.version || "1.5.0");
      $("footerTools").textContent = (data.tool_count || 0) + " tools";
      var scope = data.ollama_host_scope || "localhost";
      var scopeChip = $("endpointScopeChip");
      if (scopeChip) {
        scopeChip.textContent = "endpoint: " + scope;
        scopeChip.className = "chip " + (scope === "public" ? "warn" : "ok");
      }
      $("maxStepsInput").value = data.settings.max_steps || 25;
      $("maxRepairsInput").value = data.settings.max_repairs !== undefined ? data.settings.max_repairs : 2;
      $("autoApprove").checked = !!data.settings.auto_approve;
      setMode(data.settings.mode || "solo");

      var sel = $("providerSelect");
      sel.innerHTML = "";
      var autoOpt = el("option", "", "auto");
      autoOpt.value = "auto";
      sel.appendChild(autoOpt);
      var readyList = [];
      ["anthropic", "openai", "gemini", "ollama"].forEach(function (name) {
        var meta = data.providers[name];
        if (!meta) return;
        if (meta.ready) readyList.push(name);
        var opt = el("option", "", name + (meta.ready ? "" : " (no key)"));
        opt.value = name;
        sel.appendChild(opt);
      });
      sel.value = data.settings.provider || "auto";
      $("modelInput").value = data.settings.model || "";
      $("emptyProviderMeta").textContent = "Ready: " + (readyList.join(", ") || "none") + " · " + (data.tool_count || 0) + " tools";
      fillOllamaConfig(data.settings);
      updateActiveModelUI();
      loadModelsDropdown();
      renderRail();
      renderPipeline();
    }).catch(function (err) {
      setStat("offline", "err");
      toast("Server error: " + err.message, "err");
    });

    refreshFiles();
    refreshTasks();

    // Responsive hamburger visibility
    var syncMobile = function () { $("mobileNavBtn").hidden = window.innerWidth > 860; };
    syncMobile();
    window.addEventListener("resize", syncMobile);

    // Navigation & shell toggles
    document.querySelectorAll(".nav-item[data-view]").forEach(function (btn) {
      btn.addEventListener("click", function () { showView(btn.dataset.view); });
    });
    $("newTaskBtn").addEventListener("click", function () { showView("workspace"); $("taskInput").focus(); });
    $("toggleNavBtn").addEventListener("click", function () { $("appShell").classList.toggle("nav-collapsed"); });
    $("mobileNavBtn").addEventListener("click", function () { $("appShell").classList.toggle("nav-mobile-open"); });
    $("toggleRailBtn").addEventListener("click", function () {
      if (window.innerWidth <= 1180) $("appShell").classList.toggle("rail-mobile-open");
      else $("appShell").classList.toggle("rail-collapsed");
    });

    // Starter prompt cards
    document.querySelectorAll(".starter-card").forEach(function (btn) {
      btn.addEventListener("click", function () {
        $("taskInput").value = btn.dataset.prompt || "";
        $("taskInput").focus();
      });
    });

    // Composer
    $("composerForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var text = $("taskInput").value;
      $("taskInput").value = "";
      sendTask(text);
    });
    $("clearTaskBtn").addEventListener("click", function () {
      $("taskInput").value = "";
      state.attachments = [];
      renderAttachments();
      $("taskInput").focus();
    });
    $("taskInput").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        $("composerForm").requestSubmit();
      }
    });
    $("stopBtn").addEventListener("click", cancelTask);
    document.querySelectorAll(".seg-btn[data-mode]").forEach(function (b) {
      b.addEventListener("click", function () { setMode(b.dataset.mode); });
    });
    $("providerSelect").addEventListener("change", function () {
      $("modelInput").value = "";
      loadModelsDropdown();
      renderRail();
    });
    $("modelInput").addEventListener("input", updateActiveModelUI);
    $("loadModelsBtn").addEventListener("click", loadModelsDropdown);
    $("autoApprove").addEventListener("change", function () {
      api("/api/settings", { method: "POST", body: { auto_approve: $("autoApprove").checked } }).catch(function () {});
    });
    $("attachBtn").addEventListener("click", function () {
      var pop = $("attachPopover");
      pop.hidden = !pop.hidden;
      if (!pop.hidden) { renderAttachList(); $("attachSearch").focus(); }
    });
    $("attachSearch").addEventListener("input", renderAttachList);
    $("taskFilter").addEventListener("input", renderTasks);

    // Code Studio
    $("refreshFilesBtn").addEventListener("click", refreshFiles);
    $("fileFilter").addEventListener("input", renderFiles);
    $("saveFileBtn").addEventListener("click", saveActiveFile);
    $("reloadFileBtn").addEventListener("click", function () {
      var tab = getTab(state.activeTabPath);
      if (!tab) return;
      api("/api/file?path=" + encodeURIComponent(tab.path)).then(function (d) {
        tab.content = d.content || ""; tab.savedContent = tab.content; tab.dirty = false;
        renderTabs(); syncEditorToActiveTab(); toast("Reloaded " + tab.path);
      });
    });
    $("impactBtn").addEventListener("click", function () {
      if (!state.activeTabPath) return;
      api("/api/impact?path=" + encodeURIComponent(state.activeTabPath)).then(function (d) {
        var banner = $("editorBanner");
        banner.hidden = false;
        banner.className = "editor-banner";
        banner.textContent = "Impact: " + ((d.direct || []).join(", ") || "no direct dependents") +
          (d.tests && d.tests.length ? " | Tests: " + d.tests.join(", ") : "");
      });
    });
    $("compareFileBtn").addEventListener("click", function () { openDiffForFile(state.activeTabPath); });
    $("openDiffModeBtn").addEventListener("click", function () { openDiffForFile(state.activeTabPath); });
    $("refreshDiffBtn").addEventListener("click", function () { openDiffForFile(state.activeDiffPath); });
    $("closeDiffBtn").addEventListener("click", function () { $("diffPane").hidden = true; $("codeEditorPane").style.display = "flex"; });
    document.querySelectorAll(".seg-btn[data-diffmode]").forEach(function (b) {
      b.addEventListener("click", function () {
        state.diffMode = b.dataset.diffmode;
        document.querySelectorAll(".seg-btn[data-diffmode]").forEach(function (x) { x.classList.toggle("active", x === b); });
        $("diffUnified").hidden = state.diffMode !== "unified";
        $("diffSplit").hidden = state.diffMode !== "split";
      });
    });
    // Theme & Autosave (persisted locally)
    var savedTheme = "obsidian";
    try { savedTheme = localStorage.getItem("forge.theme") || "obsidian"; } catch (e) {}
    var applyTheme = function (name) {
      if (name === "obsidian") document.documentElement.removeAttribute("data-theme");
      else document.documentElement.setAttribute("data-theme", name);
      if ($("themeSelect")) $("themeSelect").value = name;
      try { localStorage.setItem("forge.theme", name); } catch (e) {}
    };
    applyTheme(savedTheme);
    $("themeSelect").addEventListener("change", function () {
      applyTheme($("themeSelect").value);
      toast("Theme: " + $("themeSelect").value);
    });

    var autosaveTimer = null;
    try { $("autosaveToggle").checked = localStorage.getItem("forge.autosave") === "1"; } catch (e) {}
    $("autosaveToggle").addEventListener("change", function () {
      try { localStorage.setItem("forge.autosave", $("autosaveToggle").checked ? "1" : "0"); } catch (e) {}
      toast($("autosaveToggle").checked ? "Autosave enabled" : "Autosave disabled");
    });

    // Find & Replace inside Code Studio
    var updateFindCount = function () {
      var q = $("findInput").value;
      var ed = $("editor");
      if (!q || !ed.value) { $("findCount").textContent = "0 matches"; return 0; }
      var count = 0, idx = 0;
      while ((idx = ed.value.indexOf(q, idx)) !== -1) { count += 1; idx += q.length; }
      $("findCount").textContent = count + (count === 1 ? " match" : " matches");
      return count;
    };
    var findNext = function () {
      var q = $("findInput").value;
      var ed = $("editor");
      if (!q) return;
      var start = ed.selectionEnd || 0;
      var idx = ed.value.indexOf(q, start);
      if (idx === -1) idx = ed.value.indexOf(q, 0);
      if (idx !== -1) { ed.focus(); ed.setSelectionRange(idx, idx + q.length); updateCursorPos(); }
      updateFindCount();
    };
    $("findToggleBtn").addEventListener("click", function () {
      var bar = $("findBar");
      bar.hidden = !bar.hidden;
      if (!bar.hidden) { $("findInput").focus(); updateFindCount(); }
    });
    $("findCloseBtn").addEventListener("click", function () { $("findBar").hidden = true; });
    $("gotoLineBtn").addEventListener("click", function () {
      var n = window.prompt("Go to line number:");
      if (n) jumpToLine(n);
    });
    $("formatFileBtn").addEventListener("click", function () {
      var tab = getTab(state.activeTabPath);
      if (!tab) return;
      api("/api/format", { method: "POST", body: { path: tab.path, content: $("editor").value } })
        .then(function (res) {
          if (res.ok && res.content !== undefined) {
            $("editor").value = res.content;
            $("editor").dispatchEvent(new Event("input"));
            toast(res.note || "Formatted", "ok");
          } else {
            toast(res.error || res.warning || "Format failed", "err");
          }
        }).catch(function (err) { toast("Format failed: " + err.message, "err"); });
    });
    $("gitRefreshBtn").addEventListener("click", loadGitStatus);
    $("symbolsBtn").addEventListener("click", function () {
      var q = window.prompt("Search symbols across project (leave blank for all):", "");
      if (q === null) return;
      api("/api/symbols?q=" + encodeURIComponent(q.trim())).then(function (data) {
        var syms = data.symbols || [];
        if (!syms.length) { toast("No matching symbols found", "info"); return; }
        var lines = syms.slice(0, 12).map(function (s, i) {
          return (i + 1) + ". " + s.name + s.signature + " (" + s.path + ":" + s.line + ")";
        });
        var pick = window.prompt("Symbols:\n" + lines.join("\n") + "\n\nEnter number to open:", "1");
        var idx = parseInt(pick, 10) - 1;
        if (!isNaN(idx) && syms[idx]) {
          openFile(syms[idx].path);
          setTimeout(function () { jumpToLine(syms[idx].line); }, 250);
        }
      }).catch(function (err) { toast("Symbol search failed: " + err.message, "err"); });
    });
    $("historyBtn").addEventListener("click", function () {
      var tab = getTab(state.activeTabPath);
      if (!tab) { toast("Open a file first", "info"); return; }
      api("/api/history?path=" + encodeURIComponent(tab.path)).then(function (data) {
        var entries = data.entries || [];
        var banner = $("editorBanner");
        banner.hidden = false;
        banner.className = "editor-banner ok";
        banner.textContent = entries.length
          ? "History (" + tab.path + "): " + entries.slice(0, 5).map(function (e) { return e.ref + " " + e.summary; }).join(" · ")
          : "No git or backup history yet for " + tab.path;
      }).catch(function (err) { toast("History failed: " + err.message, "err"); });
    });
    $("renameBtn").addEventListener("click", function () {
      var tab = getTab(state.activeTabPath);
      if (!tab) { toast("Open a file first", "info"); return; }
      if (tab.dirty) {
        toast("Save your unsaved changes before renaming an identifier", "err");
        return;
      }
      var oldName = window.prompt("Identifier to rename in " + tab.path + ":");
      if (!oldName) return;
      var newName = window.prompt("New identifier name for '" + oldName + "':");
      if (!newName) return;
      api("/api/refactor/rename", { method: "POST", body: { path: tab.path, old_name: oldName, new_name: newName, apply: false } })
        .then(function (prev) {
          if (!prev.ok) { toast(prev.warning || "Rename aborted (syntax error)", "err"); return; }
          if (!prev.count) { toast("No occurrences of '" + oldName + "' found", "info"); return; }
          if (!window.confirm("Rename " + prev.count + " occurrence(s) of '" + oldName + "' → '" + newName + "' in " + tab.path + "?")) return;
          return api("/api/refactor/rename", { method: "POST", body: { path: tab.path, old_name: oldName, new_name: newName, apply: true } })
            .then(function () { openFile(tab.path); toast("Renamed " + prev.count + " occurrence(s)", "ok"); });
        }).catch(function (err) { toast("Rename failed: " + err.message, "err"); });
    });
    api("/api/checkpoints").then(function (data) {
      var list = data.checkpoints || [];
      if (!list.length) return;
      var latest = list[0];
      $("checkpointsBar").hidden = false;
      $("ckptLabel").textContent = (latest.task || latest.task_id).slice(0, 72) + " (" + latest.status + ")";
      $("resumeCkptBtn").addEventListener("click", function () {
        $("taskInput").value = latest.task || "Continue interrupted task";
        state.resumeTaskId = latest.task_id;
        $("checkpointsBar").hidden = true;
        $("taskInput").focus();
        toast("Loaded checkpoint " + latest.task_id + " — press Run Task to resume", "ok");
      });
      $("dismissCkptBtn").addEventListener("click", function () {
        api("/api/checkpoints/delete", { method: "POST", body: { task_id: latest.task_id } })
          .then(function () {
            $("checkpointsBar").hidden = true;
            toast("Checkpoint dismissed", "ok");
          }).catch(function (err) { toast("Dismiss failed: " + err.message, "err"); });
      });
    }).catch(function () {});
    loadWorkflows();
    loadGitStatus();
    $("findInput").addEventListener("input", updateFindCount);
    $("findInput").addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); findNext(); } });
    $("findNextBtn").addEventListener("click", findNext);
    $("replaceOneBtn").addEventListener("click", function () {
      var q = $("findInput").value, rep = $("replaceInput").value, ed = $("editor");
      if (!q) return;
      if (ed.value.slice(ed.selectionStart, ed.selectionEnd) === q) {
        ed.setRangeText(rep, ed.selectionStart, ed.selectionEnd, "end");
        ed.dispatchEvent(new Event("input"));
      }
      findNext();
    });
    $("replaceAllBtn").addEventListener("click", function () {
      var q = $("findInput").value, rep = $("replaceInput").value, ed = $("editor");
      if (!q) return;
      var count = updateFindCount();
      if (!count) return;
      ed.value = ed.value.split(q).join(rep);
      ed.dispatchEvent(new Event("input"));
      updateFindCount();
      toast("Replaced " + count + " occurrence(s)", "ok");
    });

    $("editor").addEventListener("input", function () {
      var tab = getTab(state.activeTabPath);
      if (!tab) return;
      tab.content = $("editor").value;
      tab.dirty = tab.content !== tab.savedContent;
      $("editorStatus").textContent = tab.dirty ? "unsaved" : "saved";
      $("editorStatus").style.color = tab.dirty ? "var(--warn)" : "var(--text-tertiary)";
      renderTabs();
      syncEditorHighlight();
      updateCursorPos();
      if ($("autosaveToggle").checked && tab.dirty) {
        if (autosaveTimer) clearTimeout(autosaveTimer);
        autosaveTimer = setTimeout(function () { saveActiveFile(); }, 1200);
      }
    });
    $("editor").addEventListener("scroll", function () {
      $("editorHighlight").scrollTop = $("editor").scrollTop;
      $("editorHighlight").scrollLeft = $("editor").scrollLeft;
      $("editorGutter").scrollTop = $("editor").scrollTop;
    });
    $("editor").addEventListener("click", updateCursorPos);
    $("editor").addEventListener("keyup", updateCursorPos);
    $("editor").addEventListener("keydown", function (ev) {
      if (ev.key === "Tab") {
        ev.preventDefault();
        var ed = $("editor");
        var s = ed.selectionStart, e = ed.selectionEnd;
        ed.value = ed.value.slice(0, s) + "    " + ed.value.slice(e);
        ed.selectionStart = ed.selectionEnd = s + 4;
        ed.dispatchEvent(new Event("input"));
      }
    });

    // Terminal
    $("termForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var cmd = $("termInput").value.trim();
      if (!cmd) return;
      $("termInput").value = "";
      runTerminal(cmd, false);
    });
    $("termInput").addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowUp" && state.termHistory.length) {
        ev.preventDefault();
        state.termHistIdx = Math.max(0, state.termHistIdx - 1);
        $("termInput").value = state.termHistory[state.termHistIdx] || "";
      } else if (ev.key === "ArrowDown" && state.termHistory.length) {
        ev.preventDefault();
        state.termHistIdx = Math.min(state.termHistory.length, state.termHistIdx + 1);
        $("termInput").value = state.termHistory[state.termHistIdx] || "";
      }
    });
    $("termClearBtn").addEventListener("click", function () { $("termOut").textContent = ""; });
    $("termToggleBtn").addEventListener("click", function () {
      var closed = $("terminalDrawer").classList.toggle("collapsed");
      $("termToggleBtn").textContent = closed ? "Show" : "Hide";
    });

    // AI Models Control Center
    $("quickLocalOnlyToggle").addEventListener("change", function () {
      var enabled = $("quickLocalOnlyToggle").checked;
      $("cfgLocalOnly").checked = enabled;
      api("/api/settings", { method: "POST", body: { local_only: enabled, provider: enabled ? "ollama" : $("providerSelect").value } })
        .then(function (res) {
          if (state.info) state.info.settings = res.settings;
          if (enabled) $("providerSelect").value = "ollama";
          updateActiveModelUI();
          renderRail();
          toast(enabled ? "Local Only mode enabled (cloud blocked)" : "Local Only mode disabled", enabled ? "ok" : "");
        })
        .catch(function (err) { toast(err.message, "err"); });
    });
    $("ollamaRefreshBtn").addEventListener("click", refreshModelsCenter);
    $("pullForm").addEventListener("submit", function (ev) { ev.preventDefault(); startPull($("pullModelInput").value); });
    $("cancelPullBtn").addEventListener("click", function () {
      if (state.pullJobId) api("/api/ollama/pull/cancel", { method: "POST", body: { id: state.pullJobId } }).catch(function () {});
    });
    $("closeInfoBtn").addEventListener("click", function () { $("ollamaInfoCard").hidden = true; });
    $("saveOllamaCfgBtn").addEventListener("click", function () {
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
        updateActiveModelUI();
        renderRail();
        toast("Local AI configuration saved", "ok");
        setTimeout(function () { $("ollamaCfgStatus").textContent = ""; }, 2000);
      }).catch(function (err) { $("ollamaCfgStatus").textContent = err.message; toast(err.message, "err"); });
    });

    // Intelligence
    $("refreshIndexBtn").addEventListener("click", refreshIndex);
    $("refreshMemoryBtn").addEventListener("click", refreshMemory);
    if ($("refreshGraphBtn")) $("refreshGraphBtn").addEventListener("click", refreshGraph);
    if ($("runReviewBtn")) $("runReviewBtn").addEventListener("click", refreshReview);
    if ($("runVerifyBtn")) $("runVerifyBtn").addEventListener("click", runVerifyNow);
    if ($("refreshFailuresBtn")) $("refreshFailuresBtn").addEventListener("click", refreshFailures);
    $("searchForm").addEventListener("submit", function (ev) { ev.preventDefault(); runCodeSearch($("searchInput").value); });
    $("memoryForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var k = $("memKey").value.trim(), v = $("memVal").value.trim();
      if (!k || !v) return;
      api("/api/memory", { method: "POST", body: { action: $("memAction").value, key: k, value: v } })
        .then(function () { $("memKey").value = ""; $("memVal").value = ""; refreshMemory(); toast("Note saved", "ok"); });
    });

    // Settings
    $("saveSettingsBtn").addEventListener("click", function () {
      api("/api/settings", {
        method: "POST",
        body: {
          max_steps: parseInt($("maxStepsInput").value, 10) || 25,
          max_repairs: parseInt($("maxRepairsInput").value, 10)
        }
      }).then(function () {
        $("settingsMsg").textContent = "saved";
        toast("Settings saved", "ok");
        setTimeout(function () { $("settingsMsg").textContent = ""; }, 2000);
      }).catch(function (err) { $("settingsMsg").textContent = err.message; });
    });

    // Command palette & global keyboard shortcuts
    $("cmdkBtn").addEventListener("click", openCmdK);
    $("cmdkBackdrop").addEventListener("click", function (ev) { if (ev.target === $("cmdkBackdrop")) closeCmdK(); });
    $("cmdkInput").addEventListener("input", renderCmdK);
    $("cmdkInput").addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") closeCmdK();
      else if (ev.key === "Enter" && state.cmdkItems[state.cmdkIdx]) {
        ev.preventDefault();
        var item = state.cmdkItems[state.cmdkIdx];
        closeCmdK();
        item.run();
      }
    });

    document.addEventListener("keydown", function (ev) {
      var tag = (document.activeElement && document.activeElement.tagName || "").toLowerCase();
      var inInput = tag === "input" || tag === "textarea" || tag === "select";
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        if ($("cmdkBackdrop").hidden) openCmdK(); else closeCmdK();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s" && state.view === "code") {
        ev.preventDefault();
        saveActiveFile();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "f" && state.view === "code") {
        ev.preventDefault();
        $("findBar").hidden = false;
        $("findInput").focus();
        updateFindCount();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "g" && state.view === "code") {
        ev.preventDefault();
        var ln = window.prompt("Go to line number:");
        if (ln) jumpToLine(ln);
      } else if (ev.shiftKey && ev.altKey && ev.key.toLowerCase() === "f" && state.view === "code") {
        ev.preventDefault();
        $("formatFileBtn").click();
      } else if (ev.key === "Escape") {
        closeCmdK();
        $("attachPopover").hidden = true;
        $("findBar").hidden = true;
      } else if (!inInput) {
        if (ev.key === "1") showView("workspace");
        else if (ev.key === "2") showView("pipeline");
        else if (ev.key === "3") showView("code");
        else if (ev.key === "4") showView("models");
        else if (ev.key === "5") showView("intel");
        else if (ev.key === "6") showView("settings");
        else if (ev.key === "[") $("appShell").classList.toggle("nav-collapsed");
        else if (ev.key === "]") $("appShell").classList.toggle("rail-collapsed");
        else if (ev.key.toLowerCase() === "n") { ev.preventDefault(); showView("workspace"); $("taskInput").focus(); }
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
