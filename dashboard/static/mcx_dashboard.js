/* Interactive 6-Tab Paper Desk Dashboard Controller (v4.7 — Linear/Raycast UX, Zero Charts/Bars/Emojis) */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const { esc, fmtInr, fmtNum, fmtTime, pnlCls } = window.MCXHelpers;

  const LANE_LABELS = {
    MCX_CRUDE: "MCX Crude Oil",
    MCX_NATGAS: "MCX NatGas Mini",
    NSE_STOCKS: "NSE Stock Options",
  };
  const LANE_SHORT = {
    MCX_CRUDE: "Crude",
    MCX_NATGAS: "NatGas",
    NSE_STOCKS: "NSE",
  };

  const SETUP_LABELS = {
    US_RANGE_BO: "US Range Breakout",
    SWEEP_VWAP_TRAP: "Sweep VWAP Trap",
    ORB_5M: "5m Opening Range Breakout",
    NR_SQUEEZE_BO: "NR Squeeze Breakout",
    DONCHIAN_5M: "5m Breakout",
    DONCHIAN_15M: "15m Breakout",
    PDHL_5M: "Prior Day High/Low",
    PDHL_15M: "15m Prior Day H/L",
    VWAP_RECLAIM_REV: "VWAP Reclaim",
    EMA_PULLBACK_5M: "EMA Pullback",
    EMA_PULLBACK: "EMA Pullback",
    INTRABAR_EMA_PB: "Intrabar EMA Pullback",
    INTRABAR_DONCHIAN: "Intrabar Breakout",
    INTRABAR_PDHL: "Intrabar Prior Day H/L",
    FAILED_BO_REV: "Failed Breakout Reversal",
  };

  const EXIT_LABELS = {
    EXIT_PROFIT_TARGET: "Profit Target",
    EXIT_PROFIT_LOCK: "Profit Lock",
    EXIT_OFI_PROFIT_LOCK: "Flow Profit Lock",
    EXIT_OFI_SHIELD: "OFI BE Shield",
    EXIT_GREEN_SHIELD: "Green Shield",
    EXIT_RUNG03_FLOOR: "Rung 0.3 Shield (-0.30R)",
    EXIT_RUNG05_FLOOR: "Rung 0.5 Shield (-0.10R)",
    EXIT_RUNG1_FLOOR: "Rung 1 Floor",
    EXIT_RUNG15_FLOOR: "Rung 1.5 Floor",
    EXIT_RUNG2_FLOOR: "Rung 2 Floor",
    EXIT_RUNG25_FLOOR: "Rung 2.5 Floor",
    EXIT_RUNG275_FLOOR: "Rung 2.75 Floor",
    EXIT_RUNG3_TARGET: "Rung 3 Target",
    EXIT_GEAR1_TRAIL_FLOOR: "Gear 1 Trail Floor",
    EXIT_GEAR2_STEP_FLOOR: "Gear 2 ₹500 Step",
    EXIT_OPT_SL: "Option Stop",
    EXIT_UNDERLYING_SL: "Underlying Stop",
    EXIT_DEAD_TRADE: "Dead Trade Exit",
    EXIT_IV_CRUSH_STALL: "IV Crush Exit",
    EXIT_EIA_FLATTEN: "EIA Flatten",
    EXIT_EOD: "End of Day",
    EXIT_EOD_TIME: "End of Day",
    EXIT_MANUAL: "Manual Close",
    EXIT_MANUAL_ALL: "Flatten All",
    MARK_AT_BASE_EXIT: "Censored at Base Exit",
    NO_TICK_TRAIL: "No Tick Trail (Restart)",
    TRACKING_POST_EXIT: "Tracking Live…",
  };

  const GATE_LABELS = {
    EVAPORATING_BID: "Thin Bid Book",
    OPT_BELOW_ATP: "Below Avg Price",
    LOW_PRE_ENTRY_DRIFT: "Low 5m Drift",
    EXHAUSTION_EXTENDED: "Extended / Exhausted",
    IV_SPIKE_PRE5M: "Pre-Entry IV Spike",
    OI_SHORT_COVERING: "Short-Covering OI Regime",
  };

  const GATE_DESCRIPTIONS = {
    EVAPORATING_BID: "Avoids thin bid books where slippage on exit would spike.",
    OPT_BELOW_ATP: "Avoids buying options trading below their intraday average traded price.",
    OI_SHORT_COVERING: "Blocks NSE stock option entries during low-conviction short-covering rallies.",
    DAILY_LOSS_CAP: "Hard risk guardrail stopping entries once daily loss limit is hit.",
    MAX_DAILY_TRADES: "Hard cap on maximum trades allowed per lane in one session.",
    MAX_OPEN_POSITIONS: "Limits concurrent open risk across the shared capital pool.",
    COOLDOWN: "Enforces brief post-loss cooldown to prevent revenge re-entries.",
  };

  const INSTRUMENTS = [
    { sym: "CRUDEOIL", label: "MCX Crude Oil", lane: "MCX_CRUDE", tag: "MCX" },
    { sym: "NATGASMINI", label: "MCX NatGas Mini", lane: "MCX_NATGAS", tag: "MCX" },
    { sym: "RELIANCE", label: "Reliance", lane: "NSE_STOCKS", tag: "NSE" },
    { sym: "HDFCBANK", label: "HDFC Bank", lane: "NSE_STOCKS", tag: "NSE" },
    { sym: "ICICIBANK", label: "ICICI Bank", lane: "NSE_STOCKS", tag: "NSE" },
    { sym: "INFY", label: "Infosys", lane: "NSE_STOCKS", tag: "NSE" },
    { sym: "BHARTIARTL", label: "Bharti Airtel", lane: "NSE_STOCKS", tag: "NSE" },
    { sym: "LT", label: "L&T", lane: "NSE_STOCKS", tag: "NSE" },
    { sym: "M&M", label: "M&M", lane: "NSE_STOCKS", tag: "NSE" },
    { sym: "SUNPHARMA", label: "Sun Pharma", lane: "NSE_STOCKS", tag: "NSE" },
  ];

  const humanSetup = (s) => SETUP_LABELS[s] || String(s || "—").replaceAll("_", " ");
  const humanExit = (s) => EXIT_LABELS[s] || String(s || "—").replace(/^EXIT_/, "").replaceAll("_", " ");
  const humanGate = (s) => (state && state.filter_display && state.filter_display[s]) || GATE_LABELS[s] || String(s || "—").replaceAll("_", " ");

  let state = null;
  let es = null;
  let activeTab = "live";
  let activeSettingsSub = "params";
  let activeBreakdownDim = "by_setup";

  // Dedicated Shadow Lab & Action Plan state
  let activeShadowLane = "";
  let activeShadowFilterMode = "ALL";
  let activeActionLane = "";
  let activeActionUrgency = "ALL";
  let activeAdvisorScope = "CURRENT";
  let activeAdvisorDateFrom = "";
  let cachedShadowPayload = null;
  let cachedActionPayload = null;
  let renderedActionCards = [];
  let activeWorkbenchFocus = null;

  function buildAdvisorQuery(lane) {
    const params = new URLSearchParams();
    if (lane) params.set("lane", lane);
    params.set("scope", activeAdvisorScope || "CURRENT");
    if (activeAdvisorScope === "FROM_DATE" && activeAdvisorDateFrom) {
      params.set("date_from", activeAdvisorDateFrom);
    }
    const q = params.toString();
    return q ? `?${q}` : "";
  }

  function syncEvalScopeUI(effectiveDate = "") {
    if (effectiveDate && !activeAdvisorDateFrom) activeAdvisorDateFrom = effectiveDate;
    ["#shadowEvalScopePills", "#actionEvalScopePills"].forEach((sel) => {
      document.querySelectorAll(`${sel} .seg-btn`).forEach((b) => {
        b.classList.toggle("active", b.dataset.evalscope === activeAdvisorScope);
      });
    });
    ["shadowEvalDateFrom", "actionEvalDateFrom"].forEach((id) => {
      const inp = $(id);
      if (!inp) return;
      inp.classList.toggle("hidden", activeAdvisorScope !== "FROM_DATE");
      if (activeAdvisorDateFrom && inp.value !== activeAdvisorDateFrom) {
        inp.value = activeAdvisorDateFrom;
      }
    });
  }

  // Trades reactive in-memory filter state (0ms instant filtering)
  let allTradesCache = [];
  let ledgerGranularity = "DAILY"; // DAILY | WEEKLY | MONTHLY
  const tradeFilters = {
    range: "ALL", // ALL | TODAY | YESTERDAY | THIS_WEEK | THIS_MONTH | 7D | 30D | CUSTOM
    from: "",
    to: "",
    lane: "ALL",
    version: "ALL",
    qview: "", // "" | WIN | LOSS | BIG_WIN | FULL_STOP | V4
    symbol: "", // "" or one of the 10 underlying symbols
    ledgerKey: "", // "" or clicked Daily/Weekly/Monthly row key
    query: "",
    sortKey: "exit_ts",
    sortDir: "desc",
  };

  // Order tape cache & filter state
  let lastOrdersCache = [];
  let activeOrderFilter = "ALL";
  let activeOrderLane = "ALL";
  let ledgerPeriodKeysCache = [];

  // Skipped setups filter state
  let activeGateDate = "";
  let activeGateStatus = "ALL";
  let activeGateReason = "";
  let activeGateSymbol = "";
  let cachedGatePayload = null;

  let lastAdvisorSyncKey = null;
  let lastOrdersSyncKey = null;
  let lastTradesSyncKey = null;
  let lastPreviewHash = "";
  let lastPreviewPayloadKey = "";

  const parseBootTs = (v) => {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? n : null;
  };
  let knownBootTs = parseBootTs(document.querySelector('meta[name="mcx-boot-ts"]')?.content);
  let reloadingForBoot = false;

  function showToast(msg) {
    const box = $("toastBox");
    box.textContent = msg;
    box.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => box.classList.add("hidden"), 3400);
  }

  async function refreshCsrfToken() {
    try {
      const resp = await fetch("/", { cache: "no-store", credentials: "same-origin" });
      if (!resp.ok) return null;
      const html = await resp.text();
      const match = html.match(/<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"/i);
      if (!match || !match[1]) return null;
      let meta = document.querySelector('meta[name="mcx-csrf-token"]');
      if (!meta) {
        meta = document.createElement("meta");
        meta.name = "mcx-csrf-token";
        document.head.appendChild(meta);
      }
      meta.content = match[1];
      const bootMatch = html.match(/<meta\s+name="mcx-boot-ts"\s+content="([^"]+)"/i);
      if (bootMatch && bootMatch[1]) {
        const parsed = parseBootTs(bootMatch[1].trim());
        if (parsed !== null) knownBootTs = parsed;
      }
      return match[1];
    } catch (_) {
      return null;
    }
  }

  function setHtmlIfChanged(el, html) {
    if (!el) return false;
    if (el._lastHtml === html) return false;
    el._lastHtml = html;
    el.innerHTML = html;
    return true;
  }

  async function apiJson(url, opts = {}) {
    const method = String(opts.method || "GET").toUpperCase();
    const headers = Object.assign({}, opts.headers || {});
    if (method !== "GET" && method !== "HEAD") {
      const meta = document.querySelector('meta[name="mcx-csrf-token"]');
      if (meta && meta.content) {
        headers["X-Titanium-Token"] = meta.content;
      }
    }
    const timeoutMs = Number(opts.timeoutMs) > 0 ? Number(opts.timeoutMs) : 8000;
    const controller = typeof AbortController !== "undefined" && !opts.signal ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
    const fetchOpts = Object.assign({}, opts, { headers });
    if ((method === "GET" || method === "HEAD") && !fetchOpts.cache) {
      fetchOpts.cache = "no-store";
    }
    if (controller) fetchOpts.signal = controller.signal;
    delete fetchOpts._csrfRetried;
    delete fetchOpts.timeoutMs;
    let res;
    let data;
    try {
      res = await fetch(url, fetchOpts);
      data = await res.json();
    } finally {
      if (timer) clearTimeout(timer);
    }
    if (
      res.status === 403 &&
      method !== "GET" &&
      method !== "HEAD" &&
      !opts._csrfRetried &&
      String(data.error || "").includes("X-Titanium-Token")
    ) {
      const freshToken = await refreshCsrfToken();
      if (freshToken) {
        return apiJson(url, Object.assign({}, opts, { _csrfRetried: true }));
      }
    }
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function isoDateOffset(daysAgo = 0) {
    const d = new Date();
    d.setDate(d.getDate() - daysAgo);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  // =========================================================================
  // 6-TAB ROUTING + SETTINGS SUB-TABS + KEYBOARD SHORTCUTS (1-6, Cmd+K, /, Esc)
  // =========================================================================
  const TAB_ORDER = ["live", "trades", "analytics", "shadow", "actions", "settings"];

  function switchSettingsSub(subName, preserveFocus = false) {
    activeSettingsSub = subName;
    if (!preserveFocus) clearWorkbenchFocus();
    document.querySelectorAll("#settingsSubTabs .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.sub === subName);
    });
    document.querySelectorAll(".settings-subpanel").forEach((p) => {
      p.classList.toggle("active", p.id === `sub-${subName}`);
    });
    if (subName === "params") return loadWorkbenchParams();
    if (subName === "skipped") loadGates();
    if (subName === "ops") {
      loadCheckpoints();
      loadOpsLogs();
    }
    return Promise.resolve();
  }

  function switchTab(tabName, preserveFocus = false) {
    activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabName}`);
    });
    if (tabName === "live") loadOrders();
    if (tabName === "trades") loadJournal();
    if (tabName === "analytics") loadPerformance();
    if (tabName === "shadow") {
      if (state) renderOpenShadows(state);
      loadShadowLab();
    }
    if (tabName === "actions") loadActionPlan();
    if (tabName === "settings") {
      if (state) renderTelemetry(state);
      return switchSettingsSub(activeSettingsSub, preserveFocus);
    }
    return Promise.resolve();
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab, false));
  });

  document.querySelectorAll("#settingsSubTabs .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchSettingsSub(btn.dataset.sub, false));
  });

  // =========================================================================
  // GLOBAL COMMAND PALETTE (Cmd+K / Ctrl+K — Linear / Raycast Standard)
  // =========================================================================
  let cmdOpen = false;
  let cmdItems = [];
  let cmdSelectedIdx = 0;

  function buildCommandCatalog() {
    const items = [
      // Quick Views
      { group: "Quick Views", label: "Today's Trades", sub: "Filter Trades to today", run: () => applyTradePreset({ range: "TODAY" }) },
      { group: "Quick Views", label: "Last 7 Days", sub: "Filter Trades to 7D", run: () => applyTradePreset({ range: "7D" }) },
      { group: "Quick Views", label: "Last 30 Days", sub: "Filter Trades to 30D", run: () => applyTradePreset({ range: "30D" }) },
      { group: "Quick Views", label: "Winners Only", sub: "Net P&L > 0", run: () => applyTradePreset({ qview: "WIN" }) },
      { group: "Quick Views", label: "Losers Only", sub: "Net P&L <= 0", run: () => applyTradePreset({ qview: "LOSS" }) },
      { group: "Quick Views", label: "Target Hit", sub: "Closed at hard profit target", run: () => applyTradePreset({ qview: "TARGET" }) },
      { group: "Quick Views", label: "1R+ Net Winners", sub: "Closed Net R >= +1.0R", run: () => applyTradePreset({ qview: "NET_1R" }) },
      { group: "Quick Views", label: "2R+ Net Winners", sub: "Closed Net R >= +2.0R", run: () => applyTradePreset({ qview: "NET_2R" }) },
      { group: "Quick Views", label: "Reached MFE 1R+", sub: "Peak MFE >= +1.0R intraday", run: () => applyTradePreset({ qview: "MFE_1R" }) },
      { group: "Quick Views", label: "Option SL Hits", sub: "Hard option-premium stop (EXIT_OPT_SL)", run: () => applyTradePreset({ qview: "OPT_SL" }) },
      { group: "Quick Views", label: "Underlying SL Hits", sub: "Chart ATR invalidation stop (EXIT_UNDERLYING_SL)", run: () => applyTradePreset({ qview: "UND_SL" }) },
      { group: "Quick Views", label: "Time / Dead Trade Exits", sub: "Stall Time or Dead Trade exits", run: () => applyTradePreset({ qview: "TIME_DEAD" }) },
      { group: "Quick Views", label: "Giveback >= 0.5R", sub: "Sorted by largest INR giveback", run: () => applyTradePreset({ qview: "GIVEBACK_05", sortKey: "giveback_inr", sortDir: "desc" }) },
      { group: "Quick Views", label: "Green -> Red Reversals", sub: "Peak >= +0.5R then closed flat/red", run: () => applyTradePreset({ qview: "GREEN_TO_RED", sortKey: "giveback_inr", sortDir: "desc" }) },
      { group: "Quick Views", label: "MCX Crude Oil Trades", sub: "Lane: MCX_CRUDE", run: () => applyTradePreset({ lane: "MCX_CRUDE" }) },
      { group: "Quick Views", label: "MCX NatGas Mini Trades", sub: "Lane: MCX_NATGAS", run: () => applyTradePreset({ lane: "MCX_NATGAS" }) },
      { group: "Quick Views", label: "NSE Stock Options Trades", sub: "Lane: NSE_STOCKS", run: () => applyTradePreset({ lane: "NSE_STOCKS" }) },
      { group: "Quick Views", label: "Reset All Trade Filters", sub: "Show full ledger", run: () => { resetTradeFilters(); switchTab("trades"); } },

      // Navigation
      { group: "Navigate", label: "Nightly Quant Brief", sub: "Executive scorecard, slippage stress test & P&L waterfall", kbd: "B", run: () => openQuantBriefModal() },
      { group: "Navigate", label: "Live Desk", sub: "Capital, open positions, radar", kbd: "1", run: () => switchTab("live") },
      { group: "Navigate", label: "Trades Ledger", sub: "Daily/Weekly/Monthly ledger & 10 instrument cards", kbd: "2", run: () => switchTab("trades") },
      { group: "Navigate", label: "Analytics", sub: "Go/No-Go checklist & breakdowns", kbd: "3", run: () => switchTab("analytics") },
      { group: "Navigate", label: "Shadow Lab", sub: "Paired exit replay, filter impact, parallel tests", kbd: "4", run: () => switchTab("shadow") },
      { group: "Navigate", label: "Action Plan", sub: "Priority recommendations & anomalies", kbd: "5", run: () => switchTab("actions") },
      { group: "Navigate", label: "Settings — Parameters (trading_params.py)", sub: "Edit capital, limits, exits, filters", kbd: "6", run: () => { switchTab("settings"); switchSettingsSub("params"); } },
      { group: "Navigate", label: "Settings — Skipped Setups Log", sub: "Gate funnel & decision audit", run: () => { switchTab("settings"); switchSettingsSub("skipped"); } },
      { group: "Navigate", label: "Settings — Checkpoints & System Logs", sub: "Rollback snapshots & daemon logs", run: () => { switchTab("settings"); switchSettingsSub("ops"); } },

      // Actions
      { group: "Actions", label: "Export Filtered Trades CSV", sub: "Download active slice", run: () => window.open($("btnExportCsv").href, "_blank") },
      { group: "Actions", label: "Preview Parameter Diff", sub: "Check pending trading_params.py changes", run: () => { switchTab("settings"); switchSettingsSub("params"); setTimeout(() => $("btnPreviewDiff").click(), 120); } },
      { group: "Actions", label: "Restart Background Daemon", sub: "Cleanly reload config & engine", run: () => triggerRestart() },
    ];

    // Add recent closed trades for instant lookup
    allTradesCache.slice(0, 15).forEach((t) => {
      items.push({
        group: "Recent Trades",
        label: `${t.trading_symbol || t.symbol} · ${fmtInr(t.net_pnl_inr, true)} (${fmtNum(t.net_r, 2)}R)`,
        sub: `${LANE_SHORT[t.lane] || t.lane} · ${humanSetup(t.setup_reason)} · ${humanExit(t.exit_reason)}`,
        run: () => openTradeDrawer(t.trade_id),
      });
    });

    return items;
  }

  function applyTradePreset(patch) {
    resetTradeFilters(false);
    Object.assign(tradeFilters, patch);
    if (tradeFilters.qview === "V4") tradeFilters.version = (state && state.strategy_version) || ($("versionBadge")?.dataset?.strategyVersion || "");
    syncTradeFilterUI();
    switchTab("trades");
    renderFilteredTrades();
  }

  function renderCmdResults() {
    const q = ($("cmdInput").value || "").trim().toLowerCase();
    const catalog = buildCommandCatalog();
    cmdItems = catalog.filter(
      (it) => !q || `${it.group} ${it.label} ${it.sub || ""}`.toLowerCase().includes(q)
    );
    if (cmdSelectedIdx >= cmdItems.length) cmdSelectedIdx = 0;

    if (!cmdItems.length) {
      $("cmdResults").innerHTML = `<div class="empty-cell">No matching commands or trades.</div>`;
      return;
    }

    let html = "";
    let lastGroup = "";
    cmdItems.forEach((it, idx) => {
      if (it.group !== lastGroup) {
        lastGroup = it.group;
        html += `<div class="cmd-group-lbl">${esc(it.group)}</div>`;
      }
      html += `
        <div class="cmd-item ${idx === cmdSelectedIdx ? "selected" : ""}" data-cmd-idx="${idx}">
          <div class="cmd-item-main">
            <strong>${esc(it.label)}</strong>
            <span class="cmd-item-sub">${esc(it.sub || "")}</span>
          </div>
          ${it.kbd ? `<kbd class="kbd">${esc(it.kbd)}</kbd>` : ""}
        </div>`;
    });
    $("cmdResults").innerHTML = html;

    document.querySelectorAll("[data-cmd-idx]").forEach((el) => {
      el.addEventListener("mouseenter", () => {
        cmdSelectedIdx = Number(el.dataset.cmdIdx);
        document.querySelectorAll("[data-cmd-idx]").forEach((x, i) => x.classList.toggle("selected", i === cmdSelectedIdx));
      });
      el.addEventListener("click", () => executeCmdItem(Number(el.dataset.cmdIdx)));
    });
  }

  function executeCmdItem(idx) {
    const item = cmdItems[idx];
    closeCmdPalette();
    if (item && typeof item.run === "function") item.run();
  }

  function openCmdPalette() {
    cmdOpen = true;
    cmdSelectedIdx = 0;
    $("cmdInput").value = "";
    $("cmdBackdrop").classList.remove("hidden");
    renderCmdResults();
    setTimeout(() => $("cmdInput").focus(), 10);
  }

  function closeCmdPalette() {
    cmdOpen = false;
    $("cmdBackdrop").classList.add("hidden");
  }

  $("btnCmdPalette").addEventListener("click", openCmdPalette);
  $("cmdBackdrop").addEventListener("click", (e) => {
    if (e.target === $("cmdBackdrop")) closeCmdPalette();
  });
  $("cmdInput").addEventListener("input", () => {
    cmdSelectedIdx = 0;
    renderCmdResults();
  });
  $("cmdInput").addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (cmdItems.length) {
        cmdSelectedIdx = (cmdSelectedIdx + 1) % cmdItems.length;
        renderCmdResults();
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (cmdItems.length) {
        cmdSelectedIdx = (cmdSelectedIdx - 1 + cmdItems.length) % cmdItems.length;
        renderCmdResults();
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      executeCmdItem(cmdSelectedIdx);
    }
  });

  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if (cmdOpen) closeCmdPalette();
      else openCmdPalette();
      return;
    }
    if (e.key === "Escape") {
      if (quantBriefOpen) closeAndDismissQuantBrief();
      else if (cmdOpen) closeCmdPalette();
      else closeDrawer();
      return;
    }
    if (cmdOpen) return;
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "/") {
      e.preventDefault();
      openCmdPalette();
      return;
    }
    if (e.key.toLowerCase() === "b") {
      e.preventDefault();
      openQuantBriefModal();
      return;
    }
    const idx = Number(e.key) - 1;
    if (idx >= 0 && idx < TAB_ORDER.length) switchTab(TAB_ORDER[idx]);
  });

  // =========================================================================
  // TOP BAR & LIVE DESK RENDERING + AUTO-UPDATE ON NEW TRADES / ANOMALIES
  // =========================================================================
  function fmt12hHHMM(val) {
    const digits = String(val || "").replace(/\D/g, "");
    if (digits.length < 3) return String(val || "—");
    const padded = digits.padStart(4, "0");
    let h = parseInt(padded.slice(0, 2), 10);
    const m = padded.slice(2, 4);
    const suffix = h >= 12 ? "PM" : "AM";
    h = h % 12;
    if (h === 0) h = 12;
    return `${h}:${m} ${suffix}`;
  }

  function fmt12hWindow(winStr) {
    if (!winStr) return "—";
    const parts = String(winStr).split(/[-–]/).map((s) => s.trim()).filter(Boolean);
    if (parts.length !== 2) return String(winStr);
    return `${fmt12hHHMM(parts[0])} – ${fmt12hHHMM(parts[1])}`;
  }

  function isLaneInWindow(laneObj, serverTs, globalMarketClosed) {
    if (laneObj && typeof laneObj.in_entry_window === "boolean") {
      return laneObj.in_entry_window && !laneObj.market_closed;
    }
    if (globalMarketClosed) return false;
    const winStr = (laneObj && laneObj.entry_window) || "";
    const parts = String(winStr).split(/[-–]/).map((s) => parseInt(s.replace(/\D/g, ""), 10));
    if (parts.length !== 2 || Number.isNaN(parts[0]) || Number.isNaN(parts[1])) return true;
    let hhmm = null;
    if (serverTs && serverTs.length >= 16) {
      hhmm = parseInt(serverTs.slice(11, 13) + serverTs.slice(14, 16), 10);
    } else {
      const now = new Date();
      hhmm = now.getHours() * 100 + now.getMinutes();
    }
    return hhmm >= parts[0] && hhmm <= parts[1];
  }

  function renderState(st) {
    const srvBoot = st ? parseBootTs(st.boot_ts) : null;
    if (srvBoot !== null) {
      if (knownBootTs !== null && srvBoot !== knownBootTs) {
        if (!reloadingForBoot) {
          reloadingForBoot = true;
          window.location.reload();
        }
        return;
      }
      if (knownBootTs === null) knownBootTs = srvBoot;
    }
    const hadState = Boolean(state);
    const wasFrozen = hadState ? isFreezeActive() : null;
    state = st;
    $("versionBadge").textContent = st.strategy_version || ($("versionBadge").dataset.strategyVersion || "");
    $("clockText").textContent = `${fmtTime(st.server_ts)} IST`;

    // Live Observation Freeze sync & automatic unlock on IST day rollover
    if (st.code_freeze_until !== undefined) {
      activeFreezeUntil = String(st.code_freeze_until || "").trim();
    }
    const nowFrozen = isFreezeActive();
    if (wasFrozen !== null && wasFrozen !== nowFrozen) {
      applyFreezeLockUI();
      if (wasFrozen && !nowFrozen) {
        showToast("Observation Freeze ended — Settings unlocked.");
      }
    }

    // Live auto-refresh only the active tab when trades/shadows/orders change (prevents HTTP/1.1 6-connection starvation)
    const syncKey = st.advisor_sync_key || "";
    const ordersSyncKey = st.orders_sync_key || "";
    let ordersReloadQueued = false;
    if (syncKey && syncKey !== lastAdvisorSyncKey) {
      const hadPrev = lastAdvisorSyncKey !== null;
      lastAdvisorSyncKey = syncKey;
      if (activeTab === "actions") loadActionPlan(true);
      if (activeTab === "shadow") loadShadowLab(true);
      if (hadPrev) {
        if (activeTab === "live") {
          ordersReloadQueued = true;
          loadOrders();
        }
        if (activeTab === "trades") loadJournal(true);
        if (activeTab === "analytics") loadPerformance();
      }
    }
    if (ordersSyncKey && ordersSyncKey !== lastOrdersSyncKey) {
      const hadPrevOrders = lastOrdersSyncKey !== null;
      lastOrdersSyncKey = ordersSyncKey;
      if (hadPrevOrders && !ordersReloadQueued && activeTab === "live") {
        loadOrders();
      }
    }

    const cap = st.capital || {};
    $("sessionPhasePill").textContent = cap.session_phase || "Standby";

    // Feed & Brand dot
    const feedPill = $("feedPill");
    const dot = $("brandDot");
    if (st.feed_paused) {
      feedPill.textContent = "Feed: Paused";
      feedPill.className = "pill pill-amber";
      dot.className = "brand-dot";
    } else if (st.ws_connected) {
      feedPill.textContent = "Feed: Live";
      feedPill.className = "pill pill-green";
      dot.className = "brand-dot ok";
    } else if (st.market_closed) {
      feedPill.textContent = "Feed: Standby";
      feedPill.className = "pill pill-muted";
      dot.className = "brand-dot";
    } else {
      feedPill.textContent = `Feed: ${st.feed_state || "Offline"}`;
      feedPill.className = "pill pill-red";
      dot.className = "brand-dot err";
    }

    // Self-clearing Feed Health Alert Pill (hidden when healthy or market closed)
    const fhPill = $("feedHealthAlertPill");
    if (fhPill) {
      const fDiag = st.feed_diagnostics || {};
      const fStateUp = String(st.feed_state || "").toUpperCase();
      const staleSec = Number(fDiag.stale_sec ?? fDiag.last_tick_age_sec ?? st.feed_stale_sec ?? 0);
      const dropCnt = Number(st.dropped_ticks ?? fDiag.dropped ?? fDiag.queue_dropped ?? 0);
      if (!st.market_closed && fStateUp.includes("CIRCUIT")) {
        fhPill.textContent = "Circuit Breaker";
        fhPill.className = "pill pill-red pill-clickable";
      } else if (!st.market_closed && !st.ws_connected && !st.feed_paused) {
        fhPill.textContent = "Feed Disconnected";
        fhPill.className = "pill pill-red pill-clickable";
      } else if (!st.market_closed && staleSec >= 15) {
        fhPill.textContent = `Feed Stale ${Math.round(staleSec)}s`;
        fhPill.className = "pill pill-red pill-clickable";
      } else if (!st.market_closed && dropCnt > 0) {
        fhPill.textContent = `Tick Drop (${dropCnt})`;
        fhPill.className = "pill pill-amber pill-clickable";
      } else {
        fhPill.className = "pill pill-red pill-clickable hidden";
      }
    }

    // Loss Cap Pill (Pure Typography)
    const hasMaxLoss = cap.account_max_daily_loss_rs != null && Number(cap.account_max_daily_loss_rs) > 0;
    const maxLoss = hasMaxLoss ? Number(cap.account_max_daily_loss_rs) : 0;
    const usedPct = Number(cap.account_loss_used_pct || 0);
    const lossUsed = hasMaxLoss ? Math.max(0, maxLoss - Number(cap.account_loss_remaining_rs ?? maxLoss)) : 0;
    const lcPill = $("lossCapPill");
    lcPill.textContent = hasMaxLoss
      ? `Loss Cap: ${fmtInr(lossUsed)} / ${fmtInr(maxLoss)} (${Math.round(usedPct)}%)`
      : "Loss Cap: —";
    lcPill.className = usedPct >= 75 ? "pill pill-red" : usedPct >= 40 ? "pill pill-amber" : "pill pill-muted";

    // Code changed banner
    const banner = $("codeChangedBanner");
    if (st.code_changed && (st.changed_files || []).length) {
      $("changedFilesText").textContent = st.changed_files.slice(0, 3).join(", ");
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
    renderFilterAlertBanner(st.filter_alerts || []);
    renderQuantBriefBanner(st.quant_brief || null);

    // Tickers
    const tickers = st.tickers || [];
    const tickerHtml = tickers
      .map((t) => {
        const chg =
          t.chg_pct == null
            ? ""
            : `<span class="t-chg ${pnlCls(t.chg_pct)}">${t.chg_pct > 0 ? "+" : ""}${fmtNum(t.chg_pct, 2)}%</span>`;
        return `<div class="ticker-item"><span class="t-lbl">${esc(t.label)}</span><span class="t-val">${t.ltp > 0 ? fmtNum(t.ltp, 2) : "—"}</span>${chg}</div>`;
      })
      .join("");
    setHtmlIfChanged($("tickerStrip"), tickerHtml);

    // Tab 1 Spatial Glass Hero + Tactile Numeric Control Rail
    $("kpiCapital").textContent = cap.current_capital != null ? fmtInr(cap.current_capital) : "—";
    $("kpiCapitalSub").textContent = `Start today: ${cap.starting_capital != null ? fmtInr(cap.starting_capital) : "—"}`;

    const todayPnl = Number(cap.today_realised_pnl || 0);
    $("kpiTodayPnl").textContent = fmtInr(todayPnl, true);
    $("kpiTodayPnl").className = `hero-pnl-val ${pnlCls(todayPnl)}`;
    $("kpiTodayCard").className = `card hero-glass-primary ${todayPnl > 0 ? "accent-green" : todayPnl < 0 ? "accent-red" : "accent-blue"}`;
    $("kpiTodaySub").textContent = `${cap.today_closed || 0} closed · ${cap.today_wins || 0}W / ${cap.today_losses || 0}L · ${fmtNum(cap.today_win_rate || 0, 1)}% win`;

    // Self-clearing Hero Peak Giveback Pill (hidden unless peak > 0 and gave back >= 40% & >= ₹250)
    const heroGbPill = $("heroGivebackPill");
    if (heroGbPill) {
      const todayPeak = Number(cap.today_peak_pnl || 0);
      const heroGb = todayPeak > 0 ? Math.max(0, todayPeak - todayPnl) : 0;
      const heroGbPct = todayPeak > 0 ? (heroGb / todayPeak) * 100 : 0;
      if (todayPeak > 0 && heroGb >= 250 && heroGbPct >= 40) {
        heroGbPill.textContent = `Peak Giveback ${fmtInr(heroGb)}`;
        heroGbPill.className = "pill pill-amber";
      } else {
        heroGbPill.className = "pill pill-amber hidden";
      }
    }

    const todayDd = Number(cap.today_max_dd || 0);
    const ddVal = Math.abs(todayDd);
    $("kpiTodayDd").textContent = ddVal > 0 ? `-${fmtInr(ddVal)}` : "₹0";
    $("kpiTodayDd").className = ddVal > 0 ? "neg" : "muted";
    const monthStartVal = cap.monthly_starting_capital ?? cap.month_start_capital ?? cap.base_capital;
    $("kpiMonthStart").textContent = monthStartVal != null ? fmtInr(monthStartVal) : "—";

    const depAmt = Number(cap.deployed || 0);
    const curCapAmt = Number(cap.current_capital || 0);
    const depPctNow = curCapAmt > 0 ? (depAmt / curCapAmt) * 100 : 0;
    $("kpiMargin").textContent = fmtInr(depAmt);
    $("kpiMarginSub").textContent = `Free: ${fmtInr(cap.free || 0)} · Peak: ${fmtNum(cap.peak_deployed_pct || 0, 1)}%`;
    const mTightPill = $("marginTightPill");
    if (mTightPill) {
      if (depPctNow >= 88) {
        mTightPill.textContent = `Margin Tight (${Math.round(depPctNow)}%)`;
        mTightPill.className = "pill pill-red";
      } else if (depPctNow >= 75) {
        mTightPill.textContent = `Margin Tight (${Math.round(depPctNow)}%)`;
        mTightPill.className = "pill pill-amber";
      } else {
        mTightPill.className = "pill pill-amber hidden";
      }
    }

    const openPos = st.open_positions || [];
    const openSh = st.open_shadows || [];
    const unr = openPos.reduce((a, p) => a + Number(p.unrealized_inr || 0), 0);
    const shUnr = openSh.reduce((a, s) => a + Number(s.unrealized_inr || 0), 0);
    const openPnlEl = $("kpiOpenPnl");
    if (openPnlEl) {
      openPnlEl.textContent = openPos.length ? fmtInr(unr, true) : "₹0";
      openPnlEl.className = `rail-pnl-big ${openPos.length ? pnlCls(unr) : "muted"}`;
    }
    const openCntEl = $("kpiOpenCount");
    openCntEl.textContent = `${openPos.length} Open`;
    openCntEl.className = `rail-count-pill ${openPos.length > 0 ? "active" : ""}`;
    $("kpiOpenSub").textContent = openSh.length
      ? `Live Unrealized · Shadow: ${openSh.length} (${fmtInr(shUnr, true)})`
      : `Live Unrealized · Shadow: 0`;
    $("openPosBadge").textContent = `${openPos.length} open`;

    const lossRem = Number(cap.account_loss_remaining_rs ?? maxLoss);
    const openRiskRs = openPos.reduce((acc, p) => {
      const units = Number(p.total_units || (Number(p.lots || 0) * Number(p.lot_size || 0)));
      const entry = Number(p.entry_fill || 0);
      const sl = Number(p.current_opt_sl || 0);
      const chg = Number(p.entry_charges_inr || 0);
      if (entry > 0 && sl > 0 && units > 0) {
        return acc + Math.max(0, (entry - sl) * units + chg);
      }
      return acc + Math.max(0, Number(p.one_r_inr || p.position_1r_inr || 0));
    }, 0);
    $("kpiLossBuf").textContent = fmtInr(lossRem);
    $("kpiLossBuf").className = `rail-val ${usedPct >= 75 || (openPos.length > 0 && openRiskRs > lossRem) ? "neg" : usedPct >= 40 ? "warn" : "pos"}`;
    $("kpiLossBufSub").innerHTML = openPos.length > 0
      ? `${Math.round(usedPct)}% used of ${fmtInr(maxLoss)} cap · <span class="${openRiskRs > lossRem ? "neg" : "warn"}">${fmtInr(openRiskRs)} at stop</span>`
      : `${Math.round(usedPct)}% used of ${fmtInr(maxLoss)} cap`;

    const sc = cap.session_capital_by_lane || {};
    const fmtK = (v) => (v > 0 ? `₹${Math.round(Number(v) / 1000)}k` : "₹0");
    $("kpiPoolSplit").textContent = cap.session_pool_display || `${fmtK(sc.MCX_CRUDE)} · ${fmtK(sc.MCX_NATGAS)} · ${fmtK(sc.NSE_STOCKS)}`;
    $("kpiPoolSplitSub").textContent = cap.session_pool_sub || "Shared capital pool";

    const liveBadge = $("badgeLive");
    liveBadge.textContent = String(openPos.length);
    liveBadge.classList.toggle("hidden", openPos.length === 0);

    const shBadge = $("badgeShadow");
    shBadge.textContent = String(openSh.length);
    shBadge.classList.toggle("hidden", openSh.length === 0);

    // 3 Symmetrical Executive Lane Cards (12h AM/PM, Win/Loss, Dynamic Loss Cap, Auto Gray-Out Outside Window)
    const lanes = st.lane_status || {};
    const laneCardsHtml = ["MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS"]
      .map((lk) => {
        const l = lanes[lk] || {};
        const pnl = Number(l.day_pnl_inr || 0);
        const paused = Boolean(l.manual_paused);
        const lockRsn = l.lock_reason || "";
        const inWindow = isLaneInWindow(l, st.server_ts, st.market_closed);
        const isInactive = !inWindow && !lockRsn;

        let pillCls = "pill-green";
        let pillTxt = "Active";
        let accentCls = pnl > 0 ? "accent-green" : pnl < 0 ? "accent-red" : "accent-blue";
        if (paused) {
          pillCls = "pill-amber";
          pillTxt = "Paused";
          accentCls = "accent-amber";
        } else if (lockRsn) {
          pillCls = "pill-red";
          pillTxt = lockRsn;
          accentCls = "accent-red";
        } else if (!inWindow) {
          pillCls = "pill-muted";
          pillTxt = "Outside Market Window";
          accentCls = "";
        }

        const maxDayLoss = Math.max(0, Number(l.max_daily_loss_rs || 0));
        const lossUsedAmt = l.daily_loss_used_rs != null ? Number(l.daily_loss_used_rs) : Math.max(0, -pnl);
        const lossRemAmt = l.daily_loss_remaining_rs != null ? Number(l.daily_loss_remaining_rs) : Math.max(0, maxDayLoss - lossUsedAmt);
        const lossUsedPct = maxDayLoss > 0 ? Math.min(100, Math.round((lossUsedAmt / maxDayLoss) * 100)) : 0;

        const cdMin = Number(l.cooldown_remaining_min || 0);
        const consecLosses = Number(l.consec_losses || 0);
        const maxDayTrades = Number(l.max_daily_trades || 0);
        const tradesToday = Number(l.trades_today || 0);
        const riskPills = [];
        if (cdMin > 0) {
          riskPills.push(`<span class="pill pill-amber">Cooldown ${Math.ceil(cdMin)}m</span>`);
        } else if (consecLosses >= 2) {
          riskPills.push(`<span class="pill pill-amber">${consecLosses}L Streak</span>`);
        }
        if (l.profit_floor_inr != null && Number(l.booked_high_inr || 0) > 0) {
          riskPills.push(`<span class="pill pill-green">Floor ${fmtInr(l.profit_floor_inr)}</span>`);
        }
        if (lossUsedPct >= 70 && !lockRsn) {
          riskPills.push(`<span class="pill pill-amber">${lossUsedPct}% Cap</span>`);
        }
        if (maxDayTrades > 0 && tradesToday === maxDayTrades - 1 && !lockRsn) {
          riskPills.push(`<span class="pill pill-amber">1 Trade Left</span>`);
        }
        if (inWindow && !paused && !lockRsn) {
          const winParts = String(l.entry_window || "").split(/[-–]/).map((s) => parseInt(s.replace(/\D/g, ""), 10));
          const endHhmm = l.entry_end_hhmm != null ? Number(l.entry_end_hhmm) : (winParts.length === 2 && !Number.isNaN(winParts[1]) ? winParts[1] : null);
          if (endHhmm != null) {
            const endMin = Math.floor(endHhmm / 100) * 60 + (endHhmm % 100);
            let curMin = null;
            if (st.server_ts && st.server_ts.length >= 16) {
              curMin = parseInt(st.server_ts.slice(11, 13), 10) * 60 + parseInt(st.server_ts.slice(14, 16), 10);
            } else {
              const nowDt = new Date();
              curMin = nowDt.getHours() * 60 + nowDt.getMinutes();
            }
            const remMin = endMin - curMin;
            if (remMin > 0 && remMin <= 15) {
              riskPills.push(`<span class="pill pill-amber">Window ${remMin}m</span>`);
            }
          }
        }
        const riskPillHtml = riskPills.join("");

        // Win/Loss, Win/Loss INR totals, Avg Win/Loss, Charges, Giveback, Max DD, and Recovery Factor
        let wins = l.wins_today;
        let losses = l.losses_today;
        let winTotalInr = l.win_total_inr;
        let lossTotalInr = l.loss_total_inr;
        let maxDdInr = l.max_dd_inr;
        let recoveryFactor = l.recovery_factor;
        let chargesInr = l.charges_today_inr;
        let feeDragPct = l.fee_drag_pct;
        let avgWinInr = l.avg_win_inr;
        let avgLossInr = l.avg_loss_inr;
        let payoffRatio = l.payoff_ratio;
        if (wins == null || losses == null || winTotalInr == null || lossTotalInr == null || maxDdInr == null || chargesInr == null) {
          const laneClosed = (lastOrdersCache || [])
            .filter((o) => o.lane === lk && o.kind !== "OPEN" && !o.is_open && o.kind !== "REJECTED" && o.net_pnl_inr != null)
            .sort((a, b) => String(a.exit_ts || a.ts || "").localeCompare(String(b.exit_ts || b.ts || "")));
          let wCnt = 0;
          let lCnt = 0;
          let wSum = 0;
          let wGrossSum = 0;
          let lSum = 0;
          let chSum = 0;
          let run = 0;
          let pk = 0;
          let mdd = 0;
          for (const o of laneClosed) {
            const v = Number(o.net_pnl_inr || 0);
            const ch = Number(o.charges_inr || 0);
            chSum += ch;
            if (v > 0) {
              wCnt += 1;
              wSum += v;
              wGrossSum += o.gross_pnl_inr != null ? Number(o.gross_pnl_inr) : v + ch;
            } else {
              lCnt += 1;
              lSum += Math.abs(v);
            }
            run += v;
            if (run > pk) pk = run;
            const dd = pk - run;
            if (dd > mdd) mdd = dd;
          }
          if (wins == null) wins = wCnt;
          if (losses == null) losses = lCnt;
          if (winTotalInr == null) winTotalInr = wSum;
          if (lossTotalInr == null) lossTotalInr = lSum;
          if (maxDdInr == null) maxDdInr = mdd;
          if (recoveryFactor == null) recoveryFactor = mdd > 0 ? pnl / mdd : null;
          if (chargesInr == null) chargesInr = chSum;
          if (feeDragPct == null) feeDragPct = wGrossSum > 0 ? (chSum / wGrossSum) * 100 : 0;
        }
        const closedCnt = Number(wins || 0) + Number(losses || 0);
        const wTot = Number(winTotalInr || 0);
        const lTot = Number(lossTotalInr || 0);
        if (avgWinInr == null) avgWinInr = wins > 0 ? wTot / wins : 0;
        if (avgLossInr == null) avgLossInr = losses > 0 ? lTot / losses : 0;
        if (payoffRatio == null) payoffRatio = avgLossInr > 0 && avgWinInr > 0 ? avgWinInr / avgLossInr : null;

        const pfShort = lTot > 0 && wTot > 0 ? `PF ${fmtNum(wTot / lTot, 2)}` : "";
        const wrTxt = closedCnt > 0
          ? `${Math.round((wins / closedCnt) * 100)}% win${pfShort ? ` · ${pfShort}` : ""}`
          : "No exits";

        const winLossInrHtml = closedCnt > 0
          ? `<span class="pos">${wTot > 0 ? fmtInr(wTot, true) : "₹0"}</span> / <span class="neg">${lTot > 0 ? `-${fmtInr(lTot)}` : "₹0"}</span>`
          : `<span class="muted">₹0 / ₹0</span>`;
        const avgSubTxt = closedCnt > 0
          ? `Avg ${avgWinInr > 0 ? fmtInr(avgWinInr, true) : "₹0"} / ${avgLossInr > 0 ? `-${fmtInr(avgLossInr)}` : "₹0"}${payoffRatio != null ? ` · ${fmtNum(payoffRatio, 2)}×` : ""}`
          : "No exits";

        const mddVal = Number(maxDdInr || 0);
        let rfMainHtml = `<span class="muted">—</span>`;
        let rfSubTxt = "DD ₹0";
        if (mddVal > 0 && recoveryFactor != null) {
          const rfNum = Number(recoveryFactor);
          const rfCls = rfNum >= 1 ? "pos" : rfNum > 0 ? "warn" : "neg";
          rfMainHtml = `<span class="${rfCls}">${fmtNum(rfNum, 2)}×</span>`;
          rfSubTxt = `DD ${fmtInr(mddVal)} · Net ${fmtInr(pnl, true)}`;
        } else if (pnl > 0) {
          rfMainHtml = `<span class="pos">∞</span>`;
          rfSubTxt = `DD ₹0 · Net ${fmtInr(pnl, true)}`;
        }

        const bookedHigh = Number(l.booked_high_inr || 0);
        const givebackInr = l.giveback_inr != null ? Number(l.giveback_inr) : Math.max(0, bookedHigh - pnl);
        const givebackSubTxt = givebackInr > 0
          ? `Giveback ${fmtInr(givebackInr)}`
          : bookedHigh > 0
          ? "At peak"
          : "No peak yet";

        const chVal = Number(chargesInr || 0);
        const fdVal = Number(feeDragPct || 0);
        const feesSubTxt = chVal > 0
          ? `Fees ${fmtInr(chVal)}${Number(wins || 0) === 0 ? " · 0W" : fdVal > 0 ? ` · ${fmtNum(fdVal, 1)}%` : ""}`
          : "Fees ₹0";

        const lossCapCls = lossUsedPct >= 75 ? "neg" : lossUsedAmt > 0 ? "warn" : "pos";
        const lossCapHtml = `<strong class="${lossCapCls}">${fmtInr(lossRemAmt)} left</strong><span class="lane-meta-sub">of ${fmtInr(maxDayLoss)} cap</span>`;

        return `
          <div class="card lane-card ${accentCls} ${isInactive ? "lane-inactive" : ""}">
            <div class="lane-top">
              <div>
                <div class="lane-name">${LANE_LABELS[lk]}</div>
                <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:4px">
                  <span class="pill ${pillCls}">${esc(pillTxt)}</span>
                  ${riskPillHtml}
                </div>
              </div>
              <button class="btn btn-sm ${paused ? "btn-primary" : "btn-ghost"}" data-lane-toggle="${lk}" data-paused="${paused ? "0" : "1"}">
                ${paused ? "Resume Entries" : "Pause Entries"}
              </button>
            </div>
            <div class="lane-pnl-row">
              <div class="lane-pnl ${pnlCls(pnl)}">${fmtInr(pnl, true)}</div>
              <div class="lane-cap-note">Loss cap used: ${lossUsedPct}%</div>
            </div>
            <div class="lane-meta-grid">
              <div class="lane-meta-item"><span>Trades Today</span><strong>${l.trades_today || 0} / ${l.max_daily_trades || 0}</strong></div>
              <div class="lane-meta-item"><span>Win / Loss</span><strong><span class="pos">${wins}W</span> / <span class="neg">${losses}L</span></strong><span class="lane-meta-sub">${wrTxt}</span></div>
              <div class="lane-meta-item"><span>Win / Loss Total</span><strong>${winLossInrHtml}</strong><span class="lane-meta-sub">${avgSubTxt}</span></div>
              <div class="lane-meta-item"><span>Day R</span><strong class="${pnlCls(l.day_r)}">${fmtNum(l.day_r || 0, 2)}R</strong><span class="lane-meta-sub">${feesSubTxt}</span></div>
              <div class="lane-meta-item"><span>Peak Booked</span><strong>${fmtInr(bookedHigh)}</strong><span class="lane-meta-sub">${givebackSubTxt}</span></div>
              <div class="lane-meta-item"><span>Recovery Factor</span><strong>${rfMainHtml}</strong><span class="lane-meta-sub">${rfSubTxt}</span></div>
              <div class="lane-meta-item"><span>Daily Loss Cap</span>${lossCapHtml}</div>
              <div class="lane-meta-item"><span>Entry Window</span><strong>${esc(fmt12hWindow(l.entry_window))}</strong></div>
            </div>
          </div>`;
      })
      .join("");

    if (setHtmlIfChanged($("laneCardsGrid"), laneCardsHtml)) {
      document.querySelectorAll("[data-lane-toggle]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (btn.disabled) return;
          const lane = btn.dataset.laneToggle;
          const paused = btn.dataset.paused === "1";
          if (!paused && state && !state.market_closed) {
            if (!window.confirm(`Resume live entries for ${LANE_LABELS[lane] || lane}?`)) return;
          }
          btn.disabled = true;
          try {
            await apiJson("/api/lane/pause", {
              method: "POST",
              headers: { "Content-Type": "application/json", "X-Titanium-Action": "pause" },
              body: JSON.stringify({ lane, paused }),
            });
            showToast(`${LANE_LABELS[lane]} ${paused ? "paused for new entries" : "resumed"}`);
            refreshOnce();
          } catch (err) {
            showToast(err.message);
          } finally {
            btn.disabled = false;
          }
        });
      });
    }

    // Open Positions Table (12 Columns — Full Live Telemetry)
    if (!openPos.length) {
      setHtmlIfChanged($("openPosBody"), `<tr><td colspan="12" class="empty-cell">No open positions right now.</td></tr>`);
    } else {
      const openPosHtml = openPos
        .map((p) => {
          const ms = p.milestones || {};
          const nextTgt = ms.target_px ? `Target ₹${fmtNum(ms.target_px, 2)}` : `Trail Stage ${p.active_rung}`;
          const slSub = Number(p.sl_breach_ticks || 0) > 0 ? `<div class="sub-cell neg">Breach ${p.sl_breach_ticks}t</div>` : "";
          const peakTxt = p.peak_bid > 0 ? `₹${fmtNum(p.peak_bid, 2)} · +${fmtNum(p.mfe_r, 2)}R` : `${fmtNum(p.mfe_r, 2)}R`;
          const lockedNet = Number(p.cur_locked_net_inr ?? ms.cur_locked_net_inr ?? 0);
          const stagePills = [`<span class="pill pill-blue">${esc(String(p.exit_stage || "").replaceAll("_", " "))}</span>`];
          if (lockedNet > 0) stagePills.push(`<span class="pill pill-green" title="Trigger floor net estimate (excludes gap-through slippage on fast drops)">Floor Est. ${fmtInr(lockedNet, true)}</span>`);
          if (p.tp_pending_confirm) stagePills.push(`<span class="pill pill-green">TP Confirming</span>`);
          if (p.dead_trade_near) stagePills.push(`<span class="pill pill-amber">Dead Trade 1b</span>`);
          return `
            <tr>
              <td><strong>${esc(p.trading_symbol || p.symbol)}</strong><div class="sub-cell">${p.lots}L · ${esc(p.side)}</div></td>
              <td>${esc(LANE_SHORT[p.lane] || p.lane)}</td>
              <td><span class="pill pill-muted" title="${esc(p.setup_reason || "")}">${esc(humanSetup(p.setup_reason))}</span></td>
              <td class="num">₹${fmtNum(p.entry_fill, 2)}</td>
              <td class="num">₹${fmtNum(p.live_bid, 2)}</td>
              <td class="num">₹${fmtNum(p.current_opt_sl, 2)}${slSub}</td>
              <td class="num"><span class="${pnlCls(p.mfe_r)}">${esc(peakTxt)}</span><div class="sub-cell muted">Low ${fmtNum(p.mae_r, 2)}R</div></td>
              <td class="num muted">${fmtInr(p.position_1r_inr || 0)}</td>
              <td class="num muted">${p.bars_held ?? 0}b</td>
              <td class="num ${pnlCls(p.unrealized_inr)}"><strong>${fmtInr(p.unrealized_inr, true)}</strong></td>
              <td><div style="display:flex;flex-wrap:wrap;gap:4px">${stagePills.join("")}</div><div class="sub-cell">${esc(nextTgt)}</div></td>
              <td class="num"><button class="btn btn-danger-subtle btn-sm" data-flatten-id="${esc(p.trade_id)}">Flatten</button></td>
            </tr>`;
        })
        .join("");

      if (setHtmlIfChanged($("openPosBody"), openPosHtml)) {
        document.querySelectorAll("[data-flatten-id]").forEach((btn) => {
          btn.addEventListener("click", async (e) => {
            e.stopPropagation();
            const tid = btn.dataset.flattenId;
            if (!confirm(`Close open paper position ${tid} at current market bid?`)) return;
            try {
              await apiJson("/api/position/flatten", {
                method: "POST",
                headers: { "Content-Type": "application/json", "X-Titanium-Action": "flatten" },
                body: JSON.stringify({ trade_id: tid }),
              });
              showToast(`Flatten requested for ${tid}`);
              refreshOnce();
            } catch (err) {
              showToast(err.message);
            }
          });
        });
      }
    }
    syncOpenOrdersFromState(openPos);

    // Market Radar (12 Columns — Full Microstructure Telemetry + Outside-Window Dimming)
    const radar = st.radar || [];
    $("radarCountPill").textContent = `${radar.length} symbols`;
    const radarHtml = radar
      .map((r) => {
        const rowInWindow = isLaneInWindow(lanes[r.lane], st.server_ts, st.market_closed);
        const biasPill = r.ema_bias === "BULL" ? "pill-green" : r.ema_bias === "BEAR" ? "pill-red" : "pill-muted";
        const biasLabel = r.ema_bias === "BULL" ? "Bullish" : r.ema_bias === "BEAR" ? "Bearish" : "Flat";
        const vRaw = String(r.vwap_bias || "").toUpperCase();
        const vwapPill = vRaw === "ABOVE" || vRaw === "BULL" ? "pill-green" : vRaw === "BELOW" || vRaw === "BEAR" ? "pill-red" : "pill-muted";
        const vwapLabel = vRaw === "ABOVE" || vRaw === "BULL" ? "Above" : vRaw === "BELOW" || vRaw === "BEAR" ? "Below" : "Flat";
        const ready = String(r.gate_proximity || "—");
        const readyLower = ready.toLowerCase();
        const isBlocked =
          readyLower.includes("blackout") ||
          readyLower.includes("ban") ||
          readyLower.includes("cooldown") ||
          readyLower.includes("cap") ||
          readyLower.includes("closed") ||
          readyLower.includes("paused") ||
          readyLower.includes("outside");
        const aligned =
          (r.ema_bias === "BULL" && (vRaw === "ABOVE" || vRaw === "BULL")) ||
          (r.ema_bias === "BEAR" && (vRaw === "BELOW" || vRaw === "BEAR"));
        const isArmed = Boolean(r.is_armed) && rowInWindow && !isBlocked && !ready.startsWith("Ready");
        let readyCls = "pill-muted";
        let readyTxt = ready;
        if (!rowInWindow) {
          readyCls = "pill-muted";
          readyTxt = "Outside window";
        } else if (ready.startsWith("Ready")) {
          readyCls = "pill-green";
        } else if (readyLower.includes("blackout") || readyLower.includes("ban") || readyLower.includes("cap")) {
          readyCls = "pill-red";
        } else if (readyLower.includes("cooldown")) {
          readyCls = "pill-amber";
        } else if (isArmed) {
          readyCls = "pill-blue";
          readyTxt = "Armed";
        }
        const symUp = String(r.symbol || "").toUpperCase();
        return `
          <tr class="clickable ${rowInWindow ? "" : "radar-row-inactive"}" data-radar-sym="${esc(symUp)}" title="Click to view ${esc(r.symbol)} trades">
            <td><strong>${esc(r.symbol)}</strong></td>
            <td class="muted">${esc(LANE_SHORT[r.lane] || r.lane || "—")}</td>
            <td class="num">${r.ltp > 0 ? fmtNum(r.ltp, 2) : "—"}</td>
            <td class="num ${pnlCls(r.chg_pct)}">${r.chg_pct == null ? "—" : `${r.chg_pct > 0 ? "+" : ""}${fmtNum(r.chg_pct, 2)}%`}</td>
            <td><span class="pill ${biasPill}">${esc(biasLabel)}</span></td>
            <td><span class="pill ${vwapPill}">${esc(vwapLabel)}</span></td>
            <td class="num ${pnlCls(r.ofi_z)}">${r.ofi_z != null ? fmtNum(r.ofi_z, 2) : "—"}</td>
            <td class="num muted">${r.er_13 != null ? fmtNum(r.er_13, 2) : "—"}</td>
            <td class="num ${pnlCls(r.rs_vs_nifty_pct)}">${r.rs_vs_nifty_pct == null ? "—" : `${r.rs_vs_nifty_pct > 0 ? "+" : ""}${fmtNum(r.rs_vs_nifty_pct, 2)}%`}</td>
            <td class="num">${r.adx14 > 0 ? fmtNum(r.adx14, 1) : "—"}</td>
            <td class="num muted">${r.atr14 > 0 ? fmtNum(r.atr14, 2) : "—"}</td>
            <td><span class="pill ${readyCls}" title="${esc(ready)}">${esc(readyTxt)}</span></td>
          </tr>`;
      })
      .join("");

    if (setHtmlIfChanged($("radarBody"), radarHtml)) {
      document.querySelectorAll("[data-radar-sym]").forEach((tr) => {
        tr.addEventListener("click", () => {
          const sym = tr.dataset.radarSym;
          if (sym) applyTradePreset({ symbol: sym });
        });
      });
    }

    // Off-screen tabs: only update DOM when that tab is visible (re-rendered on switchTab)
    $("openShadowsPill").textContent = `${openSh.length} open`;
    if (activeTab === "shadow") renderOpenShadows(st);
    if (activeTab === "settings") renderTelemetry(st);
  }

  function renderOpenShadows(st) {
    const openSh = (st && st.open_shadows) || [];
    $("openShadowsPill").textContent = `${openSh.length} open`;
    const openShHtml = openSh.length
      ? openSh
          .map((s) => {
            const label = String(s.tag || "").startsWith("GHOST:")
              ? `Filter: ${humanGate(String(s.tag).replace("GHOST:", ""))}`
              : String(s.tag || "").replaceAll("_", " ");
            const liveBid = Number(s.live_bid ?? s.peak_bid ?? s.entry_fill ?? 0);
            const unrInr = Number(s.unrealized_inr ?? 0);
            const unrR = Number(s.unrealized_r ?? 0);
            const barsTxt = s.bars_held != null ? `${s.bars_held}b` : "";
            const metaSub = [s.session_bucket || "", barsTxt].filter(Boolean).join(" · ");
            return `
          <tr>
            <td><strong>${esc(label)}</strong>${s.detail ? `<div class="muted" style="font-size:11px">${esc(s.detail)}</div>` : ""}</td>
            <td><strong>${esc(s.trading_symbol || s.symbol)}</strong>${metaSub ? `<div class="muted" style="font-size:11px">${esc(metaSub)}</div>` : ""}</td>
            <td class="num">₹${fmtNum(s.entry_fill, 2)}</td>
            <td class="num">${liveBid > 0 ? `₹${fmtNum(liveBid, 2)}` : "—"}</td>
            <td class="num">₹${fmtNum(s.current_opt_sl, 2)}</td>
            <td class="num ${pnlCls(unrInr)}"><strong>${fmtInr(unrInr, true)}</strong><div class="muted" style="font-size:11px">${fmtNum(unrR, 2)}R</div></td>
            <td class="num"><span class="${pnlCls(s.mfe_r)}">${fmtNum(s.mfe_r, 2)}R</span> <span class="muted">/ ${fmtNum(s.mae_r ?? 0, 2)}R</span></td>
            <td><span class="pill pill-blue">${esc(String(s.exit_stage || "INITIAL").replaceAll("_", " "))}</span></td>
          </tr>`;
          })
          .join("")
      : `<tr><td colspan="8" class="empty-cell">No active test positions right now.</td></tr>`;
    setHtmlIfChanged($("openShadowsBody"), openShHtml);
  }

  function renderTelemetry(st) {
    const diag = (st && st.feed_diagnostics) || {};
    const cstat = (st && st.cache_status) || {};
    const telHtml = [
      ["Feed State", (st && st.feed_state) || "—"],
      ["Subscribed Keys", (st && st.subscribed_keys) ?? 0],
      ["Reconnects", (st && st.reconnect_count) ?? 0],
      ["Queue Depth", `${diag.queue_size ?? 0} / ${diag.queue_max ?? 50000}`],
      ["Dropped Ticks", (st && st.dropped_ticks) ?? 0],
      ["BOD Contracts", cstat.contracts_loaded ?? 0],
    ]
      .map(([k, v]) => `<div class="tel-item"><span>${esc(k)}</span><strong>${esc(v)}</strong></div>`)
      .join("");
    setHtmlIfChanged($("telemetryGrid"), telHtml);
  }

  // =========================================================================
  // TAB 1: TODAY'S TRADES (1 CONSOLIDATED ROW PER TRADE — 12 COLUMNS)
  // =========================================================================
  function buildOpenOrderRowFromPosition(p) {
    const unr = p.unrealized_inr != null ? Number(p.unrealized_inr) : null;
    const entryChg = Math.round(Number(p.entry_charges_inr || 0) * 100) / 100;
    const netUnr = unr != null ? Math.round((unr - entryChg) * 100) / 100 : null;
    const pos1r = Number(p.position_1r_inr || 0);
    const liveNetR = netUnr != null && pos1r > 0 ? Math.round((netUnr / pos1r) * 100) / 100 : null;
    return {
      kind: "OPEN",
      trade_id: p.trade_id,
      lane: p.lane,
      symbol: p.symbol,
      trading_symbol: p.trading_symbol || p.symbol,
      side: p.side,
      setup_reason: p.setup_reason,
      lots: Number(p.lots || 0),
      lot_size: Number(p.lot_size || 0),
      ts: p.entry_ts || "",
      entry_ts: p.entry_ts || "",
      exit_ts: null,
      entry_fill: Number(p.entry_fill || 0),
      exit_fill: Number(p.live_bid ?? p.entry_fill ?? 0),
      charges_inr: entryChg,
      net_pnl_inr: netUnr,
      gross_pnl_inr: unr,
      position_1r_inr: pos1r,
      net_r: liveNetR,
      current_opt_sl: p.current_opt_sl,
      exit_stage: p.exit_stage,
      mfe_r: p.mfe_r,
      mae_r: p.mae_r,
      bars_held: p.bars_held,
      exit_reason: null,
      state: "OPEN",
      is_open: true,
    };
  }

  function syncOpenOrdersFromState(openPos) {
    const nonOpen = (lastOrdersCache || []).filter((o) => o && o.kind !== "OPEN" && !o.is_open);
    const closedIds = new Set(
      nonOpen
        .filter((o) => o.kind === "CLOSED" && o.trade_id)
        .map((o) => String(o.trade_id))
    );
    const liveOpenRows = (openPos || [])
      .filter((p) => p && (!p.trade_id || !closedIds.has(String(p.trade_id))))
      .map(buildOpenOrderRowFromPosition)
      .sort((a, b) => String(b.ts || "").localeCompare(String(a.ts || "")));
    lastOrdersCache = liveOpenRows.concat(nonOpen);
    renderOrders();
  }

  function renderOrders() {
    const rows = lastOrdersCache.filter((o) => {
      if (activeOrderLane !== "ALL" && o.lane !== activeOrderLane) return false;
      if (activeOrderFilter === "WINS") return o.net_pnl_inr != null && Number(o.net_pnl_inr) > 0;
      if (activeOrderFilter === "LOSSES") return o.net_pnl_inr != null && Number(o.net_pnl_inr) <= 0;
      return true;
    });
    const ordersHtml = rows.length
      ? rows
          .map((o) => {
            const isOpen = o.kind === "OPEN" || o.is_open;
            const isRejected = o.kind === "REJECTED";
            const inTime = fmtTime(o.entry_ts || o.ts);
            const outTime = isOpen ? "Live" : o.exit_ts ? fmtTime(o.exit_ts) : "—";
            const timeCell = isRejected
              ? `<span>${esc(inTime)}</span>`
              : `<span>${esc(outTime)}</span><div class="sub-cell muted">In ${esc(inTime)}</div>`;

            const metaParts = [];
            if (o.lane) metaParts.push(LANE_SHORT[o.lane] || o.lane);
            if (o.setup_reason) metaParts.push(humanSetup(o.setup_reason));
            const setupSub = metaParts.length ? `<div class="sub-cell">${esc(metaParts.join(" · "))}</div>` : "";

            const fillCell = isRejected
              ? `<span class="muted">—</span>`
              : `<span>₹${fmtNum(o.entry_fill, 2)} → ₹${fmtNum(o.exit_fill, 2)}</span>`;

            const grossVal = o.gross_pnl_inr != null ? Number(o.gross_pnl_inr) : null;
            const grossCell = grossVal != null
              ? `<span class="${pnlCls(grossVal)}">${fmtInr(grossVal, true)}</span>`
              : `<span class="muted">—</span>`;

            const pnlCell =
              o.net_pnl_inr != null
                ? `<strong class="${pnlCls(o.net_pnl_inr)}">${fmtInr(o.net_pnl_inr, true)}</strong>`
                : `<span class="muted">—</span>`;

            const oneR = Number(o.position_1r_inr || 0) > 0
              ? Number(o.position_1r_inr)
              : Number(o.initial_opt_risk_pts || 0) * Number(o.lots || 0) * Number(o.lot_size || 0);
            const r1Sub = oneR > 0 ? `<div class="sub-cell muted">1R ${fmtInr(oneR)}</div>` : "";
            const rCell =
              o.net_r != null
                ? `<span class="${pnlCls(o.net_r)}">${fmtNum(o.net_r, 2)}R</span>${r1Sub}`
                : r1Sub || `<span class="muted">—</span>`;

            const mfeR = o.mfe_r != null ? Number(o.mfe_r) : null;
            const maeR = o.mae_r != null ? Number(o.mae_r) : null;
            const mfeInr = mfeR != null && oneR > 0 ? Math.round(mfeR * oneR) : null;
            const maeInr = maeR != null && oneR > 0 ? Math.round(maeR * oneR) : null;
            const peakCell =
              mfeR != null
                ? `<span class="${pnlCls(mfeR)}">+${fmtNum(mfeR, 2)}R${mfeInr != null ? ` (${fmtInr(mfeInr, true)})` : ""}</span><div class="sub-cell muted">Low ${fmtNum(maeR, 2)}R${maeInr != null ? ` (${fmtInr(maeInr, true)})` : ""}</div>`
                : `<span class="muted">—</span>`;

            let givebackCell = `<span class="muted">—</span>`;
            let captureCell = `<span class="muted">—</span>`;
            if (!isOpen && !isRejected && mfeR != null && mfeR > 0.05 && o.net_r != null) {
              const gbR = o.giveback_net_r != null ? Number(o.giveback_net_r) : Math.max(0, mfeR - Number(o.net_r));
              const gbInr = o.giveback_net_inr != null ? Math.round(Number(o.giveback_net_inr)) : (oneR > 0 ? Math.max(0, Math.round(mfeR * oneR - Number(o.net_pnl_inr || 0))) : null);
              if (gbR > 0.01) {
                givebackCell = `<span class="warn">-${fmtNum(gbR, 2)}R</span>${gbInr != null ? `<div class="sub-cell muted">${fmtInr(gbInr)}</div>` : ""}`;
              } else {
                givebackCell = `<span class="pos">0.00R</span><div class="sub-cell muted">At peak</div>`;
              }
              const capPct = Math.round(Math.max(0, Math.min(100, (Number(o.net_r) / mfeR) * 100)));
              const capCls = capPct >= 60 ? "pos" : capPct >= 30 ? "warn" : "neg";
              captureCell = `<span class="${capCls}">${capPct}%</span>`;
            }

            const exitCell = isOpen
              ? `<span class="pill pill-blue">Open</span>${o.bars_held != null ? `<div class="sub-cell">${o.bars_held} bars</div>` : ""}`
              : o.exit_reason
              ? `<span class="pill ${Number(o.net_pnl_inr) >= 0 ? "pill-green" : "pill-red"}" title="${esc(o.exit_reason)}">${esc(humanExit(o.exit_reason))}</span>${o.bars_held != null ? `<div class="sub-cell">${o.bars_held} bars</div>` : ""}`
              : `<span class="pill pill-red">${esc(o.state || "REJECTED")}</span>`;

            const rowAttr = o.trade_id && !isOpen ? ` class="clickable" data-order-tid="${esc(o.trade_id)}"` : "";
            return `
            <tr${rowAttr}>
              <td>${timeCell}</td>
              <td><strong>${esc(o.trading_symbol || o.symbol)}</strong>${setupSub}</td>
              <td class="num">${o.lots || 0}L</td>
              <td class="num">${fillCell}</td>
              <td class="num">${grossCell}</td>
              <td class="num muted">${o.charges_inr > 0 ? fmtInr(o.charges_inr) : "—"}</td>
              <td class="num">${pnlCell}</td>
              <td class="num">${rCell}</td>
              <td class="num">${peakCell}</td>
              <td class="num">${givebackCell}</td>
              <td class="num">${captureCell}</td>
              <td>${exitCell}</td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="12" class="empty-cell">No matching trades logged today.</td></tr>`;

    if (setHtmlIfChanged($("ordersBody"), ordersHtml)) {
      document.querySelectorAll("[data-order-tid]").forEach((tr) => {
        tr.addEventListener("click", () => openTradeDrawer(tr.dataset.orderTid));
      });
    }
  }

  async function loadOrders() {
    try {
      const rows = await apiJson("/api/orders");
      lastOrdersCache = rows || [];
      if (state && Array.isArray(state.open_positions)) {
        syncOpenOrdersFromState(state.open_positions);
      } else {
        renderOrders();
      }
    } catch (err) { console.warn('Dashboard non-fatal error:', err); }
  }

  document.querySelectorAll("#orderLaneFilter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#orderLaneFilter .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeOrderLane = btn.dataset.olane;
      renderOrders();
    });
  });

  document.querySelectorAll("#orderTapeFilter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#orderTapeFilter .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeOrderFilter = btn.dataset.ofilt;
      renderOrders();
    });
  });

  // =========================================================================
  // TAB 2: TRADES (ZERO-FRICTION COMMAND FILTER BAR, INSTANT SLICING, SORTING)
  // =========================================================================
  function resolvedDateBounds() {
    if (tradeFilters.range === "TODAY") {
      const d = isoDateOffset(0);
      return { from: d, to: d };
    }
    if (tradeFilters.range === "YESTERDAY") {
      const d = isoDateOffset(1);
      return { from: d, to: d };
    }
    if (tradeFilters.range === "THIS_WEEK") {
      const d = new Date();
      const day = d.getDay();
      const diff = day === 0 ? 6 : day - 1;
      return { from: isoDateOffset(diff), to: isoDateOffset(0) };
    }
    if (tradeFilters.range === "THIS_MONTH") {
      const today = isoDateOffset(0);
      return { from: `${today.slice(0, 7)}-01`, to: today };
    }
    if (tradeFilters.range === "7D") {
      return { from: isoDateOffset(6), to: isoDateOffset(0) };
    }
    if (tradeFilters.range === "30D") {
      return { from: isoDateOffset(29), to: isoDateOffset(0) };
    }
    if (tradeFilters.range === "CUSTOM") {
      return { from: tradeFilters.from, to: tradeFilters.to };
    }
    return { from: "", to: "" };
  }

  const MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  function periodKeyForDate(isoDate, gran) {
    if (!isoDate || isoDate.length < 10) return "Unknown";
    if (gran === "MONTHLY") return isoDate.slice(0, 7);
    if (gran === "WEEKLY") {
      const parts = isoDate.split("-").map(Number);
      const d = new Date(parts[0], parts[1] - 1, parts[2]);
      const day = d.getDay();
      const diff = day === 0 ? 6 : day - 1;
      d.setDate(d.getDate() - diff);
      const y = d.getFullYear();
      const m = String(d.getMonth() + 1).padStart(2, "0");
      const dd = String(d.getDate()).padStart(2, "0");
      return `${y}-${m}-${dd}`;
    }
    return isoDate;
  }

  function periodLabelForKey(key, gran) {
    if (!key || key === "Unknown") return "Unknown";
    if (gran === "MONTHLY") {
      const [y, m] = key.split("-");
      const mName = MONTH_NAMES[Math.max(0, Number(m) - 1)] || m;
      return `${mName} ${y}`;
    }
    if (gran === "WEEKLY") {
      const [, m, d] = key.split("-");
      const mName = MONTH_NAMES[Math.max(0, Number(m) - 1)] || m;
      return `Week of ${Number(d)} ${mName}`;
    }
    return key;
  }

  function calcGivebackInr(trades) {
    let gb = 0;
    for (const t of trades) {
      if (t.giveback_net_inr != null) {
        gb += Math.max(0, Number(t.giveback_net_inr || 0));
      } else {
        const mfeR = Number(t.mfe_r || 0);
        const riskPts = Number(t.initial_opt_risk_pts || 0);
        const qty = Number(t.lots || 0) * Number(t.lot_size || 0);
        if (mfeR > 0.05 && riskPts > 0 && qty > 0) {
          gb += Math.max(0, mfeR * riskPts * qty - Number(t.net_pnl_inr || 0));
        }
      }
    }
    return gb;
  }

  function updateCsvExportHref() {
    const p = new URLSearchParams();
    const { from, to } = resolvedDateBounds();
    if (from) p.set("date_from", from);
    if (to) p.set("date_to", to);
    if (tradeFilters.version && tradeFilters.version !== "ALL") p.set("version", tradeFilters.version);
    if (tradeFilters.lane && tradeFilters.lane !== "ALL") p.set("lane", tradeFilters.lane);
    if (tradeFilters.qview === "WIN") p.set("outcome", "WIN");
    if (tradeFilters.qview === "LOSS") p.set("outcome", "LOSS");
    const qs = p.toString();
    $("btnExportCsv").href = `/api/trades.csv${qs ? `?${qs}` : ""}`;
  }

  function tradeGivebackInfo(t) {
    const mfeR = Number(t.mfe_r ?? 0);
    const netR = Number(t.net_r ?? 0);
    const oneR = Number(t.initial_opt_risk_pts || 0) * Number(t.lots || 0) * Number(t.lot_size || 0);
    if (!(mfeR > 0.05)) return { gbR: 0, gbInr: 0, capPct: null };
    const gbR = t.giveback_net_r != null ? Number(t.giveback_net_r) : Math.max(0, mfeR - netR);
    const gbInr = t.giveback_net_inr != null ? Math.round(Number(t.giveback_net_inr)) : (oneR > 0 ? Math.max(0, Math.round(mfeR * oneR - Number(t.net_pnl_inr || 0))) : 0);
    const capPct = Math.round(Math.max(0, Math.min(100, (netR / mfeR) * 100)));
    return { gbR, gbInr, capPct };
  }

  function matchesQuickView(t, qv) {
    if (!qv) return true;
    const net = Number(t.net_pnl_inr || 0);
    const nr = Number(t.net_r || 0);
    const mfe = Number(t.mfe_r || 0);
    const er = String(t.exit_reason || "").toUpperCase();
    const stg = String(t.exit_stage || "").toUpperCase();
    if (qv === "WIN") return net > 0;
    if (qv === "LOSS") return net <= 0;
    if (qv === "TARGET") return er === "EXIT_RUNG3_TARGET" || er === "EXIT_PROFIT_TARGET";
    if (qv === "NET_1R") return nr >= 1.0;
    if (qv === "NET_2R") return nr >= 2.0;
    if (qv === "MFE_1R") return mfe >= 1.0;
    if (qv === "OPT_SL") return er === "EXIT_OPT_SL";
    if (qv === "UND_SL") return er === "EXIT_UNDERLYING_SL";
    if (qv === "TIME_DEAD") return er === "EXIT_STALL_TIME" || er === "EXIT_DEAD_TRADE";
    if (qv === "GIVEBACK_05") return mfe >= 0.5 && (mfe - nr) >= 0.5;
    if (qv === "GREEN_TO_RED") return mfe >= 0.5 && net <= 0;
    if (qv === "GREEN_SHIELD") return er === "EXIT_RUNG03_FLOOR" || er === "EXIT_RUNG05_FLOOR" || er === "EXIT_RUNG1_FLOOR" || er === "EXIT_RUNG15_FLOOR" || er === "EXIT_RUNG2_FLOOR" || er === "EXIT_RUNG25_FLOOR" || er === "EXIT_RUNG275_FLOOR" || er === "EXIT_OFI_SHIELD" || er === "EXIT_GREEN_SHIELD";
    if (qv === "V4") return String(t.strategy_version || "").startsWith("v4");
    return true;
  }

  const QVIEW_LABELS = {
    WIN: "Winners",
    LOSS: "Losers",
    TARGET: "Target Hit",
    NET_1R: "1R+ Net",
    NET_2R: "2R+ Net",
    MFE_1R: "MFE 1R+",
    OPT_SL: "Option SL",
    UND_SL: "Underlying SL",
    TIME_DEAD: "Time / Dead",
    GIVEBACK_05: "Giveback ≥0.5R",
    GREEN_TO_RED: "Green → Red",
    GREEN_SHIELD: "Profit Floor",
    V4: "Current Clean",
  };

  function filterTradesList(trades, opts = {}) {
    const { from, to } = resolvedDateBounds();
    const q = (tradeFilters.query || "").trim().toLowerCase();
    return trades.filter((t) => {
      const d = String(t.exit_ts || "").slice(0, 10);
      if (from && d < from) return false;
      if (to && d > to) return false;
      if (!opts.ignoreLedgerKey && tradeFilters.ledgerKey) {
        if (periodKeyForDate(d, ledgerGranularity) !== tradeFilters.ledgerKey) return false;
      }
      if (!opts.ignoreLane && tradeFilters.lane !== "ALL" && t.lane !== tradeFilters.lane) return false;
      if (!opts.ignoreSymbol && tradeFilters.symbol) {
        if (String(t.symbol || "").toUpperCase() !== tradeFilters.symbol) return false;
      }
      if (tradeFilters.version !== "ALL" && (t.strategy_version || "legacy") !== tradeFilters.version) return false;
      if (!opts.ignoreQview && tradeFilters.qview && !matchesQuickView(t, tradeFilters.qview)) return false;
      if (q) {
        const hay = `${t.trading_symbol || ""} ${t.symbol || ""} ${LANE_LABELS[t.lane] || ""} ${humanSetup(t.setup_reason)} ${humanExit(t.exit_reason)} ${t.setup_reason || ""} ${t.exit_reason || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function syncTradeFilterUI() {
    document.querySelectorAll("#tradeRangePills .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.range === tradeFilters.range);
    });
    $("customDateDrawer").classList.toggle("hidden", tradeFilters.range !== "CUSTOM");
    $("fltFrom").value = tradeFilters.from;
    $("fltTo").value = tradeFilters.to;

    document.querySelectorAll("#ledgerGranularityTabs .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.gran === ledgerGranularity);
    });

    document.querySelectorAll("#tradeQuickViews .chip-btn, #tradeDiagnosticViews .chip-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.qview === tradeFilters.qview);
    });
    document.querySelectorAll("#tradeLanePills .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.lane === tradeFilters.lane);
    });

    document.querySelectorAll("#tradesTable th.sortable").forEach((th) => {
      th.classList.remove("sort-asc", "sort-desc");
      if (th.dataset.sort === tradeFilters.sortKey) {
        th.classList.add(tradeFilters.sortDir === "asc" ? "sort-asc" : "sort-desc");
      }
    });
  }

  function renderFacetCounts() {
    // Live lane counts over the active Period / Symbol / Ledger scope
    const laneScope = filterTradesList(allTradesCache, { ignoreLane: true, ignoreQview: true });
    const counts = { ALL: laneScope.length, MCX_CRUDE: 0, MCX_NATGAS: 0, NSE_STOCKS: 0 };
    laneScope.forEach((t) => {
      if (counts[t.lane] != null) counts[t.lane] += 1;
    });
    const labels = { ALL: "All", MCX_CRUDE: "Crude", MCX_NATGAS: "NatGas", NSE_STOCKS: "NSE" };
    document.querySelectorAll("#tradeLanePills .seg-btn").forEach((b) => {
      const k = b.dataset.lane;
      b.innerHTML = `${labels[k]}<span class="seg-count">${counts[k] ?? 0}</span>`;
    });

    // Live quant quick-view counts over the active Period + Lane + Symbol scope
    const qvScope = filterTradesList(allTradesCache, { ignoreQview: true });
    document.querySelectorAll("#tradeQuickViews .chip-btn, #tradeDiagnosticViews .chip-btn").forEach((b) => {
      const qv = b.dataset.qview;
      let cnt = 0;
      for (const t of qvScope) {
        if (matchesQuickView(t, qv)) cnt += 1;
      }
      b.innerHTML = `${esc(QVIEW_LABELS[qv] || qv)}<span class="chip-count">${cnt}</span>`;
    });
  }

  function renderActiveFilterChips(matchCount) {
    const chips = [];
    if (tradeFilters.range !== "ALL") {
      const rangeNames = { TODAY: "Today", YESTERDAY: "Yesterday", THIS_WEEK: "This Week", THIS_MONTH: "This Month", "7D": "7D", "30D": "30D" };
      const rLbl =
        tradeFilters.range === "CUSTOM"
          ? `${tradeFilters.from || "…"} → ${tradeFilters.to || "…"}`
          : rangeNames[tradeFilters.range] || tradeFilters.range;
      chips.push({ key: "range", label: `Period: ${rLbl}` });
    }
    if (tradeFilters.ledgerKey) {
      chips.push({ key: "ledgerKey", label: `Ledger: ${periodLabelForKey(tradeFilters.ledgerKey, ledgerGranularity)}` });
    }
    if (tradeFilters.lane !== "ALL") {
      chips.push({ key: "lane", label: `Lane: ${LANE_SHORT[tradeFilters.lane] || tradeFilters.lane}` });
    }
    if (tradeFilters.symbol) {
      chips.push({ key: "symbol", label: `Instrument: ${tradeFilters.symbol}` });
    }
    if (tradeFilters.version !== "ALL") {
      chips.push({ key: "version", label: `Version: ${tradeFilters.version}` });
    }
    if (tradeFilters.qview) {
      chips.push({ key: "qview", label: `View: ${QVIEW_LABELS[tradeFilters.qview] || tradeFilters.qview}` });
    }
    if (tradeFilters.query.trim()) {
      chips.push({ key: "query", label: `Search: "${tradeFilters.query.trim()}"` });
    }

    const bar = $("activeFilterBar");
    if (!chips.length) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    $("filterMatchSummary").textContent = `Showing ${matchCount} of ${allTradesCache.length} trades`;
    $("activeFilterChips").innerHTML = chips
      .map(
        (c) =>
          `<span class="active-chip">${esc(c.label)}<button class="active-chip-x" data-clear-chip="${esc(c.key)}" title="Remove filter">×</button></span>`
      )
      .join("");
    document.querySelectorAll("[data-clear-chip]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const k = btn.dataset.clearChip;
        if (k === "range") {
          tradeFilters.range = "ALL";
          tradeFilters.from = "";
          tradeFilters.to = "";
        } else if (k === "ledgerKey") tradeFilters.ledgerKey = "";
        else if (k === "lane") tradeFilters.lane = "ALL";
        else if (k === "symbol") tradeFilters.symbol = "";
        else if (k === "version") tradeFilters.version = "ALL";
        else if (k === "qview") tradeFilters.qview = "";
        else if (k === "query") tradeFilters.query = "";
        syncTradeFilterUI();
        renderFilteredTrades();
      });
    });
  }

  function renderJournalAccountingFromTrades(trades, periodTrades) {
    let gross = 0;
    let charges = 0;
    let net = 0;
    let wins = 0;
    let grossWins = 0;
    let winGross = 0;
    let grossLosses = 0;
    let sumR = 0;

    const chrono = [...trades].sort((a, b) => String(a.exit_ts || "").localeCompare(String(b.exit_ts || "")));
    let runNet = 0;
    let peakNet = 0;
    let maxDd = 0;

    for (const t of chrono) {
      const g = Number(t.gross_pnl_inr || 0);
      const ch = Number(t.charges_inr || 0);
      const n = Number(t.net_pnl_inr || 0);
      const r = Number(t.net_r || 0);
      gross += g;
      charges += ch;
      net += n;
      sumR += r;
      if (n > 0) {
        wins += 1;
        grossWins += n;
        winGross += g > 0 ? g : n + ch;
      } else {
        grossLosses += Math.abs(n);
      }
      runNet += n;
      if (runNet > peakNet) peakNet = runNet;
      const ddNow = runNet - peakNet;
      if (ddNow < maxDd) maxDd = ddNow;
    }

    const nCount = trades.length;
    const wr = nCount ? (wins / nCount) * 100 : 0;
    const expR = nCount ? sumR / nCount : 0;
    const pf = grossLosses > 0 ? grossWins / grossLosses : grossWins > 0 ? 99 : 0;
    const avgFee = nCount ? charges / nCount : 0;
    const feeDrag = winGross > 0 ? (charges / winGross) * 100 : 0;
    const feeDragSub = winGross > 0 ? `${fmtNum(feeDrag, 1)}% fee drag` : charges > 0 ? "— (0W)" : "0.0% fee drag";

    $("journalSummaryGrid").innerHTML = [
      ["Gross P&L", fmtInr(gross, true), `${nCount} filtered trades before charges`, pnlCls(gross), gross >= 0 ? "accent-blue" : "accent-red"],
      ["Statutory Charges", fmtInr(charges), `Avg ${fmtInr(avgFee)} / trade · ${feeDragSub}`, "warn", "accent-amber"],
      ["Net P&L", fmtInr(net, true), `Win ${fmtNum(wr, 1)}% · Exp ${fmtNum(expR, 2)}R`, pnlCls(net), net >= 0 ? "accent-green" : "accent-red"],
      ["Max Drawdown", fmtInr(maxDd), `Peak-to-trough · Profit Factor ${fmtNum(pf, 2)}`, maxDd < 0 ? "neg" : "muted", maxDd < 0 ? "accent-red" : ""],
    ]
      .map(
        ([lbl, val, sub, cls, acc]) => `
        <div class="card kpi-card ${acc}">
          <div class="kpi-label">${lbl}</div>
          <div class="kpi-value ${cls}">${val}</div>
          <div class="kpi-sub">${sub}</div>
        </div>`
      )
      .join("");

    // Daily / Weekly / Monthly grouped ledger (uses periodTrades so clicking a row keeps peers visible)
    const periodChrono = [...(periodTrades || trades)].sort((a, b) => String(a.exit_ts || "").localeCompare(String(b.exit_ts || "")));
    const byPeriod = new Map();
    for (const t of periodChrono) {
      const d = String(t.exit_ts || "").slice(0, 10) || "Unknown";
      const key = periodKeyForDate(d, ledgerGranularity);
      if (!byPeriod.has(key)) {
        byPeriod.set(key, { key, trades: 0, wins: 0, losses: 0, gross: 0, charges: 0, net: 0, sumR: 0, grossWins: 0, winGross: 0, grossLosses: 0 });
      }
      const row = byPeriod.get(key);
      const g = Number(t.gross_pnl_inr || 0);
      const ch = Number(t.charges_inr || 0);
      const n = Number(t.net_pnl_inr || 0);
      row.trades += 1;
      row.sumR += Number(t.net_r || 0);
      if (n > 0) {
        row.wins += 1;
        row.grossWins += n;
        row.winGross += g > 0 ? g : n + ch;
      } else {
        row.losses += 1;
        row.grossLosses += Math.abs(n);
      }
      row.gross += g;
      row.charges += ch;
      row.net += n;
    }

    let dRun = 0;
    let dPeak = 0;
    const rows = [];
    for (const r of byPeriod.values()) {
      dRun += r.net;
      if (dRun > dPeak) dPeak = dRun;
      const expR = r.trades ? r.sumR / r.trades : 0;
      const pf = r.grossLosses > 0 ? r.grossWins / r.grossLosses : r.grossWins > 0 ? 99 : 0;
      const feeDrag = r.winGross > 0 ? (r.charges / r.winGross) * 100 : 0;
      rows.push({ ...r, runNet: dRun, dd: dRun - dPeak, wr: r.trades ? (r.wins / r.trades) * 100 : 0, expR, pf, feeDrag });
    }
    rows.reverse();
    ledgerPeriodKeysCache = rows.map((r) => r.key);

    const colLbl = ledgerGranularity === "MONTHLY" ? "Month" : ledgerGranularity === "WEEKLY" ? "Week" : "Date";
    const unitLbl = ledgerGranularity === "MONTHLY" ? "months" : ledgerGranularity === "WEEKLY" ? "weeks" : "sessions";
    const allLbl = ledgerGranularity === "MONTHLY" ? "All Months" : ledgerGranularity === "WEEKLY" ? "All Weeks" : "All Sessions";
    const headTh = document.querySelector("#sessionEquityHead th:first-child");
    if (headTh) headTh.textContent = colLbl;

    // Sync compact Period Navigator (< [Select] >)
    const sel = $("ledgerPeriodSelect");
    const prevBtn = $("btnLedgerPrev");
    const nextBtn = $("btnLedgerNext");
    if (sel) {
      const curKey = ledgerPeriodKeysCache.includes(tradeFilters.ledgerKey) ? tradeFilters.ledgerKey : "";
      sel.innerHTML =
        `<option value="">${esc(allLbl)} (${rows.length})</option>` +
        rows
          .map((r) => `<option value="${esc(r.key)}">${esc(periodLabelForKey(r.key, ledgerGranularity))} (${r.trades})</option>`)
          .join("");
      sel.value = curKey;
      const curIdx = curKey ? ledgerPeriodKeysCache.indexOf(curKey) : -1;
      if (prevBtn) prevBtn.disabled = !rows.length || (curIdx >= 0 && curIdx >= rows.length - 1);
      if (nextBtn) nextBtn.disabled = !rows.length || curIdx <= 0;
    }

    $("sessionDaysPill").textContent = `${rows.length} ${unitLbl}`;
    $("sessionEquityBody").innerHTML = rows.length
      ? rows
          .map((r) => {
            const active = tradeFilters.ledgerKey === r.key;
            const pfTxt = r.pf >= 99 ? "∞" : fmtNum(r.pf, 2);
            const pfCls = r.pf >= 1.35 ? "pos" : r.pf >= 1.0 ? "warn" : "neg";
            const fdCls = r.feeDrag >= 25 ? "neg" : r.feeDrag >= 15 ? "warn" : "muted";
            return `
          <tr class="clickable ${active ? "ledger-row-active" : ""}" data-ledger-key="${esc(r.key)}" title="Click to filter trades & 10 instrument cards to this period">
            <td><strong>${esc(periodLabelForKey(r.key, ledgerGranularity))}</strong></td>
            <td class="num">${r.trades}</td>
            <td class="num"><span class="pos">${r.wins}W</span> / <span class="neg">${r.losses}L</span></td>
            <td class="num">${fmtNum(r.wr, 1)}%</td>
            <td class="num ${pnlCls(r.expR)}">${r.expR > 0 ? "+" : ""}${fmtNum(r.expR, 2)}R</td>
            <td class="num ${pfCls}">${pfTxt}</td>
            <td class="num ${pnlCls(r.gross)}">${fmtInr(r.gross, true)}</td>
            <td class="num muted">${fmtInr(r.charges)}</td>
            <td class="num ${fdCls}">${r.winGross > 0 ? `${fmtNum(r.feeDrag, 1)}%` : r.charges > 0 ? "— (0W)" : "—"}</td>
            <td class="num ${pnlCls(r.net)}"><strong>${fmtInr(r.net, true)}</strong></td>
            <td class="num ${pnlCls(r.runNet)}">${fmtInr(r.runNet, true)}</td>
            <td class="num ${r.dd < 0 ? "neg" : "muted"}">${fmtInr(r.dd)}</td>
          </tr>`;
          })
          .join("")
      : `<tr><td colspan="12" class="empty-cell">No closed ${unitLbl} match these filters.</td></tr>`;

    document.querySelectorAll("[data-ledger-key]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const k = tr.dataset.ledgerKey;
        tradeFilters.ledgerKey = tradeFilters.ledgerKey === k ? "" : k;
        syncTradeFilterUI();
        renderFilteredTrades();
      });
    });
  }

  function renderInstrumentCards(tradesForCards) {
    const bySym = new Map();
    for (const t of tradesForCards) {
      const sym = String(t.symbol || "").toUpperCase();
      if (!bySym.has(sym)) bySym.set(sym, []);
      bySym.get(sym).push(t);
    }

    let activeCount = 0;
    const html = INSTRUMENTS.map((inst) => {
      const list = bySym.get(inst.sym) || [];
      const n = list.length;
      if (n > 0) activeCount += 1;
      let net = 0;
      let wins = 0;
      let losses = 0;
      let sumR = 0;
      let charges = 0;
      let winGross = 0;
      let grossPnl = 0;
      let capSum = 0;
      let capCnt = 0;
      for (const t of list) {
        const v = Number(t.net_pnl_inr || 0);
        const nr = Number(t.net_r || 0);
        const mfeR = Number(t.mfe_r || 0);
        const chg = Number(t.charges_inr || 0);
        const g = t.gross_pnl_inr != null ? Number(t.gross_pnl_inr) : v + chg;
        net += v;
        grossPnl += g;
        sumR += nr;
        charges += chg;
        if (v > 0) {
          wins += 1;
          winGross += g > 0 ? g : v + chg;
        } else {
          losses += 1;
        }
        if (mfeR > 0.05) {
          capSum += Math.max(0, Math.min(100, (nr / mfeR) * 100));
          capCnt += 1;
        }
      }
      const wr = n ? (wins / n) * 100 : 0;
      const expR = n ? sumR / n : 0;
      const avgCap = capCnt > 0 ? capSum / capCnt : null;
      const feeDrag = winGross > 0 ? (charges / winGross) * 100 : 0;
      const giveback = calcGivebackInr(list);
      const isSelected = tradeFilters.symbol === inst.sym;
      const accCls = n === 0 ? "" : net > 0 ? "accent-green" : net < 0 ? "accent-red" : "";
      const tagCls = inst.tag === "MCX" ? "pill-blue" : "pill-muted";

      const leakPills = [];
      if (n > 0 && charges > 0 && ((winGross > 0 && feeDrag > 35) || (grossPnl > 0 && net <= 0))) {
        leakPills.push(`<span class="pill pill-amber">Fee Drag</span>`);
      }
      if (n >= 3 && avgCap != null && avgCap < 35) {
        leakPills.push(`<span class="pill pill-red">Low Cap</span>`);
      }
      if (n >= 3) {
        const chrono = [...list].sort((a, b) => String(a.exit_ts || a.entry_ts || "").localeCompare(String(b.exit_ts || b.entry_ts || "")));
        const last3 = chrono.slice(-3);
        if (last3.every((t) => Number(t.net_pnl_inr || 0) < 0)) {
          leakPills.push(`<span class="pill pill-red">3L Cold</span>`);
        }
      }
      const leakPillsHtml = leakPills.length ? `<div class="inst-leak-pills">${leakPills.join("")}</div>` : "";

      const expHtml = n
        ? `<span class="${pnlCls(expR)}">${expR > 0 ? "+" : ""}${fmtNum(expR, 2)}R</span>`
        : "—";
      const chgCls = charges > 0 ? (feeDrag >= 15 ? "neg" : "warn") : "muted";
      const chgHtml = charges > 0
        ? `${fmtInr(charges)}${winGross > 0 ? ` · ${fmtNum(feeDrag, 1)}%` : " · 0W"}`
        : "₹0";

      return `
        <div class="inst-card ${accCls} ${isSelected ? "inst-card-active" : ""} ${n === 0 ? "inst-card-empty" : ""}" data-inst-sym="${esc(inst.sym)}" title="Click to filter trades for ${esc(inst.sym)}">
          <div class="inst-card-top">
            <div>
              <div class="inst-sym">${esc(inst.sym)}</div>
              <div class="inst-label">${esc(inst.label)}</div>
            </div>
            <span class="pill ${tagCls}">${esc(inst.tag)}</span>
          </div>
          <div class="inst-pnl ${n ? pnlCls(net) : "muted"}">${n ? fmtInr(net, true) : "₹0"}</div>
          ${leakPillsHtml}
          <div class="inst-meta">
            <div class="inst-meta-item">
              <span>Win / Loss</span>
              <strong>${n ? `<span class="pos">${wins}W</span> / <span class="neg">${losses}L</span> · ${fmtNum(wr, 0)}%` : "0W / 0L · —"}</strong>
            </div>
            <div class="inst-meta-item">
              <span>Giveback</span>
              <strong class="${giveback > 0 ? "warn" : "muted"}">${giveback > 0 ? fmtInr(giveback) : "₹0"}</strong>
            </div>
            <div class="inst-meta-item">
              <span>Expectancy</span>
              <strong class="${n ? "" : "muted"}">${expHtml}</strong>
            </div>
            <div class="inst-meta-item">
              <span>Charges</span>
              <strong class="${chgCls}">${chgHtml}</strong>
            </div>
          </div>
          <div class="inst-foot">${n === 1 ? "1 trade" : `${n} trades`}</div>
        </div>`;
    }).join("");

    $("instrumentCardsPill").textContent = `${INSTRUMENTS.length} instruments · ${activeCount} traded`;
    $("instrumentCardsGrid").innerHTML = html;

    document.querySelectorAll("[data-inst-sym]").forEach((el) => {
      el.addEventListener("click", () => {
        const sym = el.dataset.instSym;
        tradeFilters.symbol = tradeFilters.symbol === sym ? "" : sym;
        syncTradeFilterUI();
        renderFilteredTrades();
      });
    });
  }

  function renderFilteredTrades() {
    updateCsvExportHref();
    renderFacetCounts();
    const filtered = filterTradesList(allTradesCache);
    const periodScopeTrades = filterTradesList(allTradesCache, { ignoreLedgerKey: true });
    const symbolScopeTrades = filterTradesList(allTradesCache, { ignoreSymbol: true });

    renderActiveFilterChips(filtered.length);
    renderJournalAccountingFromTrades(filtered, periodScopeTrades);
    renderInstrumentCards(symbolScopeTrades);

    const k = tradeFilters.sortKey;
    const dir = tradeFilters.sortDir === "asc" ? 1 : -1;
    const sorted = [...filtered].sort((a, b) => {
      if (k === "exit_ts") return String(a.exit_ts || "").localeCompare(String(b.exit_ts || "")) * dir;
      if (k === "giveback_inr") return (tradeGivebackInfo(a).gbInr - tradeGivebackInfo(b).gbInr) * dir;
      if (k === "capture_pct") {
        const ca = tradeGivebackInfo(a).capPct;
        const cb = tradeGivebackInfo(b).capPct;
        return ((ca == null ? -1 : ca) - (cb == null ? -1 : cb)) * dir;
      }
      return (Number(a[k] || 0) - Number(b[k] || 0)) * dir;
    });

    $("journalCountPill").textContent = `${sorted.length} trades`;
    $("journalBody").innerHTML = sorted.length
      ? sorted
          .map((t) => {
            const oneR = Number(t.initial_opt_risk_pts || 0) * Number(t.lots || 0) * Number(t.lot_size || 0);
            const r1Sub = oneR > 0 ? `<div class="sub-cell muted">1R ${fmtInr(oneR)}</div>` : "";
            const mfeR = t.mfe_r != null ? Number(t.mfe_r) : null;
            const maeR = t.mae_r != null ? Number(t.mae_r) : null;
            const mfeInr = mfeR != null && oneR > 0 ? Math.round(mfeR * oneR) : null;
            const maeInr = maeR != null && oneR > 0 ? Math.round(maeR * oneR) : null;
            const peakCell =
              mfeR != null
                ? `<span class="${pnlCls(mfeR)}">+${fmtNum(mfeR, 2)}R${mfeInr != null ? ` (${fmtInr(mfeInr, true)})` : ""}</span><div class="sub-cell muted">Low ${fmtNum(maeR, 2)}R${maeInr != null ? ` (${fmtInr(maeInr, true)})` : ""}</div>`
                : `<span class="muted">—</span>`;

            let givebackCell = `<span class="muted">—</span>`;
            let captureCell = `<span class="muted">—</span>`;
            if (mfeR != null && mfeR > 0.05 && t.net_r != null) {
              const gbR = t.giveback_net_r != null ? Number(t.giveback_net_r) : Math.max(0, mfeR - Number(t.net_r));
              const gbInr = t.giveback_net_inr != null ? Math.round(Number(t.giveback_net_inr)) : (oneR > 0 ? Math.max(0, Math.round(mfeR * oneR - Number(t.net_pnl_inr || 0))) : null);
              if (gbR > 0.01) {
                givebackCell = `<span class="warn">-${fmtNum(gbR, 2)}R</span>${gbInr != null ? `<div class="sub-cell muted">${fmtInr(gbInr)}</div>` : ""}`;
              } else {
                givebackCell = `<span class="pos">0.00R</span><div class="sub-cell muted">At peak</div>`;
              }
              const capPct = Math.round(Math.max(0, Math.min(100, (Number(t.net_r) / mfeR) * 100)));
              const capCls = capPct >= 60 ? "pos" : capPct >= 30 ? "warn" : "neg";
              captureCell = `<span class="${capCls}">${capPct}%</span>`;
            }

            return `
        <tr class="clickable" data-trade-id="${esc(t.trade_id)}">
          <td>${esc((t.exit_ts || "").slice(0, 16).replace("T", " "))}</td>
          <td><strong>${esc(t.trading_symbol || t.symbol)}</strong></td>
          <td>${esc(LANE_SHORT[t.lane] || t.lane)}</td>
          <td><span class="pill pill-muted" title="${esc(t.setup_reason || "")}">${esc(humanSetup(t.setup_reason))}</span></td>
          <td><span class="pill ${Number(t.net_pnl_inr) >= 0 ? "pill-green" : "pill-red"}" title="${esc(t.exit_reason || "")}">${esc(humanExit(t.exit_reason))}</span>${t.bars_held != null ? `<div class="sub-cell muted">${t.bars_held} bars</div>` : ""}</td>
          <td class="num">₹${fmtNum(t.entry_fill, 2)} → ₹${fmtNum(t.exit_fill, 2)}</td>
          <td class="num muted">${fmtInr(t.charges_inr)}</td>
          <td class="num ${pnlCls(t.net_pnl_inr)}"><strong>${fmtInr(t.net_pnl_inr, true)}</strong></td>
          <td class="num ${pnlCls(t.net_r)}">${fmtNum(t.net_r, 2)}R${r1Sub}</td>
          <td class="num">${peakCell}</td>
          <td class="num">${givebackCell}</td>
          <td class="num">${captureCell}</td>
        </tr>`;
          })
          .join("")
      : `<tr><td colspan="12" class="empty-cell">No closed trades match these filters.</td></tr>`;

    document.querySelectorAll("[data-trade-id]").forEach((tr) => {
      tr.addEventListener("click", () => openTradeDrawer(tr.dataset.tradeId));
    });
  }

  function resetTradeFilters(render = true) {
    tradeFilters.range = "ALL";
    tradeFilters.from = "";
    tradeFilters.to = "";
    tradeFilters.lane = "ALL";
    tradeFilters.version = "ALL";
    tradeFilters.qview = "";
    tradeFilters.symbol = "";
    tradeFilters.ledgerKey = "";
    tradeFilters.query = "";
    syncTradeFilterUI();
    if (render) renderFilteredTrades();
  }

  document.querySelectorAll("#ledgerGranularityTabs .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      ledgerGranularity = b.dataset.gran;
      const scope = filterTradesList(allTradesCache, { ignoreLedgerKey: true });
      const keys = Array.from(new Set(scope.map((t) => periodKeyForDate(String(t.exit_ts || "").slice(0, 10) || "Unknown", ledgerGranularity)))).sort();
      tradeFilters.ledgerKey = keys.length ? keys[keys.length - 1] : "";
      syncTradeFilterUI();
      renderFilteredTrades();
    });
  });

  if ($("ledgerPeriodSelect")) {
    $("ledgerPeriodSelect").addEventListener("change", () => {
      tradeFilters.ledgerKey = $("ledgerPeriodSelect").value || "";
      syncTradeFilterUI();
      renderFilteredTrades();
    });
  }
  if ($("btnLedgerPrev")) {
    $("btnLedgerPrev").addEventListener("click", () => {
      if (!ledgerPeriodKeysCache.length) return;
      const idx = tradeFilters.ledgerKey ? ledgerPeriodKeysCache.indexOf(tradeFilters.ledgerKey) : -1;
      const nextIdx = idx < 0 ? 0 : Math.min(ledgerPeriodKeysCache.length - 1, idx + 1);
      tradeFilters.ledgerKey = ledgerPeriodKeysCache[nextIdx];
      syncTradeFilterUI();
      renderFilteredTrades();
    });
  }
  if ($("btnLedgerNext")) {
    $("btnLedgerNext").addEventListener("click", () => {
      if (!ledgerPeriodKeysCache.length) return;
      const idx = tradeFilters.ledgerKey ? ledgerPeriodKeysCache.indexOf(tradeFilters.ledgerKey) : -1;
      if (idx > 0) {
        tradeFilters.ledgerKey = ledgerPeriodKeysCache[idx - 1];
        syncTradeFilterUI();
        renderFilteredTrades();
      }
    });
  }

  async function loadJournal(force = false) {
    const curSync = state ? state.advisor_sync_key : null;
    if (!force && allTradesCache.length && (!curSync || lastTradesSyncKey === curSync)) {
      renderFacetCounts();
      syncTradeFilterUI();
      renderFilteredTrades();
      return;
    }
    try {
      const trades = await apiJson("/api/trades?limit=0");
      allTradesCache = trades || [];
      lastTradesSyncKey = (state && state.advisor_sync_key) || lastAdvisorSyncKey || curSync;
      renderFacetCounts();
      syncTradeFilterUI();
      renderFilteredTrades();
    } catch (err) {
      showToast(err.message);
    }
  }

  // Wire up zero-friction Trades command bar controls
  document.querySelectorAll("#tradeRangePills .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      tradeFilters.range = b.dataset.range;
      syncTradeFilterUI();
      renderFilteredTrades();
    });
  });
  $("fltFrom").addEventListener("change", () => {
    tradeFilters.from = $("fltFrom").value;
    tradeFilters.range = "CUSTOM";
    syncTradeFilterUI();
    renderFilteredTrades();
  });
  $("fltTo").addEventListener("change", () => {
    tradeFilters.to = $("fltTo").value;
    tradeFilters.range = "CUSTOM";
    syncTradeFilterUI();
    renderFilteredTrades();
  });
  $("btnCloseCustomDate").addEventListener("click", () => {
    $("customDateDrawer").classList.add("hidden");
  });

  document.querySelectorAll("#tradeQuickViews .chip-btn, #tradeDiagnosticViews .chip-btn").forEach((b) => {
    b.addEventListener("click", () => {
      const qv = b.dataset.qview;
      const next = tradeFilters.qview === qv ? "" : qv;
      tradeFilters.qview = next;
      if (next === "GIVEBACK_05" || next === "GREEN_TO_RED") {
        tradeFilters.sortKey = "giveback_inr";
        tradeFilters.sortDir = "desc";
      } else if (tradeFilters.sortKey === "giveback_inr") {
        tradeFilters.sortKey = "exit_ts";
        tradeFilters.sortDir = "desc";
      }
      if (next === "V4") tradeFilters.version = "ALL";
      syncTradeFilterUI();
      renderFilteredTrades();
    });
  });

  document.querySelectorAll("#tradeLanePills .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      tradeFilters.lane = b.dataset.lane;
      syncTradeFilterUI();
      renderFilteredTrades();
    });
  });

  $("btnResetJournal").addEventListener("click", () => resetTradeFilters(true));

  document.querySelectorAll("#tradesTable th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const key = th.dataset.sort;
      if (tradeFilters.sortKey === key) {
        tradeFilters.sortDir = tradeFilters.sortDir === "desc" ? "asc" : "desc";
      } else {
        tradeFilters.sortKey = key;
        tradeFilters.sortDir = "desc";
      }
      syncTradeFilterUI();
      renderFilteredTrades();
    });
  });

  async function openTradeDrawer(tradeId) {
    try {
      const data = await apiJson(`/api/trade/${encodeURIComponent(tradeId)}`);
      const t = data.trade;
      const vars = data.shadow_variants || {};
      $("drawerTitle").textContent = `${t.trading_symbol || t.symbol} (${t.side})`;
      $("drawerSub").textContent = `${LANE_LABELS[t.lane] || t.lane} · ${humanSetup(t.setup_reason)} · ${t.strategy_version || "—"}`;

      const vMeta = (cachedShadowPayload && cachedShadowPayload.exit_variant_meta) || {};
      const actualNet = Number(t.net_pnl_inr || 0);
      const varRows = Object.entries(vars)
        .map(([vid, v]) => {
          const isBase = vid === "V0_BASELINE";
          const lbl = (vMeta[vid] && vMeta[vid].label) || vid.replaceAll("_", " ");
          const reason = String(v.exit_reason || "");
          const isTracking = !isBase && reason === "TRACKING_POST_EXIT";
          const isCensored = !isBase && (reason === "MARK_AT_BASE_EXIT" || reason === "NO_TICK_TRAIL");
          const vNet = Number(v.net_pnl_inr || 0);
          const delta = vNet - actualNet;
          if (isTracking) {
            return `
        <tr>
          <td><strong>${esc(lbl)}</strong></td>
          <td><span class="pill pill-blue">Tracking Live…</span></td>
          <td class="num muted">—</td>
          <td class="num muted">—</td>
          <td class="num"><span class="pill pill-blue">Live</span></td>
        </tr>`;
          }
          if (isCensored) {
            return `
        <tr>
          <td><strong>${esc(lbl)}</strong></td>
          <td class="muted" title="Historical trade closed before this rule hit its stop or target (no post-exit ticks were recorded)">${esc(humanExit(reason))}</td>
          <td class="num muted">—</td>
          <td class="num muted">—</td>
          <td class="num muted">—</td>
        </tr>`;
          }
          const deltaHtml = isBase
            ? `<span class="pill pill-blue">Actual</span>`
            : `<strong class="${pnlCls(delta)}">${fmtInr(delta, true)}</strong>`;
          return `
        <tr>
          <td><strong>${esc(lbl)}</strong>${isBase ? ` <span class="pill pill-muted" style="margin-left:6px">Baseline</span>` : ""}</td>
          <td>${esc(humanExit(reason))}</td>
          <td class="num">₹${fmtNum(v.exit_price, 2)}</td>
          <td class="num ${pnlCls(vNet)}"><strong>${fmtInr(vNet, true)}</strong></td>
          <td class="num">${deltaHtml}</td>
        </tr>`;
        })
        .join("");

      const lotsVal = Number(t.lots || 0);
      const lotSzVal = Number(t.lot_size || 0);
      const riskPts = Number(t.initial_opt_risk_pts || 0);
      const riskRs = riskPts * lotsVal * lotSzVal;
      const mfeR = Number(t.mfe_r || 0);
      const netR = Number(t.net_r || 0);
      const capSub = mfeR > 0.05 ? ` · ${Math.round(Math.max(0, Math.min(100, (netR / mfeR) * 100)))}% cap` : "";
      const tagsHtml = Array.isArray(t.shadow_tags) && t.shadow_tags.length
        ? t.shadow_tags.map((tg) => `<span class="pill pill-muted">${esc(humanGate(String(tg).replace(/^GHOST:/, "")))}</span>`).join(" ")
        : "<span class=\"muted\">None</span>";

      $("drawerBody").innerHTML = `
        <div class="drawer-grid">
          <div class="drawer-stat"><span>Gross P&amp;L</span><strong class="${pnlCls(t.gross_pnl_inr)}">${fmtInr(t.gross_pnl_inr, true)}</strong></div>
          <div class="drawer-stat"><span>Statutory Charges</span><strong>${fmtInr(t.charges_inr)}</strong></div>
          <div class="drawer-stat"><span>Net P&amp;L</span><strong class="${pnlCls(t.net_pnl_inr)}">${fmtInr(t.net_pnl_inr, true)} (${fmtNum(t.net_r, 2)}R)</strong></div>
          <div class="drawer-stat"><span>Peak / Adverse</span><strong>+${fmtNum(t.mfe_r, 2)}R / ${fmtNum(t.mae_r, 2)}R${esc(capSub)}</strong></div>
          <div class="drawer-stat"><span>Entry to Exit</span><strong>₹${fmtNum(t.entry_fill, 2)} → ₹${fmtNum(t.exit_fill, 2)}</strong></div>
          <div class="drawer-stat"><span>Entry → Exit Time</span><strong>${esc(fmtTime(t.entry_ts))} → ${esc(fmtTime(t.exit_ts))}</strong></div>
          <div class="drawer-stat"><span>Position Size &amp; 1R Risk</span><strong>${lotsVal}L × ${lotSzVal} (${riskPts > 0 ? `₹${fmtNum(riskPts, 2)} / ${fmtInr(riskRs)}` : "—"})</strong></div>
          <div class="drawer-stat"><span>Exit &amp; Hold</span><strong>${esc(humanExit(t.exit_reason))} (${t.bars_held ?? 0} bars)</strong></div>
          <div class="drawer-stat"><span>Exit Stage</span><strong>${t.exit_stage ? esc(String(t.exit_stage).replaceAll("_", " ")) : "—"}</strong></div>
          <div class="drawer-stat"><span>Shadow Tags</span><div>${tagsHtml}</div></div>
        </div>
        <div>
          <h4 style="margin:0 0 10px;font-size:13px;font-weight:600;letter-spacing:-0.015em;color:var(--text)">Alternative Exit Replay on This Exact Trade</h4>
          <table class="data-table">
            <thead><tr><th>Exit Rule</th><th>Exit</th><th class="num">Exit Price</th><th class="num">Net P&amp;L</th><th class="num">vs. Actual</th></tr></thead>
            <tbody>${varRows || `<tr><td colspan="5" class="empty-cell">No replay trail recorded for this trade.</td></tr>`}</tbody>
          </table>
        </div>`;

      $("drawerBackdrop").classList.remove("hidden");
      $("tradeDrawer").classList.remove("hidden");
    } catch (err) {
      showToast(err.message);
    }
  }

  function closeDrawer() {
    $("drawerBackdrop").classList.add("hidden");
    $("tradeDrawer").classList.add("hidden");
  }
  $("btnCloseDrawer").addEventListener("click", closeDrawer);
  $("drawerBackdrop").addEventListener("click", closeDrawer);

  // =========================================================================
  // TAB 3: ANALYTICS (COLLAPSIBLE GO/NO-GO & INTERACTIVE EDGE EXPLORER)
  // =========================================================================
  let edgeLane = "ALL";
  let edgeScope = "ALL";
  let edgeExpandedKey = "";
  let gonogoVersionScope = "CURRENT";

  function getEdgeScopedTrades() {
    const d7 = isoDateOffset(6);
    const d30 = isoDateOffset(29);
    return (allTradesCache || []).filter((t) => {
      if (edgeLane !== "ALL" && t.lane !== edgeLane) return false;
      const dt = String(t.exit_ts || t.entry_ts || "").slice(0, 10);
      if (edgeScope === "7D" && dt < d7) return false;
      if (edgeScope === "30D" && dt < d30) return false;
      if (edgeScope === "V4" && !String(t.strategy_version || "").startsWith("v4")) return false;
      return true;
    });
  }

  function buildEdgeGroups(trades, dim) {
    if (dim === "by_stage") {
      const stageDefs = [
        { key: "RUNG_3", label: "Rung 3 · Hard Target", items: [] },
        { key: "RUNG_275", label: "Rung 2.75 · +2.10R Floor", items: [] },
        { key: "RUNG_25", label: "Rung 2.5 · +1.55R Floor", items: [] },
        { key: "RUNG_2", label: "Rung 2 · +1.00R Floor", items: [] },
        { key: "RUNG_15", label: "Rung 1.5 · +0.65R Floor", items: [] },
        { key: "RUNG_1", label: "Rung 1 · +0.35R Floor", items: [] },
        { key: "RUNG_05", label: "Rung 0.5 · -0.10R Shield", items: [] },
        { key: "RUNG_03", label: "Rung 0.3 · -0.30R Shield", items: [] },
        { key: "OPEN_RISK", label: "Stage 0 · Open Risk (SL / Time Cut)", items: [] },
      ];
      const byKey = new Map(stageDefs.map((d) => [d.key, d]));
      for (const t of trades) {
        const stg = String(t.exit_stage || "OPEN_RISK").toUpperCase();
        if (!byKey.has(stg)) {
          const extra = { key: stg, label: stg.replaceAll("_", " "), items: [] };
          stageDefs.push(extra);
          byKey.set(stg, extra);
        }
        byKey.get(stg).items.push(t);
      }
      return stageDefs.filter((s) => s.items.length > 0);
    }

    if (dim === "by_outcome") {
      const defs = [
        { key: "WIN_2R", label: "2R+ Winners (≥ +2.0R)", test: (r) => r >= 2.0, items: [] },
        { key: "WIN_1R", label: "1R–2R Winners (+1.0R to +2.0R)", test: (r) => r >= 1.0 && r < 2.0, items: [] },
        { key: "WIN_SUB1R", label: "Sub-1R Winners (0R to +1.0R)", test: (r) => r >= 0 && r < 1.0, items: [] },
        { key: "LOSS_SMALL", label: "Small Losses (-0.5R to 0R)", test: (r) => r >= -0.5 && r < 0, items: [] },
        { key: "LOSS_MID", label: "Mid Losses (-1.0R to -0.5R)", test: (r) => r >= -1.0 && r < -0.5, items: [] },
        { key: "LOSS_1R", label: "1R+ Full Losses (< -1.0R)", test: (r) => r < -1.0, items: [] },
      ];
      for (const t of trades) {
        const r = Number(t.net_r || 0);
        const b = defs.find((x) => x.test(r));
        if (b) b.items.push(t);
      }
      return defs;
    }

    if (dim === "by_session") {
      const sessOrder = [
        { key: "Morning (9:30–12:00)", label: "Morning (9:30–12:00)", items: [] },
        { key: "Midday (12:00–3:30)", label: "Midday (12:00–3:30)", items: [] },
        { key: "Evening (3:30–11:00)", label: "Evening (3:30–11:00)", items: [] },
      ];
      for (const t of trades) {
        const ts = String(t.entry_ts || "");
        if (ts.length >= 16) {
          const hhmm = parseInt(ts.slice(11, 13), 10) * 100 + parseInt(ts.slice(14, 16), 10);
          if (hhmm < 1200) sessOrder[0].items.push(t);
          else if (hhmm < 1530) sessOrder[1].items.push(t);
          else sessOrder[2].items.push(t);
        }
      }
      return sessOrder.filter((s) => s.items.length > 0);
    }

    const map = new Map();
    for (const t of trades) {
      let key = "";
      let label = "";
      if (dim === "by_setup") {
        key = String(t.setup_reason || "—");
        label = humanSetup(key);
      } else if (dim === "by_exit") {
        key = String(t.exit_reason || "—");
        label = humanExit(key);
      } else if (dim === "by_hour") {
        const ts = String(t.entry_ts || "");
        key = ts.length >= 13 ? `${ts.slice(11, 13)}:00` : "Unknown";
        label = key;
      }
      if (!map.has(key)) map.set(key, { key, label, items: [] });
      map.get(key).items.push(t);
    }

    const groups = Array.from(map.values());
    if (dim === "by_hour") {
      groups.sort((a, b) => a.key.localeCompare(b.key));
    } else {
      groups.sort((a, b) => b.items.length - a.items.length || a.label.localeCompare(b.label));
    }
    return groups;
  }

  function renderEdgeDrilldownHtml(items) {
    const sorted = [...items].sort((a, b) => String(b.exit_ts || b.entry_ts || "").localeCompare(String(a.exit_ts || a.entry_ts || "")));
    const rowsHtml = sorted
      .map((t) => {
        const dt = String(t.exit_ts || t.entry_ts || "").slice(0, 16).replace("T", " ");
        const oneR = Number(t.initial_opt_risk_pts || 0) * Number(t.lots || 0) * Number(t.lot_size || 0);
        const mfeR = Number(t.mfe_r || 0);
        const maeR = Number(t.mae_r || 0);
        const netR = Number(t.net_r || 0);
        const gbR = t.giveback_net_r != null ? Number(t.giveback_net_r) : (mfeR > 0.05 ? Math.max(0, mfeR - netR) : 0);
        const gbInr = t.giveback_net_inr != null ? Math.round(Number(t.giveback_net_inr)) : (mfeR > 0.05 && oneR > 0 ? Math.max(0, Math.round(mfeR * oneR - Number(t.net_pnl_inr || 0))) : 0);
        const gbCell =
          mfeR > 0.05
            ? gbR > 0.01
              ? `<span class="warn">-${fmtNum(gbR, 2)}R</span>${gbInr > 0 ? ` <span class="muted">(${fmtInr(gbInr)})</span>` : ""}`
              : `<span class="pos">0.00R</span>`
            : `<span class="muted">—</span>`;
        return `
          <tr class="clickable" data-edge-tid="${esc(t.trade_id)}" title="Click to open full trade breakdown">
            <td class="muted">${esc(dt)}</td>
            <td><strong>${esc(t.trading_symbol || t.symbol)}</strong><div class="sub-cell">${esc(LANE_SHORT[t.lane] || t.lane)} · ${esc(humanSetup(t.setup_reason))}</div></td>
            <td class="num">₹${fmtNum(t.entry_fill, 2)} → ₹${fmtNum(t.exit_fill, 2)}</td>
            <td class="num muted">${fmtInr(t.charges_inr)}</td>
            <td class="num ${pnlCls(t.net_pnl_inr)}"><strong>${fmtInr(t.net_pnl_inr, true)}</strong></td>
            <td class="num ${pnlCls(netR)}">${fmtNum(netR, 2)}R</td>
            <td class="num"><span class="${pnlCls(mfeR)}">+${fmtNum(mfeR, 2)}R</span> <span class="muted">/ ${fmtNum(maeR, 2)}R</span></td>
            <td class="num">${gbCell}</td>
            <td><span class="pill ${Number(t.net_pnl_inr) >= 0 ? "pill-green" : "pill-red"}">${esc(humanExit(t.exit_reason))}</span></td>
          </tr>`;
      })
      .join("");

    return `
      <tr class="edge-drill-row">
        <td colspan="10">
          <div class="edge-drill-wrap">
            <table class="data-table edge-drill-table">
              <thead>
                <tr>
                  <th>Exit Time</th>
                  <th>Contract</th>
                  <th class="num">Entry → Exit</th>
                  <th class="num">Fees</th>
                  <th class="num">Net P&amp;L</th>
                  <th class="num">Net R</th>
                  <th class="num">Peak / Low</th>
                  <th class="num">Giveback</th>
                  <th>Exit</th>
                </tr>
              </thead>
              <tbody>${rowsHtml}</tbody>
            </table>
          </div>
        </td>
      </tr>`;
  }

  function renderEdgeExplorer() {
    const body = $("breakdownBody");
    if (!body) return;
    const trades = getEdgeScopedTrades();
    const total = trades.length;
    const cntPill = $("edgeExplorerCountPill");
    if (cntPill) cntPill.textContent = `${total} ${total === 1 ? "trade" : "trades"}`;

    if (!total) {
      body.innerHTML = `<tr><td colspan="10" class="empty-cell">No closed trades match this lane and scope.</td></tr>`;
      return;
    }

    const groups = buildEdgeGroups(trades, activeBreakdownDim);
    body.innerHTML = groups
      .map((g) => {
        const n = g.items.length;
        const share = total ? (n / total) * 100 : 0;
        let wins = 0;
        let grossWins = 0;
        let grossLosses = 0;
        let sumR = 0;
        let sumMfe = 0;
        let sumNet = 0;
        let capSum = 0;
        let capCnt = 0;
        for (const t of g.items) {
          const net = Number(t.net_pnl_inr || 0);
          const nr = Number(t.net_r || 0);
          const mfe = Number(t.mfe_r || 0);
          sumNet += net;
          sumR += nr;
          sumMfe += mfe;
          if (net > 0) {
            wins += 1;
            grossWins += net;
          } else if (net < 0) {
            grossLosses += Math.abs(net);
          }
          if (mfe > 0.05) {
            capSum += Math.max(0, Math.min(100, (nr / mfe) * 100));
            capCnt += 1;
          }
        }
        const wr = n ? (wins / n) * 100 : 0;
        const pf = grossLosses > 0 ? grossWins / grossLosses : grossWins > 0 ? 99 : 0;
        const expR = n ? sumR / n : 0;
        const avgPeak = n ? sumMfe / n : 0;
        const avgCap = capCnt > 0 ? capSum / capCnt : null;
        const giveback = calcGivebackInr(g.items);

        let signalPill = "";
        if (n >= 5 && activeBreakdownDim !== "by_outcome") {
          if (pf >= 1.5 && expR >= 0.15) {
            signalPill = ` <span class="pill pill-green edge-sig-pill">Edge</span>`;
          } else if (expR <= -0.15) {
            signalPill = ` <span class="pill pill-red edge-sig-pill">Leak</span>`;
          }
        }

        const isOpen = n > 0 && edgeExpandedKey === g.key;
        const pfTxt = n ? (pf >= 99 ? "∞" : fmtNum(pf, 2)) : "—";
        const pfCls = n ? (pf >= 1.35 ? "pos" : pf >= 1.0 ? "warn" : "neg") : "muted";
        const rowHtml = `
          <tr class="${n > 0 ? "clickable edge-group-row" : ""} ${isOpen ? "edge-group-open" : ""}" ${n > 0 ? `data-edge-key="${esc(g.key)}" title="Click to inspect ${n} ${n === 1 ? "trade" : "trades"}"` : ""}>
            <td><span class="edge-chev">${n > 0 ? (isOpen ? "▾" : "▸") : "·"}</span><strong title="${esc(g.key)}">${esc(g.label)}</strong>${signalPill}</td>
            <td class="num">${n}</td>
            <td class="num muted">${fmtNum(share, 1)}%</td>
            <td class="num">${n ? `${fmtNum(wr, 1)}%` : "—"}</td>
            <td class="num ${pfCls}">${pfTxt}</td>
            <td class="num">${n ? `+${fmtNum(avgPeak, 2)}R` : "—"}</td>
            <td class="num ${n ? pnlCls(expR) : "muted"}">${n ? `${expR > 0 ? "+" : ""}${fmtNum(expR, 2)}R` : "—"}</td>
            <td class="num">${avgCap != null ? `${fmtNum(avgCap, 1)}%` : "—"}</td>
            <td class="num ${giveback > 0 ? "warn" : "muted"}">${giveback > 0 ? fmtInr(giveback) : "—"}</td>
            <td class="num ${n ? pnlCls(sumNet) : "muted"}"><strong>${n ? fmtInr(sumNet, true) : "—"}</strong></td>
          </tr>`;

        return isOpen ? rowHtml + renderEdgeDrilldownHtml(g.items) : rowHtml;
      })
      .join("");

    document.querySelectorAll("[data-edge-key]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const k = tr.dataset.edgeKey;
        edgeExpandedKey = edgeExpandedKey === k ? "" : k;
        renderEdgeExplorer();
      });
    });

    document.querySelectorAll("[data-edge-tid]").forEach((tr) => {
      tr.addEventListener("click", (e) => {
        e.stopPropagation();
        openTradeDrawer(tr.dataset.edgeTid);
      });
    });
  }

  async function loadPerformance() {
    try {
      const curVer = (state && state.strategy_version) || ($("versionBadge")?.dataset?.strategyVersion || "");
      const portQs = gonogoVersionScope === "CURRENT" ? `?version=${encodeURIComponent(curVer)}` : "";
      const [data, trades] = await Promise.all([apiJson(`/api/portfolio${portQs}`), apiJson("/api/trades?limit=0")]);
      if (Array.isArray(trades)) allTradesCache = trades;
      const curVerBtn = document.querySelector('#gonogoVersionFilter .seg-btn[data-gver="CURRENT"]');
      if (curVerBtn && data.current_version) curVerBtn.textContent = `${data.current_version} Only`;
      $("gonogoBody").innerHTML = (data.go_no_go || [])
        .map((g) => {
          const minT = Number(g.min_trades || 50);
          const trd = Number(g.trades || 0);
          const verdictHtml =
            trd < minT
              ? `<span class="muted">—</span>`
              : `<span class="pill ${g.verdict === "GO" ? "pill-green" : "pill-red"}">${esc(g.verdict.replaceAll("_", " "))}</span>`;
          return `
          <tr class="clickable" data-gonogo-lane="${esc(g.lane)}" title="Click to filter Edge Explorer to ${esc(LANE_LABELS[g.lane] || g.lane)}">
            <td><strong>${esc(LANE_LABELS[g.lane] || g.lane)}</strong></td>
            <td>${verdictHtml}</td>
            <td class="num">${trd} / ${minT}</td>
            <td class="num">${fmtNum(g.win_rate_pct, 1)}%</td>
            <td class="num">${fmtNum(g.profit_factor, 2)}</td>
            <td class="num ${pnlCls(g.expectancy_r)}">${fmtNum(g.expectancy_r, 2)}R</td>
            <td class="num">${fmtNum(g.fee_drag_pct, 1)}%</td>
            <td class="num neg">${fmtInr(g.max_dd_inr)}</td>
            <td class="num ${pnlCls(g.net_pnl_inr)}"><strong>${fmtInr(g.net_pnl_inr, true)}</strong></td>
            <td class="muted">${esc(g.readiness_gap || "—")}</td>
          </tr>`;
        })
        .join("");

      document.querySelectorAll("[data-gonogo-lane]").forEach((tr) => {
        tr.addEventListener("click", () => {
          const lk = tr.dataset.gonogoLane || "ALL";
          edgeLane = lk;
          edgeExpandedKey = "";
          document.querySelectorAll("#edgeLaneFilter .seg-btn").forEach((b) => {
            b.classList.toggle("active", b.dataset.elane === lk);
          });
          renderEdgeExplorer();
          const target = $("edgeLaneFilter");
          if (target) target.scrollIntoView({ behavior: "smooth", block: "center" });
        });
      });

      renderEdgeExplorer();
    } catch (err) {
      showToast(err.message);
    }
  }

  document.querySelectorAll("#breakdownTabs .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#breakdownTabs .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeBreakdownDim = btn.dataset.dim;
      edgeExpandedKey = "";
      renderEdgeExplorer();
    });
  });

  document.querySelectorAll("#edgeLaneFilter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#edgeLaneFilter .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      edgeLane = btn.dataset.elane;
      edgeExpandedKey = "";
      renderEdgeExplorer();
    });
  });

  document.querySelectorAll("#edgeScopeFilter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#edgeScopeFilter .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      edgeScope = btn.dataset.escope;
      edgeExpandedKey = "";
      renderEdgeExplorer();
    });
  });

  document.querySelectorAll("#gonogoVersionFilter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#gonogoVersionFilter .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      gonogoVersionScope = btn.dataset.gver;
      loadPerformance();
    });
  });

  // =========================================================================
  // TAB 4: SHADOW LAB (DEDICATED PAIRED EXIT REPLAY, FILTER AUDIT, PARALLEL LAB)
  // =========================================================================
  function renderShadowLab(data) {
    if (!data) return;
    syncEvalScopeUI(data.effective_from_date || "");

    const vMeta = data.exit_variant_meta || {};
    const pC = Object.entries(data.pillar_c || {});
    const fMap = data.filter_action || {};
    const pBAll = Object.entries(data.pillar_b || {});
    const gov = data.filter_governance || {};
    const auditRows = Array.isArray(gov.filter_audit) ? gov.filter_audit : [];
    if (Array.isArray(gov.alerts)) renderFilterAlertBanner(gov.alerts);

    const ghostMode = (fn) => fMap[fn] || (fn.startsWith("RISK_") ? "RISK" : "RETIRED");

    // Compute 4-KPI Shadow Verdict Strip
    let liveFilterSaved = 0;
    let liveFilterBlocks = 0;
    let shadowPromoteSaved = 0;
    if (auditRows.length) {
      auditRows.forEach((row) => {
        const m = String(row.mode || "").toUpperCase();
        const net = Number(row.net_pnl_inr || 0);
        const trd = Number(row.trades || 0);
        if (m === "LIVE") {
          liveFilterSaved += -net;
          liveFilterBlocks += trd;
        } else if (row.gov_status === "PROMOTE_READY" && net < 0) {
          shadowPromoteSaved += Math.abs(net);
        }
      });
    } else {
      pBAll.forEach(([tag, g]) => {
        const fn = tag.replace("GHOST:", "");
        const m = ghostMode(fn);
        const net = Number(g.net_pnl_inr || 0);
        const trd = Number(g.trades || 0);
        if (m === "LIVE") {
          liveFilterSaved += -net;
          liveFilterBlocks += trd;
        } else if (m === "SHADOW" && net < 0 && trd >= 10) {
          shadowPromoteSaved += Math.abs(net);
        }
      });
    }

    let bestExit = null;
    pC.forEach(([vid, v]) => {
      if (vid === "V0_BASELINE" || Number(v.count || 0) === 0) return;
      const d = Number(v.delta_vs_baseline || 0);
      if (d > 0 && (!bestExit || d > bestExit.delta)) {
        bestExit = {
          label: (vMeta[vid] || {}).label || vid.replaceAll("_", " "),
          delta: d,
          n: Number(v.count || 0),
        };
      }
    });
    const hasPairedReplays = pC.some(([vid, v]) => vid !== "V0_BASELINE" && Number(v.count || 0) > 0);

    const evalScope = String(data.evaluation_scope || "CURRENT").toUpperCase();
    const evalN = Number(data.evaluated_trades_count || 0);
    const totalN = Number(data.total_trades_count || evalN);
    const scopeLabel = evalScope === "CURRENT" ? "Current Build" : evalScope === "FROM_DATE" ? `From ${data.effective_from_date || "—"}` : "All History";
    const scopeSub = evalScope === "CURRENT" ? `${data.active_checkpoint || "Active build"} · ${evalN}/${totalN} trades` : `${evalN} of ${totalN} closed trades`;

    const openShCount = (state && state.open_shadows ? state.open_shadows.length : 0);
    const liveExitTrackers = pC.reduce((a, [vid, v]) => a + (vid === "V0_BASELINE" ? 0 : Number(v.tracking || 0)), 0);

    $("shadowKpiGrid").innerHTML = [
      [
        "Live Filter Savings",
        fmtInr(liveFilterSaved, true),
        `Across ${liveFilterBlocks} blocked live entries${shadowPromoteSaved > 0 ? ` · Shadow ready: +${fmtInr(shadowPromoteSaved)}` : ""}`,
        liveFilterSaved >= 0 ? "pos" : "neg",
        liveFilterSaved >= 0 ? "accent-green" : "accent-red",
      ],
      [
        "Best Paired Exit Rule",
        bestExit ? fmtInr(bestExit.delta, true) : hasPairedReplays ? "Active Exit Leads" : "—",
        bestExit ? `${bestExit.label} (${bestExit.n} paired trades)` : hasPairedReplays ? "Classic 3-Rung matches baseline" : "Collecting paired replays",
        bestExit ? "pos" : hasPairedReplays ? "pos" : "muted",
        bestExit || hasPairedReplays ? "accent-green" : "accent-blue",
      ],
      [
        "Evaluation Scope",
        scopeLabel,
        scopeSub,
        "accent-blue",
        "accent-blue",
      ],
      [
        "Active Shadow Trackers",
        String(openShCount + liveExitTrackers),
        `${openShCount} shadow entries · ${liveExitTrackers} post-exit replays`,
        "",
        "accent-blue",
      ],
    ]
      .map(
        ([lbl, val, sub, cls, acc]) => `
        <div class="card kpi-card ${acc}">
          <div class="kpi-label">${lbl}</div>
          <div class="kpi-value ${cls}">${val}</div>
          <div class="kpi-sub">${esc(sub)}</div>
        </div>`
      )
      .join("");

    const shadowLaneToProfile = { MCX_CRUDE: "CRUDEOIL", MCX_NATGAS: "NATGASMINI", NSE_STOCKS: "NSE_STOCK" };
    const RISK_SETTINGS_MAP = {
      RISK_ACCOUNT_DAILY_LOSS: {
        section: "global",
        fields: ["ACCOUNT_MAX_DAILY_LOSS_RS"],
        label: "Account Daily Loss Cap",
        summary: "Review ACCOUNT_MAX_DAILY_LOSS_RS in Global Guardrails.",
      },
      RISK_MAX_DAILY_TRADES: {
        section: "profiles",
        fields: ["max_daily_trades"],
        label: "Max Daily Trades Cap",
        summary: "Review max_daily_trades in Lane Profiles.",
      },
      RISK_SLOT_FULL: {
        section: "profiles",
        fields: ["max_concurrent"],
        label: "Max Concurrent Positions Cap",
        summary: "Review max_concurrent in Lane Profiles.",
      },
    };

    const openExitRuleSettings = (vid) => {
      const m = vMeta[vid] || {};
      const v = (data.pillar_c || {})[vid] || {};
      const isBase = vid === "V0_BASELINE";
      const fields = (m.target_fields && m.target_fields.length)
        ? m.target_fields
        : isBase
        ? ["rung1_arm_r", "rung2_arm_r", "rung3_target_r"]
        : [];
      if (!fields.length) return;
      const delta = Number(v.delta_vs_baseline || 0);
      const cnt = Number(v.count || 0);
      openSettingsWithFocus({
        action: !isBase && delta > 0 ? "CHANGE" : "KEEP",
        scope: "Exit Rule",
        subject: m.label || vid,
        headline: isBase
          ? `Current Active Exit Parameters (${cnt} paired trades)`
          : `${m.label || vid} (${delta >= 0 ? "+" : ""}${fmtInr(delta)} vs active · ${cnt} paired trades)`,
        rule_summary: m.summary || "Review or update exit parameters in lane profiles below.",
        workbench_section: "profiles",
        target_profile: activeShadowLane ? (shadowLaneToProfile[activeShadowLane] || "") : "",
        target_fields: fields,
        changes: m.changes || [],
      });
    };

    // Alternative Exit Rules (Direct Settings Focus — zero drill-down clutter)
    $("pillarCCountPill").textContent = `${pC.length} rules`;
    $("pillarCBody").innerHTML = pC.length
      ? pC
          .map(([vid, v]) => {
            const m = vMeta[vid] || {};
            const lbl = m.label || vid.replaceAll("_", " ");
            const summary = m.summary || "—";
            const isBase = vid === "V0_BASELINE";
            const cnt = Number(v.count || 0);
            const cens = Number(v.censored || 0);
            const trk = Number(v.tracking || 0);
            const delta = Number(v.delta_vs_baseline || 0);
            const canEdit = isBase || (Array.isArray(m.target_fields) && m.target_fields.length > 0);
            const beatBtn = !isBase && cnt >= 15 && delta > 0
              ? `<button type="button" class="beat-live-btn" data-shadow-focus-vid="${esc(vid)}" title="Open exact exit parameters in Settings">Beat Live ${fmtInr(delta, true)} →</button>`
              : "";
            const subParts = [];
            if (trk > 0) subParts.push(`<span class="pill pill-blue" style="font-size:10px;padding:1px 6px">${trk} live</span>`);
            if (cens > 0) subParts.push(`<span class="muted">${cens} censored</span>`);
            const subHtml = subParts.length ? `<div class="sub-cell">${subParts.join(" ")}</div>` : "";
            return `
        <tr class="${canEdit ? "clickable" : ""}" ${canEdit ? `data-exit-vid="${esc(vid)}" title="Open ${esc(lbl)} parameters in Settings"` : ""}>
          <td><strong>${esc(lbl)}</strong>${isBase ? ` <span class="pill pill-blue">Active</span>` : ""}</td>
          <td class="muted">${esc(summary)}</td>
          <td class="num">${cnt}${subHtml}</td>
          <td class="num">${fmtNum(v.win_rate_pct, 1)}%</td>
          <td class="num ${pnlCls(v.total)}">${fmtInr(v.total, true)}</td>
          <td class="num ${isBase ? "muted" : pnlCls(delta)}"><strong>${isBase ? "Baseline" : fmtInr(delta, true)}</strong>${beatBtn}</td>
        </tr>`;
          })
          .join("")
      : `<tr><td colspan="6" class="empty-cell">No exit replays recorded yet.</td></tr>`;

    document.querySelectorAll("[data-exit-vid]").forEach((tr) => {
      tr.addEventListener("click", () => openExitRuleSettings(tr.dataset.exitVid));
    });
    document.querySelectorAll("[data-shadow-focus-vid]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openExitRuleSettings(btn.dataset.shadowFocusVid);
      });
    });

    // Filter Impact Audit (Direct Settings Focus — zero drill-down clutter)
    const openFilterOrRiskSettings = (fn, mode, net, cnt) => {
      if (mode === "RISK") {
        const rm = RISK_SETTINGS_MAP[fn];
        if (!rm) return;
        openSettingsWithFocus({
          action: "KEEP",
          scope: "Risk Guardrail",
          subject: rm.label,
          headline: `${rm.label} (${cnt} blocked · ${fmtInr(net, true)})`,
          rule_summary: rm.summary,
          workbench_section: rm.section,
          target_profile: rm.section === "profiles" && activeShadowLane ? (shadowLaneToProfile[activeShadowLane] || "") : "",
          target_fields: rm.fields,
          changes: [],
        });
        return;
      }
      const auditRow = auditRows.find((r) => r.filter_name === fn) || null;
      const promScope = auditRow && ["CRUDEOIL", "NATGASMINI", "NSE_STOCK"].includes(auditRow.promoted_scope) ? auditRow.promoted_scope : "";
      const isLaneScoped = Boolean(promScope);
      const govSt = auditRow ? String(auditRow.gov_status || "") : "";
      const shouldSwitch = auditRow
        ? ["PROMOTE_READY", "DEMOTE_CANDIDATE", "REVERT_RECOMMENDED"].includes(govSt)
        : (mode === "SHADOW" && net < 0) || (mode === "LIVE" && net > 0);
      const targetMode = shouldSwitch ? (mode === "LIVE" ? "SHADOW" : "LIVE") : mode;
      const fieldKey = isLaneScoped ? `${promScope}:${fn}` : fn;
      const paramLbl = isLaneScoped ? `FILTER_ACTION_BY_PROFILE[${promScope}][${fn}]` : `FILTER_ACTION[${fn}]`;
      const deltaTxt = shouldSwitch ? ` (+${fmtInr(Math.abs(net))} over ${cnt} setups)` : ` (${cnt} setups)`;
      openSettingsWithFocus({
        action: shouldSwitch ? "CHANGE" : "KEEP",
        scope: "Entry Filter",
        subject: isLaneScoped ? `${humanGate(fn)} (${promScope})` : humanGate(fn),
        headline: shouldSwitch
          ? `Switch ${humanGate(fn)}${isLaneScoped ? ` (${promScope})` : ""} from ${mode} to ${targetMode}${deltaTxt}`
          : `${humanGate(fn)} (${mode}${deltaTxt})`,
        rule_summary: shouldSwitch
          ? `Update ${paramLbl} from ${mode} to ${targetMode}.`
          : `Review ${paramLbl} (${humanGate(fn)}) in Settings.`,
        workbench_section: "filters",
        target_profile: promScope,
        target_filter: fn,
        target_fields: [fieldKey],
        changes: [{
          param: paramLbl,
          field_key: fieldKey,
          current: mode,
          proposed: shouldSwitch ? targetMode : `${mode} (Keep)`,
          proposed_value: targetMode,
        }],
      });
    };

    const toneToPill = { green: "pill-green", red: "pill-red", amber: "pill-amber", blue: "pill-blue", muted: "pill-muted" };
    const riskRows = pBAll
      .filter(([tag]) => tag.replace("GHOST:", "").startsWith("RISK_"))
      .filter(() => activeShadowFilterMode === "ALL" || activeShadowFilterMode === "RISK");

    if (auditRows.length) {
      const visAudit = auditRows.filter((row) => {
        const m = String(row.mode || "").toUpperCase();
        if (activeShadowFilterMode === "ALL") return true;
        return m === activeShadowFilterMode;
      });
      const totalVisible = visAudit.length + riskRows.length;
      $("pillarBCountPill").textContent = `${totalVisible} filters`;
      const auditHtml = visAudit
        .map((row) => {
          const fn = row.filter_name;
          const mode = String(row.mode || "OFF").toUpperCase();
          const mCls = mode === "LIVE" ? "pill-blue" : mode === "SHADOW" ? "pill-amber" : "pill-muted";
          const laneOv = Object.entries(row.per_lane_modes || {})
            .filter(([, lm]) => lm && lm !== row.global_mode)
            .map(([pk, lm]) => `${pk.slice(0, 3)}:${lm}`)
            .join(" · ");
          const modeDesc = laneOv || (mode === "LIVE" ? "Blocking entries" : mode === "SHADOW" ? "Observing only" : "Disabled");
          const net = Number(row.net_pnl_inr || 0);
          const cnt = Number(row.trades || 0);
          const pillCls = toneToPill[row.gov_tone] || "pill-muted";
          const verdictHtml = `<span class="pill ${pillCls}">${esc(row.gov_label || "Collecting")}</span>`;
          const canBeatLive = ["PROMOTE_READY", "DEMOTE_CANDIDATE", "REVERT_RECOMMENDED"].includes(row.gov_status);
          const beatFilterBtn = canBeatLive
            ? `<button type="button" class="beat-live-btn" data-shadow-focus-filter="${esc(fn)}" data-shadow-mode="${esc(mode)}" data-shadow-net="${esc(net)}" data-shadow-trades="${esc(cnt)}" title="Open this filter in Settings">Beat Live +${fmtInr(Math.abs(net))} →</button>`
            : "";
          const expSub = row.experiment
            ? `<div class="sub-cell">Exp: ${esc(row.experiment.blocked_n)}/${esc(row.experiment.target_ghosts)} blocked · ${esc(row.experiment.sessions_elapsed)}/${esc(row.experiment.target_sessions)}d</div>`
            : "";
          const desc = GATE_DESCRIPTIONS[fn] || "";
          return `
          <tr class="clickable" data-filter-focus-fn="${esc(fn)}" data-filter-focus-mode="${esc(mode)}" data-filter-focus-net="${esc(net)}" data-filter-focus-cnt="${esc(cnt)}" title="Open ${esc(humanGate(fn))} in Settings">
            <td><strong title="${esc(fn)}">${esc(row.display_name || humanGate(fn))}</strong>${desc ? `<div class="sub-cell">${esc(desc)}</div>` : ""}</td>
            <td><span class="pill ${mCls}">${esc(mode)}</span><div class="sub-cell">${esc(modeDesc)}</div></td>
            <td class="num">${cnt}</td>
            <td class="num">${fmtNum(row.win_rate_pct, 1)}%</td>
            <td class="num ${pnlCls(row.avg_r)}">${fmtNum(row.avg_r, 2)}R</td>
            <td class="num ${pnlCls(net)}"><strong>${fmtInr(net, true)}</strong></td>
            <td>${verdictHtml}${beatFilterBtn}${expSub}</td>
          </tr>`;
        })
        .join("");
      const riskHtml = riskRows
        .map(([tag, g]) => {
          const fn = tag.replace("GHOST:", "");
          const net = Number(g.net_pnl_inr || 0);
          const cnt = Number(g.trades || 0);
          const canOpenSettings = Boolean(RISK_SETTINGS_MAP[fn]);
          const desc = GATE_DESCRIPTIONS[fn] || "";
          return `
          <tr class="${canOpenSettings ? "clickable" : ""}" ${canOpenSettings ? `data-filter-focus-fn="${esc(fn)}" data-filter-focus-mode="RISK" data-filter-focus-net="${esc(net)}" data-filter-focus-cnt="${esc(cnt)}" title="Open ${esc(humanGate(fn))} in Settings"` : ""}>
            <td><strong title="${esc(fn)}">${esc(humanGate(fn))}</strong>${desc ? `<div class="sub-cell">${esc(desc)}</div>` : ""}</td>
            <td><span class="pill pill-muted">RISK</span><div class="sub-cell">Safety guardrail</div></td>
            <td class="num">${cnt}</td>
            <td class="num">${fmtNum(g.win_rate_pct, 1)}%</td>
            <td class="num ${pnlCls(g.avg_r)}">${fmtNum(g.avg_r, 2)}R</td>
            <td class="num ${pnlCls(net)}"><strong>${fmtInr(net, true)}</strong></td>
            <td><span class="pill pill-muted">Safety Cap</span></td>
          </tr>`;
        })
        .join("");
      $("pillarBBody").innerHTML = totalVisible
        ? auditHtml + riskHtml
        : `<tr><td colspan="7" class="empty-cell">No blocked filter results match this mode.</td></tr>`;
    } else {
      const pB = pBAll.filter(([tag]) => {
        const fn = tag.replace("GHOST:", "");
        const mode = ghostMode(fn);
        if (mode === "RETIRED") return false;
        if (activeShadowFilterMode === "ALL") return true;
        return mode === activeShadowFilterMode;
      });
      $("pillarBCountPill").textContent = `${pB.length} filters`;
      $("pillarBBody").innerHTML = pB.length
        ? pB
            .map(([tag, g]) => {
              const fn = tag.replace("GHOST:", "");
              const mode = ghostMode(fn);
              const mCls = mode === "LIVE" ? "pill-blue" : mode === "SHADOW" ? "pill-amber" : "pill-muted";
              const modeDesc = mode === "LIVE" ? "Blocking entries" : mode === "SHADOW" ? "Observing only" : "Safety guardrail";
              const net = Number(g.net_pnl_inr || 0);
              const cnt = Number(g.trades || 0);
              let verdictHtml;
              if (mode === "RISK") {
                verdictHtml = `<span class="pill pill-muted">Safety Cap</span>`;
              } else if (cnt < 10) {
                verdictHtml = `<span class="pill pill-muted">Collecting (${cnt}/10)</span>`;
              } else if (mode === "LIVE") {
                verdictHtml = net < 0
                  ? `<span class="pill pill-green">Keep LIVE · Saved ${fmtInr(Math.abs(net))}</span>`
                  : `<span class="pill pill-red">Switch to SHADOW · Missed ${fmtInr(net, true)}</span>`;
              } else {
                verdictHtml = net < 0
                  ? `<span class="pill pill-amber">Promote to LIVE · Would Save ${fmtInr(Math.abs(net))}</span>`
                  : `<span class="pill pill-green">Keep SHADOW · Winners ${fmtInr(net, true)}</span>`;
              }
              const canOpenSettings = mode === "LIVE" || mode === "SHADOW" || Boolean(RISK_SETTINGS_MAP[fn]);
              const desc = GATE_DESCRIPTIONS[fn] || "";
              return `
            <tr class="${canOpenSettings ? "clickable" : ""}" ${canOpenSettings ? `data-filter-focus-fn="${esc(fn)}" data-filter-focus-mode="${esc(mode)}" data-filter-focus-net="${esc(net)}" data-filter-focus-cnt="${esc(cnt)}" title="Open ${esc(humanGate(fn))} in Settings"` : ""}>
              <td><strong title="${esc(fn)}">${esc(humanGate(fn))}</strong>${desc ? `<div class="sub-cell">${esc(desc)}</div>` : ""}</td>
              <td><span class="pill ${mCls}">${esc(mode)}</span><div class="sub-cell">${esc(modeDesc)}</div></td>
              <td class="num">${cnt}</td>
              <td class="num">${fmtNum(g.win_rate_pct, 1)}%</td>
              <td class="num ${pnlCls(g.avg_r)}">${fmtNum(g.avg_r, 2)}R</td>
              <td class="num ${pnlCls(net)}"><strong>${fmtInr(net, true)}</strong></td>
              <td>${verdictHtml}</td>
            </tr>`;
            })
            .join("")
        : `<tr><td colspan="7" class="empty-cell">No blocked filter results match this mode.</td></tr>`;
    }

    document.querySelectorAll("[data-filter-focus-fn]").forEach((tr) => {
      tr.addEventListener("click", () => {
        openFilterOrRiskSettings(
          tr.dataset.filterFocusFn,
          tr.dataset.filterFocusMode,
          Number(tr.dataset.filterFocusNet || 0),
          Number(tr.dataset.filterFocusCnt || 0)
        );
      });
    });

    document.querySelectorAll("[data-shadow-focus-filter]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openFilterOrRiskSettings(
          btn.dataset.shadowFocusFilter,
          btn.dataset.shadowMode,
          Number(btn.dataset.shadowNet || 0),
          Number(btn.dataset.shadowTrades || 0)
        );
      });
    });

  }

  async function loadShadowLab(silent = false) {
    try {
      const qs = buildAdvisorQuery(activeShadowLane);
      cachedShadowPayload = await apiJson(`/api/advisor${qs}`);
      renderShadowLab(cachedShadowPayload);
    } catch (err) {
      if (!silent) showToast(err.message);
    }
  }

  document.querySelectorAll("#shadowLaneFilter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#shadowLaneFilter .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeShadowLane = btn.dataset.lane;
      loadShadowLab();
    });
  });

  document.querySelectorAll("#shadowFilterModePills .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#shadowFilterModePills .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeShadowFilterMode = btn.dataset.fmode;
      renderShadowLab(cachedShadowPayload);
    });
  });

  function setAdvisorEvalScope(newScope, newDate = "") {
    activeAdvisorScope = newScope || "CURRENT";
    if (newDate) activeAdvisorDateFrom = newDate;
    if (activeAdvisorScope === "FROM_DATE" && !activeAdvisorDateFrom) {
      activeAdvisorDateFrom = (cachedActionPayload && cachedActionPayload.effective_from_date) || (cachedShadowPayload && cachedShadowPayload.effective_from_date) || currentServerDate();
    }
    syncEvalScopeUI();
    loadShadowLab(true);
    loadActionPlan();
  }

  ["#shadowEvalScopePills", "#actionEvalScopePills"].forEach((sel) => {
    document.querySelectorAll(`${sel} .seg-btn`).forEach((btn) => {
      btn.addEventListener("click", () => setAdvisorEvalScope(btn.dataset.evalscope));
    });
  });
  ["shadowEvalDateFrom", "actionEvalDateFrom"].forEach((id) => {
    const inp = $(id);
    if (!inp) return;
    inp.addEventListener("change", () => {
      if (inp.value) setAdvisorEvalScope("FROM_DATE", inp.value);
    });
  });

  // =========================================================================
  // TAB 5: ACTION PLAN (FOCUSED LINEAR/RAMP DECISION WORK QUEUE)
  // =========================================================================
  function renderShadowRaceCard(race) {
    const winPill = $("shadowRaceWindowPill");
    const leadPill = $("shadowRaceLeaderPill");
    const body = $("shadowRaceBody");
    if (!winPill || !leadPill || !body) return;
    if (!race || !Array.isArray(race.variants)) {
      body.innerHTML = '<tr><td colspan="9" class="empty-cell">No paired shadow trades in the 2-week window yet.</td></tr>';
      return;
    }
    const dayNum = Number(race.day_num || 0);
    const dur = Number(race.duration_days || 14);
    const laneSuffix = race.lane && race.lane !== "ALL" ? ` · ${race.lane}` : "";
    winPill.textContent = `Day ${dayNum} / ${dur} · ${race.start_date || ""} → ${race.end_date || ""}${laneSuffix}`;

    if (race.leader_id) {
      const isLiveLeader = race.leader_id === "V0_BASELINE";
      const delta = Number(race.leader_delta_inr || 0);
      leadPill.textContent = isLiveLeader
        ? `Leader: ${race.leader_label}`
        : `Leader: ${race.leader_label} (${fmtInr(delta, true)} vs Live)`;
      leadPill.className = `pill ${!isLiveLeader && delta > 0 ? "pill-green" : isLiveLeader ? "pill-blue" : "pill-muted"}`;
    } else {
      leadPill.textContent = race.leader_label || "Awaiting paired trades";
      leadPill.className = "pill pill-muted";
    }

    body.innerHTML = race.variants
      .map((v) => {
        const isLive = !!v.is_live;
        const isLeader = !!race.leader_id && race.leader_id === v.id && Number(v.trades || 0) > 0;
        const badges = [];
        if (isLive) badges.push('<span class="pill pill-blue">Active</span>');
        if (isLeader) badges.push('<span class="pill pill-green">Leader</span>');
        const tCnt = Number(v.today_trades || 0);
        const tNet = Number(v.today_net_pnl_inr || 0);
        const tDelta = Number(v.today_delta_vs_live_inr || 0);
        const cCnt = Number(v.trades || 0);
        const cNet = Number(v.net_pnl_inr || 0);
        const cAvg = Number(v.avg_pnl_inr || 0);
        const cDelta = Number(v.delta_vs_live_inr || 0);
        const openTrack = Number(v.tracking_open || 0);
        const trackTag = openTrack > 0 ? ` <span class="pill pill-blue">${openTrack} live</span>` : "";
        const tDeltaHtml = isLive
          ? '<span class="muted">Baseline</span>'
          : tCnt > 0
            ? `<span class="${pnlCls(tDelta)}">${fmtInr(tDelta, true)}</span>`
            : '<span class="muted">—</span>';
        const cDeltaHtml = isLive
          ? '<span class="muted">Baseline</span>'
          : cCnt > 0
            ? `<span class="${pnlCls(cDelta)}">${fmtInr(cDelta, true)}</span>`
            : '<span class="muted">—</span>';
        return `
          <tr>
            <td>
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <strong>${esc(v.label || v.id)}</strong>${badges.join("")}
              </div>
              <div class="sub-cell">${esc(v.rule_short || "")}</div>
            </td>
            <td class="num">${tCnt}</td>
            <td class="num ${tCnt > 0 ? pnlCls(tNet) : "muted"}">${tCnt > 0 ? fmtInr(tNet, true) : "—"}</td>
            <td class="num">${tDeltaHtml}</td>
            <td class="num">${cCnt}${trackTag}</td>
            <td class="num">${cCnt > 0 ? `${Number(v.win_rate_pct || 0).toFixed(1)}%` : "—"}</td>
            <td class="num ${cCnt > 0 ? pnlCls(cNet) : "muted"}">${cCnt > 0 ? fmtInr(cNet, true) : "—"}</td>
            <td class="num ${cCnt > 0 ? pnlCls(cAvg) : "muted"}">${cCnt > 0 ? fmtInr(cAvg, true) : "—"}</td>
            <td class="num">${cDeltaHtml}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderActionPlan(data) {
    if (!data) return;
    renderShadowRaceCard(data.shadow_race);
    if (Array.isArray(data.filter_alerts)) renderFilterAlertBanner(data.filter_alerts);
    const allCards = data.cards || [];

    const urgentCount = allCards.filter((c) => c.action === "ANOMALY" || c.action === "CHANGE").length;
    const keepCount = allCards.filter((c) => c.action === "READY" || c.action === "KEEP").length;
    const waitCount = allCards.filter((c) => c.action === "WAIT").length;

    const badge = $("badgeActions");
    badge.textContent = String(urgentCount);
    badge.classList.toggle("hidden", urgentCount === 0);

    // Live counts inside urgency pills
    const uLabels = {
      ALL: `All<span class="seg-count">${allCards.length}</span>`,
      URGENT: `Action Needed<span class="seg-count">${urgentCount}</span>`,
      WAIT: `Collecting<span class="seg-count">${waitCount}</span>`,
      KEEP: `Keep / Ready<span class="seg-count">${keepCount}</span>`,
    };
    document.querySelectorAll("#actionUrgencyPills .seg-btn").forEach((b) => {
      b.innerHTML = uLabels[b.dataset.urg] || b.textContent;
    });

    const tierRank = { ANOMALY: 1, CHANGE: 2, READY: 3, KEEP: 4, WAIT: 5 };
    const cards = allCards
      .filter((c) => {
        if (activeActionUrgency === "ALL") return true;
        if (activeActionUrgency === "URGENT") return c.action === "ANOMALY" || c.action === "CHANGE";
        if (activeActionUrgency === "KEEP") return c.action === "KEEP" || c.action === "READY";
        if (activeActionUrgency === "WAIT") return c.action === "WAIT";
        return true;
      })
      .sort((a, b) => {
        const ra = tierRank[String(a.action || "").toUpperCase()] ?? 5;
        const rb = tierRank[String(b.action || "").toUpperCase()] ?? 5;
        if (ra !== rb) return ra - rb;
        const ia = Math.abs(Number(a.est_impact_inr || 0));
        const ib = Math.abs(Number(b.est_impact_inr || 0));
        if (ib !== ia) return ib - ia;
        return Number(b.sample_n || 0) - Number(a.sample_n || 0);
      });

    renderedActionCards = cards;
    syncEvalScopeUI(data.effective_from_date || "");
    const scopePill = $("advisorScopePill");
    if (scopePill) {
      const sc = String(data.evaluation_scope || "CURRENT").toUpperCase();
      const evN = Number(data.evaluated_trades_count || 0);
      const totN = Number(data.total_trades_count || evN);
      scopePill.textContent = sc === "CURRENT"
        ? `Current Build · ${evN}/${totN} trades`
        : sc === "FROM_DATE"
        ? `From ${data.effective_from_date || "—"} · ${evN}/${totN} trades`
        : `All History · ${evN} trades`;
      scopePill.title = data.active_checkpoint ? `Active checkpoint: ${data.active_checkpoint}` : "";
    }
    $("advisorCountPill").textContent = `${cards.length} items`;
    $("advisorCardsGrid").innerHTML = cards.length
      ? cards
          .map((c, idx) => {
            const actCls =
              c.action === "ANOMALY"
                ? "pill-red"
                : c.action === "CHANGE"
                ? "pill-amber"
                : c.action === "READY" || c.action === "KEEP"
                ? "pill-green"
                : "pill-muted";
            const accCls =
              c.action === "ANOMALY"
                ? "accent-red"
                : c.action === "CHANGE"
                ? "accent-amber"
                : c.action === "READY" || c.action === "KEEP"
                ? "accent-green"
                : "accent-blue";
            const confCls = String(c.confidence || "").includes("Confirmed") || String(c.confidence || "").includes("High")
              ? "pill-green"
              : String(c.confidence || "").includes("Early Warning")
              ? "pill-red"
              : "pill-muted";

            const changes = c.changes || [];
            const changeTableHtml = changes.length
              ? `<table class="change-table">
                  <thead><tr><th>Parameter</th><th>Current</th><th>Update To</th></tr></thead>
                  <tbody>
                    ${changes
                      .map(
                        (ch) => `<tr>
                          <td class="change-param">${esc(ch.param)}</td>
                          <td class="change-cur">${esc(ch.current)}</td>
                          <td class="change-new">${esc(ch.proposed)}</td>
                        </tr>`
                      )
                      .join("")}
                  </tbody>
                </table>`
              : "";

            const ctaHtml = c.cta_label
              ? `<div><button class="btn btn-ghost btn-sm" data-card-idx="${idx}">${esc(c.cta_label)}</button></div>`
              : "";

            const impVal = c.est_impact_inr != null ? Number(c.est_impact_inr) : null;
            const impN = Number(c.sample_n || 0);
            let impactPillHtml = "";
            if (impVal != null && impVal !== 0 && impN > 0) {
              const isSaved = c.impact_label === "Saved";
              const impCls = isSaved || impVal > 0 ? "pill-green" : "pill-red";
              const impTxt = isSaved
                ? `Saved ${fmtInr(Math.abs(impVal))} / ${impN} blocked`
                : `Est. ${fmtInr(impVal, true)} / ${impN} trades`;
              impactPillHtml = `<span class="pill ${impCls}">${esc(impTxt)}</span>`;
            }

            return `
            <div class="advisor-card ${accCls}" data-alert-id="${esc(c.alert_id || "")}">
              <div class="advisor-top">
                <span class="pill ${actCls}">${esc(c.action)} · ${esc(c.scope)}</span>
                <div class="advisor-top-right">
                  ${impactPillHtml}
                  <span class="pill ${confCls}">${esc(c.confidence)}</span>
                </div>
              </div>
              <div class="advisor-title">${esc(c.headline)}</div>
              <div class="advisor-detail">${esc(c.detail)}</div>
              ${changeTableHtml}
              ${ctaHtml}
            </div>`;
          })
          .join("")
      : `<div class="empty-cell" style="grid-column:1/-1">No items match this priority filter.</div>`;

    document.querySelectorAll("[data-card-idx]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const card = renderedActionCards[Number(btn.dataset.cardIdx)];
        if (!card) return;
        if (card.can_graduate && card.experiment_id) {
          if (isFreezeActive()) {
            showToast(`Observation Freeze active until ${activeFreezeUntil} — experiment graduation is locked.`);
            return;
          }
          const okGrad = window.confirm(
            `Graduate experiment "${card.experiment_id}" (${card.sample_n || 0} samples)? This updates filter_experiments.json.`
          );
          if (!okGrad) return;
          btn.disabled = true;
          try {
            const res = await apiJson("/api/experiments/graduate", {
              method: "POST",
              headers: { "Content-Type": "application/json", "X-Titanium-Action": "params" },
              body: JSON.stringify({ experiment_id: card.experiment_id }),
            });
            showToast(res.message || "Experiment graduated and slot unlocked");
            await Promise.all([loadActionPlan(true), loadShadowLab(), refreshOnce()]);
          } catch (err) {
            showToast(err.message || "Failed to graduate experiment");
            btn.disabled = false;
          }
          return;
        }
        const targetTab = card.cta_tab || "settings";
        if (targetTab === "settings") {
          openSettingsWithFocus(card);
        } else if (targetTab === "analytics") {
          inspectAnalyticsLane(card.lane || "ALL");
        } else {
          switchTab(targetTab);
        }
      });
    });
  }

  // --- 1-Liner Filter Alert Banner (Click -> Vanish + Jump to Action Plan Card) ---
  const DISMISSED_ALERT_KEY = "mcx_dismissed_filter_alerts";
  let activeFilterAlert = null;

  function getDismissedAlertIds() {
    try {
      const raw = localStorage.getItem(DISMISSED_ALERT_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return new Set(Array.isArray(arr) ? arr : []);
    } catch (_) {
      return new Set();
    }
  }

  function dismissFilterAlert(alertId) {
    if (!alertId) return;
    try {
      const set = getDismissedAlertIds();
      set.add(String(alertId));
      const arr = Array.from(set).slice(-80);
      localStorage.setItem(DISMISSED_ALERT_KEY, JSON.stringify(arr));
    } catch (err) { console.warn('Dashboard non-fatal error:', err); }
  }

  function renderFilterAlertBanner(alerts) {
    const bar = $("filterAlertBanner");
    if (!bar) return;
    const list = Array.isArray(alerts) ? alerts : [];
    const dismissed = getDismissedAlertIds();
    const visible = list.find((a) => a && a.alert_id && !dismissed.has(String(a.alert_id))) || null;
    activeFilterAlert = visible;
    if (!visible) {
      bar.classList.add("hidden");
      bar.classList.remove("sev-red", "sev-green");
      return;
    }
    bar.classList.remove("hidden", "sev-red", "sev-green");
    if (visible.severity === "red") bar.classList.add("sev-red");
    else if (visible.severity === "green") bar.classList.add("sev-green");
    const kindMap = { REVERT: "Revert Alert", GRADUATE: "Ready to Graduate", PROMOTE: "Filter Ready", DEMOTE: "Demote Alert" };
    if ($("filterAlertPill")) $("filterAlertPill").textContent = kindMap[visible.kind] || "Filter Alert";
    if ($("filterAlertText")) $("filterAlertText").textContent = visible.one_liner || "Filter governance alert";
  }

  async function jumpToFilterCard(alertObj) {
    if (!alertObj || !alertObj.alert_id) return;
    activeActionUrgency = "ALL";
    activeActionLane = "";
    document.querySelectorAll("#actionUrgencyPills .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.urg === "ALL");
    });
    document.querySelectorAll("#actionLaneFilter .seg-btn").forEach((b) => {
      b.classList.toggle("active", (b.dataset.lane || "") === "");
    });
    await switchTab("actions", false);
    await loadActionPlan(true);
    const target = document.querySelector(`.advisor-card[data-alert-id="${CSS.escape(String(alertObj.alert_id))}"]`);
    if (target) {
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.classList.remove("card-jump-highlight");
      void target.offsetWidth;
      target.classList.add("card-jump-highlight");
      setTimeout(() => target.classList.remove("card-jump-highlight"), 3800);
    }
  }

  if ($("filterAlertBanner")) {
    const handleBannerActivate = async () => {
      const current = activeFilterAlert;
      if (!current) return;
      dismissFilterAlert(current.alert_id);
      activeFilterAlert = null;
      $("filterAlertBanner").classList.add("hidden");
      await jumpToFilterCard(current);
    };
    $("filterAlertBanner").addEventListener("click", handleBannerActivate);
    $("filterAlertBanner").addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        handleBannerActivate();
      }
    });
  }

  // --- Quant Brief Executive Reader, Scorecard & Auto-Disappearing Banner ---
  const DISMISSED_BRIEF_KEY = "mcx_dismissed_quant_briefs";
  let activeQuantBrief = null;
  let quantBriefOpen = false;
  let openBriefVersionKey = "";
  let openBriefRawMarkdown = "";

  function getDismissedBriefKeys() {
    try {
      const raw = localStorage.getItem(DISMISSED_BRIEF_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return new Set(Array.isArray(arr) ? arr : []);
    } catch (_) {
      return new Set();
    }
  }

  const QB_HUMAN_TOKENS = {
    US_RANGE_BO: "US Range Breakout",
    SWEEP_VWAP_TRAP: "Sweep VWAP Trap",
    ORB_5M: "5m Opening Range Breakout",
    NR_SQUEEZE_BO: "NR Squeeze Breakout",
    DONCHIAN_5M: "5m Breakout",
    DONCHIAN_15M: "15m Breakout",
    PDHL_5M: "Prior Day High/Low",
    PDHL_15M: "15m Prior Day H/L",
    VWAP_RECLAIM_REV: "VWAP Reclaim",
    EMA_PULLBACK_5M: "EMA Pullback",
    EMA_PULLBACK: "EMA Pullback",
    INTRABAR_EMA_PB: "Intrabar EMA Pullback",
    INTRABAR_DONCHIAN: "Intrabar Breakout",
    INTRABAR_PDHL: "Intrabar Prior Day H/L",
    FAILED_BO_REV: "Failed Breakout Reversal",
    RUNG_3: "Rung 3 Target",
    RUNG_275: "Rung 2.75 Floor",
    RUNG_25: "Rung 2.5 Floor",
    RUNG_2: "Rung 2 Floor",
    RUNG_15: "Rung 1.5 Floor",
    RUNG_1: "Rung 1 Floor",
    RUNG_05: "Rung 0.5 Shield (-0.10R)",
    RUNG_03: "Rung 0.3 Shield (-0.30R)",
    EXIT_RUNG3_TARGET: "Rung 3 Target",
    EXIT_RUNG275_FLOOR: "Rung 2.75 Floor",
    EXIT_RUNG25_FLOOR: "Rung 2.5 Floor",
    EXIT_RUNG2_FLOOR: "Rung 2 Floor",
    EXIT_RUNG15_FLOOR: "Rung 1.5 Floor",
    EXIT_RUNG1_FLOOR: "Rung 1 Floor",
    EXIT_RUNG05_FLOOR: "Rung 0.5 Shield (-0.10R)",
    EXIT_RUNG03_FLOOR: "Rung 0.3 Shield (-0.30R)",
    EXIT_OFI_SHIELD: "OFI BE Shield",
    EXIT_DEAD_TRADE: "Dead Trade Exit",
    EXIT_OPT_SL: "Option Stop",
    EXIT_UNDERLYING_SL: "Underlying Stop",
    EXIT_PROFIT_TARGET: "Profit Target",
    EXIT_PROFIT_LOCK: "Profit Lock",
    V0_BASELINE: "V0 Active",
    V1_CLASSIC_3RUNG: "V1 No Negative Shields (R0.3/R0.5 Off)",
    V2_INR_GEAR1_TRAIL: "V2 Gear 1 Runner Trail (min 0.35R / ₹1k)",
    V3_INR_GEAR2_STEP500: "V3 Gear 2 Big-Winner Step (₹500 Ratchet)",
    RISK_CONSEC_LOSS_PAUSE: "Consecutive Loss Pause",
    RISK_MAX_DAILY_TRADES: "Max Daily Trades Cap",
    RISK_SLOT_FULL: "Max Concurrent Slots",
    RISK_COOLDOWN: "Post-Loss Cooldown",
    RISK_ACCOUNT_DAILY_LOSS: "Account Daily Loss Cap",
    RISK_SYMBOL_ALREADY_OPEN: "Symbol Already Open",
    OPT_BELOW_ATP: "Below Avg Price",
    EVAPORATING_BID: "Thin Bid Book",
    OI_SHORT_COVERING: "Short-Covering OI Regime",
  };

  const QB_STATUS_PILLS = {
    FIXED: "qb-pill-green",
    CLEAN: "qb-pill-green",
    FREEZE: "qb-pill-amber",
    WATCH: "qb-pill-amber",
    ERROR: "qb-pill-red",
    NOISE: "qb-pill-muted",
  };

  const QB_DEEP_SECTION_RE = /(forensics|execution\s*&\s*sizing|filter\s+ghosts|serial\s+dynamics|system\s+health|operational\s+health|deep\s+dive|audit)/i;

  function highlightQuantText(escapedStr) {
    let s = escapedStr;
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    // Semantic highlighting for signed INR & R metrics (strictly outside <code>)
    s = s.replace(/(\+₹[\d,]+(?:\.\d+)?)/g, '<span class="qb-val-pos">$1</span>');
    s = s.replace(/(-₹[\d,]+(?:\.\d+)?)/g, '<span class="qb-val-neg">$1</span>');
    s = s.replace(/(^|[\s(])(\+\d+(?:\.\d+)?R)(?=[\s),.;:/]|$)/g, '$1<span class="qb-val-pos">$2</span>');
    s = s.replace(/(^|[\s(])(-\d+(?:\.\d+)?R)(?=[\s),.;:/]|$)/g, '$1<span class="qb-val-neg">$2</span>');
    // Semantic status pills for FIXED / CLEAN / FREEZE / WATCH / NOISE / ERROR
    s = s.replace(/\b(FIXED|CLEAN|FREEZE|WATCH|NOISE|ERROR)\b/g, (_, tok) => {
      const cls = QB_STATUS_PILLS[tok] || "qb-pill-muted";
      return `<span class="qb-inline-pill ${cls}">${tok}</span>`;
    });
    return s;
  }

  function fmtQuantInline(text) {
    const raw = String(text ?? "");
    const parts = raw.split(/(`[^`]+`)/g);
    return parts
      .map((part) => {
        if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
          const inner = part.slice(1, -1).trim();
          if (QB_STATUS_PILLS[inner]) {
            return `<span class="qb-inline-pill ${QB_STATUS_PILLS[inner]}">${esc(inner)}</span>`;
          }
          if (QB_HUMAN_TOKENS[inner]) {
            return `<span class="qb-tok" title="${esc(inner)}">${esc(QB_HUMAN_TOKENS[inner])}</span>`;
          }
          return `<code>${esc(inner)}</code>`;
        }
        return highlightQuantText(esc(part));
      })
      .join("");
  }

  function splitMdCells(line) {
    let s = String(line || "").trim();
    if (s.startsWith("|")) s = s.slice(1);
    if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
    const cells = [];
    let cur = "";
    let inCode = false;
    for (let i = 0; i < s.length; i += 1) {
      const ch = s[i];
      if (ch === "\\" && i + 1 < s.length && s[i + 1] === "|") {
        cur += "|";
        i += 1;
        continue;
      }
      if (ch === "`") {
        inCode = !inCode;
        cur += ch;
        continue;
      }
      if (ch === "|" && !inCode) {
        cells.push(cur.trim());
        cur = "";
        continue;
      }
      cur += ch;
    }
    cells.push(cur.trim());
    return cells;
  }

  function extractPlainPreview(linesSlice) {
    for (const ln of linesSlice) {
      const t = String(ln || "").trim();
      if (!t || t.startsWith("|") || /^-{3,}$/.test(t) || /^#{1,3}\s+/.test(t)) continue;
      const cleaned = t
        .replace(/^[-*]\s+/, "")
        .replace(/^\d+\.\s+/, "")
        .replace(/^>\s?/, "")
        .replace(/\*\*/g, "")
        .replace(/`/g, "")
        .trim();
      if (cleaned) return cleaned.length > 96 ? `${cleaned.slice(0, 95)}…` : cleaned;
    }
    return "Click to expand forensic breakdown";
  }

  function renderQuantBlockLines(lines, startIdx, endIdx, skipFirstH1) {
    const out = [];
    let i = startIdx;
    let skippedH1 = !skipFirstH1;
    const isTableSep = (ln) => /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/.test(ln);

    while (i < endIdx) {
      const raw = lines[i];
      const trimmed = raw.trim();
      if (!trimmed) {
        i += 1;
        continue;
      }
      if (/^-{3,}$/.test(trimmed)) {
        out.push("<hr />");
        i += 1;
        continue;
      }
      const hMatch = trimmed.match(/^(#{1,3})\s+(.+)$/);
      if (hMatch) {
        const lvl = hMatch[1].length;
        const rawTitle = hMatch[2].trim();
        if (lvl === 1 && !skippedH1) {
          skippedH1 = true;
          i += 1;
          continue;
        }
        out.push(`<h${lvl}>${fmtQuantInline(rawTitle)}</h${lvl}>`);
        i += 1;
        continue;
      }
      if (trimmed.startsWith(">")) {
        const qLines = [];
        while (i < endIdx && lines[i].trim().startsWith(">")) {
          qLines.push(fmtQuantInline(lines[i].trim().replace(/^>\s?/, "")));
          i += 1;
        }
        out.push(`<blockquote><p>${qLines.join("<br />")}</p></blockquote>`);
        continue;
      }
      if (trimmed.includes("|") && i + 1 < endIdx && isTableSep(lines[i + 1])) {
        const headers = splitMdCells(trimmed);
        const aligns = splitMdCells(lines[i + 1]).map((sep) => {
          const t = sep.trim();
          if (t.endsWith(":") && !t.startsWith(":")) return "num";
          if (t.startsWith(":") && t.endsWith(":")) return "ctr";
          return "";
        });
        i += 2;
        const rows = [];
        while (i < endIdx && lines[i].trim().includes("|")) {
          rows.push(splitMdCells(lines[i]));
          i += 1;
        }
        const thHtml = headers
          .map((h, ci) => `<th${aligns[ci] ? ` class="${aligns[ci]}"` : ""}>${fmtQuantInline(h)}</th>`)
          .join("");
        const tbHtml = rows
          .map((r) => `<tr>${headers.map((_, ci) => `<td${aligns[ci] ? ` class="${aligns[ci]}"` : ""}>${fmtQuantInline(r[ci] ?? "")}</td>`).join("")}</tr>`)
          .join("");
        out.push(`<div class="qb-table-wrap"><table><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`);
        continue;
      }
      if (/^[-*]\s+/.test(trimmed)) {
        const items = [];
        while (i < endIdx && /^\s*[-*]\s+/.test(lines[i])) {
          const indent = lines[i].match(/^(\s*)/)[1].length;
          const content = fmtQuantInline(lines[i].trim().replace(/^[-*]\s+/, ""));
          if (indent >= 2 && items.length) {
            items[items.length - 1].children.push(content);
          } else {
            items.push({ text: content, children: [] });
          }
          i += 1;
        }
        const ulHtml = items
          .map((it) => {
            const sub = it.children.length ? `<ul>${it.children.map((c) => `<li>${c}</li>`).join("")}</ul>` : "";
            return `<li>${it.text}${sub}</li>`;
          })
          .join("");
        out.push(`<ul>${ulHtml}</ul>`);
        continue;
      }
      if (/^\d+\.\s+/.test(trimmed)) {
        const items = [];
        while (i < endIdx && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(`<li>${fmtQuantInline(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
          i += 1;
        }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      const pLines = [];
      while (
        i < endIdx &&
        lines[i].trim() &&
        !/^(#{1,3}\s+|[-*]\s+|\d+\.\s+|>|-{3,}$)/.test(lines[i].trim()) &&
        !(lines[i].includes("|") && i + 1 < endIdx && isTableSep(lines[i + 1]))
      ) {
        pLines.push(fmtQuantInline(lines[i].trim()));
        i += 1;
      }
      out.push(`<p>${pLines.join(" ")}</p>`);
    }
    return out.join("");
  }

  function renderQuantMarkdown(md) {
    const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
    const h2Indices = [];
    for (let idx = 0; idx < lines.length; idx += 1) {
      const m = lines[idx].trim().match(/^##\s+(.+)$/);
      if (m) h2Indices.push({ idx, rawTitle: m[1].trim() });
    }

    const sections = [];
    const chunks = [];
    let deepCount = 0;
    let coreWordCount = 0;

    const firstEnd = h2Indices.length ? h2Indices[0].idx : lines.length;
    if (firstEnd > 0) {
      const leadHtml = renderQuantBlockLines(lines, 0, firstEnd, true);
      if (leadHtml) chunks.push(leadHtml);
      coreWordCount += lines.slice(0, firstEnd).join(" ").trim().split(/\s+/).filter(Boolean).length;
    }

    for (let sIdx = 0; sIdx < h2Indices.length; sIdx += 1) {
      const cur = h2Indices[sIdx];
      const nextIdx = sIdx + 1 < h2Indices.length ? h2Indices[sIdx + 1].idx : lines.length;
      const secId = `qb-sec-${sections.length + 1}`;
      const cleanLabel = cur.rawTitle.replace(/\*\*/g, "").replace(/`/g, "").trim();
      const isDeep = QB_DEEP_SECTION_RE.test(cleanLabel);
      sections.push({ id: secId, label: cleanLabel, isDeep });
      const bodyHtml = renderQuantBlockLines(lines, cur.idx + 1, nextIdx, false);

      if (isDeep) {
        deepCount += 1;
        const preview = extractPlainPreview(lines.slice(cur.idx + 1, nextIdx));
        chunks.push(`
          <details class="qb-deep-card" id="${secId}">
            <summary class="qb-deep-summary">
              <span class="qb-deep-title">${esc(cleanLabel)}</span>
              <span class="qb-deep-preview">${esc(preview)}</span>
              <span class="qb-deep-chev">▸</span>
            </summary>
            <div class="qb-deep-body">${bodyHtml}</div>
          </details>`);
      } else {
        coreWordCount += lines.slice(cur.idx, nextIdx).join(" ").trim().split(/\s+/).filter(Boolean).length;
        chunks.push(`<h2 id="${secId}">${fmtQuantInline(cur.rawTitle)}</h2>${bodyHtml}`);
      }
    }

    return { html: `<div class="qb-md">${chunks.join("")}</div>`, sections, deepCount, coreWordCount };
  }

  function renderQuantExecutiveHeader(insights, dateStr, coreWordCount = 0) {
    if (!insights || !insights.session || !insights.session.trades) return "";
    const s = insights.session;
    const r = insights.rolling || {};
    const leak = insights.top_leak;
    const eng = insights.top_engine;
    const ef = insights.exit_friction || {};
    const gs = ef.green_shield || {};
    const st = ef.stall_time || {};
    const rd = (insights.regime_divergence && insights.regime_divergence.session) || {};
    const rdRoll = (insights.regime_divergence && insights.regime_divergence.rolling) || {};
    const lanes = Array.isArray(insights.lane_capture) ? insights.lane_capture : [];
    const ghost = insights.top_ghost_mvp;
    const wf = Array.isArray(insights.waterfall) ? insights.waterfall : [];
    const ops = insights.ops_health || { status: "CLEAN", badge: "Ops: System Clean", tone: "green", summary: "" };
    const frz = insights.freeze_context || {};
    const posture = Array.isArray(insights.posture_items) ? insights.posture_items : [];

    // Top Status Strip (5-Second Glance)
    const opsPillCls = ops.tone === "red" ? "pill-red" : ops.tone === "amber" ? "pill-amber" : "pill-green";
    const readMins = Math.max(1, Math.round((coreWordCount || 360) / 220));
    const statusStripHtml = `
      <div class="qb-status-strip">
        <span class="pill ${s.net_pnl_inr >= 0 ? "pill-green" : "pill-red"}">${fmtInr(s.net_pnl_inr, true)} (${s.sum_net_r >= 0 ? "+" : ""}${fmtNum(s.sum_net_r, 2)}R · PF ${s.profit_factor >= 99 ? "∞" : fmtNum(s.profit_factor, 2)})</span>
        <span class="pill ${opsPillCls}" title="${esc(ops.summary || "")}">${esc(ops.badge || "Ops: System Clean")}</span>
        ${frz.freeze_active ? `<span class="pill pill-amber">Freeze Day ${frz.session_day_num || 1} · Until ${esc(frz.code_freeze_until)}</span>` : ""}
        <span class="pill pill-muted">~${readMins} min core read</span>
      </div>`;

    // Tier-1 "One Big Thing" + "Tomorrow's Desk Posture" Callout
    const postureHtml = posture.length
      ? `<div class="qb-posture-list">${posture
          .map((item) => {
            const pCls = item.tone === "red" ? "pill-red" : item.tone === "amber" ? "pill-amber" : item.tone === "green" ? "pill-green" : "pill-muted";
            return `<div class="qb-posture-item"><span class="pill ${pCls}">${esc(item.tag)}</span><span>${highlightQuantText(esc(item.text))}</span></div>`;
          })
          .join("")}</div>`
      : "";
    const calloutHtml = insights.one_big_thing
      ? `
      <div class="qb-brief-callout">
        <div class="qb-exec-kicker">One Big Thing · Session Desk Posture</div>
        <p style="margin:6px 0 0;font-size:13px;line-height:1.55;color:var(--text)">${highlightQuantText(esc(insights.one_big_thing))}</p>
        ${postureHtml}
      </div>`
      : "";

    // Card 1: Session Verdict & Risk Curve (Real ₹ first, (%) in brackets)
    const sessAcc = s.net_pnl_inr > 0 ? "accent-green" : s.net_pnl_inr < 0 ? "accent-red" : "accent-blue";
    const ddLine = s.max_dd_inr > 0
      ? `Max DD <span class="neg">-${fmtInr(s.max_dd_inr)}</span> (${fmtNum(s.max_dd_pct_of_cap, 1)}% cap) · Peak Giveback <span class="warn">${fmtInr(s.peak_giveback_inr)}</span> (${fmtNum(s.peak_giveback_pct, 1)}%)`
      : `Top 4: <span class="${pnlCls(s.top4_net_inr)}">${fmtInr(s.top4_net_inr, true)}</span> · Rest (${s.rest_count}): <span class="${pnlCls(s.rest_net_inr)}">${fmtInr(s.rest_net_inr, true)}</span>`;

    // Card 2: Live-Slippage Stress Test (Real ₹/trade first, (%) of 1R in brackets)
    const slipAcc = s.slip_005_net_inr > 0 ? "accent-green" : s.net_pnl_inr > 0 ? "accent-amber" : "accent-red";
    const slipPill = s.slip_010_net_inr > 0
      ? `<span class="pill pill-green">Slippage-Safe</span>`
      : s.slip_005_net_inr > 0
      ? `<span class="pill pill-amber">Thin Buffer</span>`
      : `<span class="pill pill-red">Fragile Live</span>`;
    const rollSlip = r.trades
      ? `Cum (${r.trades}t): <strong class="${pnlCls(r.breakeven_slip_inr)}">${fmtInr(r.breakeven_slip_inr, true)}/t</strong> (${fmtNum(r.breakeven_slip_pct_of_1r, 1)}% of 1R) · Downside Dev ${fmtInr(s.downside_dev_inr)}`
      : `Downside Dev ${fmtInr(s.downside_dev_inr)} (${fmtNum(s.downside_dev_r, 2)}R)`;

    // Card 3: Biggest P&L Leak vs. Top Engine
    let leakMain = "No Bleeding Setup";
    let leakValHtml = `<span class="pos">₹0</span>`;
    let leakSub1 = "All session Setup × Lane pairs flat or positive.";
    let leakActionBtn = "";
    if (leak) {
      const setupLbl = humanSetup(leak.setup_reason);
      const laneLbl = LANE_SHORT[leak.lane] || leak.lane;
      leakMain = `${setupLbl} · ${laneLbl}`;
      leakValHtml = `<span class="neg">${fmtInr(leak.session_net_inr, true)}</span> <span class="qb-sub-metric">(${leak.session_trades}t · ${leak.session_exp_r >= 0 ? "+" : ""}${fmtNum(leak.session_exp_r, 2)}R)</span>`;
      leakSub1 = `Cum: ${leak.rolling_trades}t · ${fmtNum(leak.rolling_win_rate_pct, 0)}% WR · <span class="${pnlCls(leak.rolling_net_inr)}">${fmtInr(leak.rolling_net_inr, true)}</span>`;
      leakActionBtn = `<button type="button" class="qb-link-btn" data-qb-action="leak-trades" data-qb-date="${esc(dateStr)}" data-qb-lane="${esc(leak.lane)}" data-qb-query="${esc(setupLbl)}">Inspect Leak &rarr;</button>`;
    }
    const engineOrFriction = eng
      ? `Top Engine: <strong>${esc(humanSetup(eng.setup_reason))} · ${esc(LANE_SHORT[eng.lane] || eng.lane)}</strong> <span class="pos">${fmtInr(eng.session_net_inr, true)}</span> (${eng.session_wins}/${eng.session_trades}W)`
      : gs.trades > 0
      ? `Green Shield (${gs.trades}t): <span class="warn">${fmtInr(gs.giveback_inr)}</span> giveback · Net <span class="${pnlCls(gs.net_pnl_inr)}">${fmtInr(gs.net_pnl_inr, true)}</span>`
      : st.trades > 0
      ? `Stall Time (${st.trades}t): ${st.wins}W · <span class="neg">${fmtInr(st.net_pnl_inr, true)}</span>`
      : "No major exit friction detected";

    // Card 4: Market Split (NSE vs MCX), MFE Capture & Worst Tail
    const useRoll = (rd.nse_n || 0) + (rd.mcx_n || 0) === 0;
    const regObj = useRoll ? rdRoll : rd;
    const regTag = useRoll ? "Cum" : "Today";
    const regLine = (regObj.nse_n || 0) + (regObj.mcx_n || 0) > 0
      ? `Market Split (${regTag}): NSE <strong class="${pnlCls(regObj.nse_net_inr)}">${fmtInr(regObj.nse_net_inr, true)}</strong> (${regObj.nse_n || 0}t) · MCX <strong class="${pnlCls(regObj.mcx_net_inr)}">${fmtInr(regObj.mcx_net_inr, true)}</strong> (${regObj.mcx_n || 0}t)`
      : "Collecting NSE vs MCX session trades";
    const capLine = lanes.length
      ? lanes
          .map((lc) => {
            const cls = lc.capture_pct >= 50 ? "pos" : lc.capture_pct >= 25 ? "warn" : "neg";
            return `${LANE_SHORT[lc.lane] || lc.lane} <strong class="${cls}">${fmtNum(lc.capture_pct, 0)}%</strong>`;
          })
          .join(" · ")
      : "—";
    const tailOrGhost = ghost
      ? `MVP Filter: <strong>${esc(humanGate(String(ghost.tag || "").replace(/^GHOST:/, "")))}</strong> saved <span class="pos">${fmtInr(ghost.saved_inr)}</span> (${ghost.blocked_count}b)`
      : s.worst_trade_inr < 0
      ? `Worst Tail: <span class="neg">${fmtInr(s.worst_trade_inr, true)}</span> (${fmtNum(s.worst_trade_pct_of_loss, 1)}% of loss · ${fmtNum(s.worst_trade_r, 2)}R)`
      : "Zero losing trades this session";

    const wfHtml = wf.length
      ? `
      <div class="qb-waterfall-card" id="qb-sec-waterfall">
        <div class="qb-wf-head">
          <div>
            <span class="qb-exec-kicker">P&amp;L Attribution Waterfall</span>
            <span class="qb-wf-sub">From gross edge to statutory drag and implied core net (${esc(dateStr)})</span>
          </div>
          <span class="pill pill-muted">Read-Only What-If</span>
        </div>
        <div class="qb-table-wrap qb-wf-table-wrap">
          <table class="qb-wf-table">
            <thead>
              <tr>
                <th>Attribution Layer</th>
                <th>Context</th>
                <th class="num">Delta</th>
                <th class="num">Resulting Net</th>
              </tr>
            </thead>
            <tbody>
              ${wf
                .map((row) => {
                  const rowCls = row.kind === "subtotal" ? "qb-wf-subrow" : row.kind === "core" ? "qb-wf-corerow" : "";
                  const dHtml = row.delta_inr == null
                    ? `<span class="muted">—</span>`
                    : `<span class="${pnlCls(row.delta_inr)}">${fmtInr(row.delta_inr, true)}</span>`;
                  return `
                <tr class="${rowCls}">
                  <td><strong>${esc(row.label)}</strong></td>
                  <td class="muted">${esc(row.detail || "")}</td>
                  <td class="num">${dHtml}</td>
                  <td class="num ${pnlCls(row.running_inr)}"><strong>${fmtInr(row.running_inr, true)}</strong></td>
                </tr>`;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      </div>`
      : "";

    return `
      <div class="qb-exec-wrap" id="qb-exec-top">
        ${statusStripHtml}
        ${calloutHtml}
        <div class="qb-exec-grid">
          <div class="qb-exec-card ${sessAcc}">
            <div class="qb-exec-top">
              <span class="qb-exec-kicker">Session Verdict &amp; Risk</span>
              <span class="pill ${s.net_pnl_inr >= 0 ? "pill-green" : "pill-red"}">PF ${s.profit_factor >= 99 ? "∞" : fmtNum(s.profit_factor, 2)}</span>
            </div>
            <div class="qb-exec-val ${pnlCls(s.net_pnl_inr)}">${fmtInr(s.net_pnl_inr, true)} <span class="qb-sub-metric">(${s.sum_net_r >= 0 ? "+" : ""}${fmtNum(s.sum_net_r, 2)}R · ${fmtNum(s.win_rate_pct, 1)}% WR)</span></div>
            <div class="qb-exec-meta">${s.trades}t (${s.wins}W/${s.losses}L) · Fees <strong>${fmtInr(s.charges_inr)}</strong> (${fmtNum(s.fee_drag_pct, 1)}% of gross)</div>
            <div class="qb-exec-foot">
              <span>${ddLine}</span>
              <button type="button" class="qb-link-btn" data-qb-action="session-trades" data-qb-date="${esc(dateStr)}">Filter Trades &rarr;</button>
            </div>
          </div>

          <div class="qb-exec-card ${slipAcc}">
            <div class="qb-exec-top">
              <span class="qb-exec-kicker">Live-Slippage Stress Test</span>
              ${slipPill}
            </div>
            <div class="qb-exec-val ${pnlCls(s.breakeven_slip_inr)}">${fmtInr(s.breakeven_slip_inr, true)}/t <span class="qb-sub-metric">(${fmtNum(s.breakeven_slip_pct_of_1r, 1)}% of 1R · ${s.breakeven_slip_r >= 0 ? "+" : ""}${fmtNum(s.breakeven_slip_r, 2)}R)</span></div>
            <div class="qb-exec-meta">At -0.05R/t: <strong class="${pnlCls(s.slip_005_net_inr)}">${fmtInr(s.slip_005_net_inr, true)}</strong> · At -0.10R/t: <strong class="${pnlCls(s.slip_010_net_inr)}">${fmtInr(s.slip_010_net_inr, true)}</strong></div>
            <div class="qb-exec-foot"><span>${rollSlip}</span></div>
          </div>

          <div class="qb-exec-card ${leak ? "accent-red" : "accent-green"}">
            <div class="qb-exec-top">
              <span class="qb-exec-kicker">Top Leak vs. Top Engine</span>
              <span class="pill ${leak ? "pill-red" : "pill-green"}">${leak ? "Monitor" : "Clean"}</span>
            </div>
            <div class="qb-exec-val">${leakValHtml}</div>
            <div class="qb-exec-meta"><strong>${esc(leakMain)}</strong> · ${leakSub1}</div>
            <div class="qb-exec-foot">
              <span>${engineOrFriction}</span>
              ${leakActionBtn}
            </div>
          </div>

          <div class="qb-exec-card accent-blue">
            <div class="qb-exec-top">
              <span class="qb-exec-kicker">Regime, Capture &amp; Tail</span>
              <span class="pill pill-blue">Edge ${fmtNum(s.edge_ratio, 2)}x</span>
            </div>
            <div class="qb-exec-meta" style="margin-top:2px">${regLine}</div>
            <div class="qb-exec-meta">Capture: ${capLine}</div>
            <div class="qb-exec-foot">
              <span>${tailOrGhost}</span>
              <button type="button" class="qb-link-btn" data-qb-action="analytics">Analytics &rarr;</button>
            </div>
          </div>
        </div>
        ${wfHtml}
      </div>`;
  }

  function updateForensicsToggleBtn() {
    const btn = $("btnToggleQuantForensics");
    const body = $("quantBriefBody");
    if (!btn || !body) return;
    const cards = Array.from(body.querySelectorAll("details.qb-deep-card"));
    if (!cards.length) {
      btn.classList.add("hidden");
      return;
    }
    const allOpen = cards.every((d) => d.open);
    btn.textContent = allOpen ? `Collapse Forensics (${cards.length})` : `Expand Forensics (${cards.length})`;
    btn.classList.remove("hidden");
  }

  function renderQuantBriefNav(sections, hasExecHeader) {
    const nav = $("quantBriefNav");
    if (!nav) return;
    const pills = [];
    if (hasExecHeader) pills.push({ id: "qb-exec-top", label: "Scorecard", isDeep: false });
    (sections || []).forEach((s) => {
      const shortLbl = s.label.length > 28 ? `${s.label.slice(0, 27)}…` : s.label;
      pills.push({ id: s.id, label: shortLbl, isDeep: Boolean(s.isDeep) });
    });
    if (pills.length <= 1) {
      nav.classList.add("hidden");
      nav.innerHTML = "";
      return;
    }
    nav.innerHTML = pills
      .map((p, idx) => `<button type="button" class="qb-nav-pill${idx === 0 ? " active" : ""}" data-qb-jump="${esc(p.id)}">${esc(p.label)}</button>`)
      .join("");
    nav.classList.remove("hidden");
    nav.querySelectorAll("[data-qb-jump]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = document.getElementById(btn.dataset.qbJump);
        if (target) {
          if (target.tagName === "DETAILS") {
            target.open = true;
            updateForensicsToggleBtn();
          }
          target.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        nav.querySelectorAll(".qb-nav-pill").forEach((b) => b.classList.toggle("active", b === btn));
      });
    });
  }

  function renderQuantBriefBanner(qb) {
    const bar = $("quantBriefBanner");
    const tabBtn = $("btnOpenQuantBrief");
    const tabDot = $("qbTabDot");
    activeQuantBrief = qb || null;
    const dismissed = getDismissedBriefKeys();
    const isAvailable = Boolean(qb && qb.available);
    const isUnread = Boolean(isAvailable && qb.unread && !(qb.version_key && dismissed.has(String(qb.version_key))));

    if (tabBtn) {
      tabBtn.classList.toggle("qb-tab-unread", isUnread);
      tabBtn.title = isAvailable
        ? `Open Quant Brief (${qb.date || "latest"}) — Shortcut: B`
        : "No Quant Brief generated yet";
    }
    if (tabDot) tabDot.classList.toggle("hidden", !isUnread);

    if (!bar) return;
    if (!isUnread) {
      bar.classList.add("hidden");
      return;
    }
    if ($("quantBriefPill")) $("quantBriefPill").textContent = `QUANT BRIEF · ${qb.date || ""}`;
    if ($("quantBriefBannerText")) {
      const suffix = qb.updated_at ? ` · Updated ${qb.updated_at}` : "";
      $("quantBriefBannerText").textContent = `${qb.title || "Nightly Quant Brief"}${suffix}`;
    }
    bar.classList.remove("hidden");
  }

  async function dismissQuantBrief(versionKey) {
    const vk = String(versionKey || (activeQuantBrief && activeQuantBrief.version_key) || openBriefVersionKey || "").trim();
    if (!vk) return;
    try {
      await apiJson("/api/quant-brief/dismiss", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Titanium-Action": "quant_brief" },
        body: JSON.stringify({ version_key: vk }),
      });
      if ($("quantBriefBanner")) $("quantBriefBanner").classList.add("hidden");
      if ($("qbTabDot")) $("qbTabDot").classList.add("hidden");
      if ($("btnOpenQuantBrief")) $("btnOpenQuantBrief").classList.remove("qb-tab-unread");
      if (activeQuantBrief && activeQuantBrief.version_key === vk) {
        activeQuantBrief.unread = false;
      }
    } catch (err) {
      showToast(`Failed to dismiss Quant Brief: ${err.message || "server error"}`);
    }
  }

  async function openQuantBriefModal(dateStr = "") {
    const modal = $("quantBriefModal");
    const backdrop = $("quantBriefBackdrop");
    const body = $("quantBriefBody");
    if (!modal || !backdrop || !body) return;
    quantBriefOpen = true;
    backdrop.classList.remove("hidden");
    modal.classList.remove("hidden");
    if ($("quantBriefNav")) $("quantBriefNav").classList.add("hidden");
    if ($("btnToggleQuantForensics")) $("btnToggleQuantForensics").classList.add("hidden");
    body.innerHTML = `<div class="empty-cell">Loading Quant Brief…</div>`;
    try {
      const qs = dateStr ? `?date=${encodeURIComponent(dateStr)}` : "";
      const data = await apiJson(`/api/quant-brief${qs}`);
      if (!dateStr && data.version_key) openBriefVersionKey = data.version_key;
      openBriefRawMarkdown = data.markdown || "";
      if ($("quantBriefModalTitle")) $("quantBriefModalTitle").textContent = data.title || `Quant Brief — ${data.date || ""}`;
      if ($("quantBriefModalMeta")) {
        $("quantBriefModalMeta").textContent = `Session ${data.date || "—"} · Updated ${data.updated_at || "—"} · Re-open anytime via Quant Brief, ⌘K, or shortcut B.`;
      }
      const sel = $("quantBriefDateSelect");
      if (sel) {
        const dates = Array.isArray(data.available_dates) ? data.available_dates : [];
        if (dates.length > 1) {
          sel.innerHTML = dates.map((d) => `<option value="${esc(d)}"${d === data.date ? " selected" : ""}>${esc(d)}</option>`).join("");
          sel.classList.remove("hidden");
        } else {
          sel.classList.add("hidden");
        }
      }
      const rendered = renderQuantMarkdown(openBriefRawMarkdown);
      const execHtml = renderQuantExecutiveHeader(data.insights, data.date || "", rendered.coreWordCount);
      body.innerHTML = execHtml + rendered.html;
      renderQuantBriefNav(rendered.sections, Boolean(execHtml));
      updateForensicsToggleBtn();
      body.querySelectorAll("details.qb-deep-card").forEach((d) => {
        d.addEventListener("toggle", updateForensicsToggleBtn);
      });
      body.querySelectorAll("[data-qb-action]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const act = btn.dataset.qbAction;
          const dt = btn.dataset.qbDate || "";
          closeAndDismissQuantBrief();
          if (act === "session-trades" && dt) {
            applyTradePreset({ range: "CUSTOM", from: dt, to: dt });
          } else if (act === "leak-trades") {
            applyTradePreset({
              range: dt ? "CUSTOM" : "ALL",
              from: dt,
              to: dt,
              lane: btn.dataset.qbLane || "ALL",
              query: btn.dataset.qbQuery || "",
            });
          } else if (act === "analytics") {
            switchTab("analytics");
          }
        });
      });
      body.scrollTop = 0;
    } catch (err) {
      openBriefRawMarkdown = "";
      body.innerHTML = `<div class="empty-cell neg">Failed to load Quant Brief: ${esc(err.message)}</div>`;
    }
  }

  function closeAndDismissQuantBrief() {
    quantBriefOpen = false;
    if ($("quantBriefBackdrop")) $("quantBriefBackdrop").classList.add("hidden");
    if ($("quantBriefModal")) $("quantBriefModal").classList.add("hidden");
    const vk = (activeQuantBrief && activeQuantBrief.version_key) || openBriefVersionKey;
    dismissQuantBrief(vk);
  }

  if ($("btnOpenQuantBrief")) {
    $("btnOpenQuantBrief").addEventListener("click", () => openQuantBriefModal());
  }
  if ($("btnToggleQuantForensics")) {
    $("btnToggleQuantForensics").addEventListener("click", () => {
      const body = $("quantBriefBody");
      if (!body) return;
      const cards = Array.from(body.querySelectorAll("details.qb-deep-card"));
      if (!cards.length) return;
      const shouldOpen = !cards.every((d) => d.open);
      cards.forEach((d) => {
        d.open = shouldOpen;
      });
      updateForensicsToggleBtn();
    });
  }
  if ($("btnCopyQuantBrief")) {
    $("btnCopyQuantBrief").addEventListener("click", async () => {
      if (!openBriefRawMarkdown) return;
      try {
        await navigator.clipboard.writeText(openBriefRawMarkdown);
        showToast("Quant Brief Markdown copied to clipboard.");
      } catch (_) {
        showToast("Clipboard permission blocked.");
      }
    });
  }
  if ($("quantBriefBanner")) {
    $("quantBriefBanner").addEventListener("click", (e) => {
      if (e.target && e.target.closest && e.target.closest("#btnQuantBriefBannerClose")) return;
      openQuantBriefModal();
    });
    $("quantBriefBanner").addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openQuantBriefModal();
      }
    });
  }
  if ($("btnQuantBriefBannerClose")) {
    $("btnQuantBriefBannerClose").addEventListener("click", (e) => {
      e.stopPropagation();
      dismissQuantBrief(activeQuantBrief && activeQuantBrief.version_key);
    });
  }
  if ($("btnCloseQuantBrief")) {
    $("btnCloseQuantBrief").addEventListener("click", closeAndDismissQuantBrief);
  }
  if ($("quantBriefBackdrop")) {
    $("quantBriefBackdrop").addEventListener("click", closeAndDismissQuantBrief);
  }
  if ($("quantBriefDateSelect")) {
    $("quantBriefDateSelect").addEventListener("change", (e) => {
      if (e.target.value) openQuantBriefModal(e.target.value);
    });
  }

  function inspectAnalyticsLane(laneKey) {
    const lk = laneKey || "ALL";
    edgeLane = lk;
    edgeExpandedKey = "";
    document.querySelectorAll("#edgeLaneFilter .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.elane === lk);
    });
    switchTab("analytics");
    const target = $("edgeLaneFilter");
    if (target) {
      requestAnimationFrame(() => target.scrollIntoView({ behavior: "smooth", block: "center" }));
    }
  }

  async function loadActionPlan(silent = false) {
    try {
      const qs = buildAdvisorQuery(activeActionLane);
      cachedActionPayload = await apiJson(`/api/advisor${qs}`);
      renderActionPlan(cachedActionPayload);
    } catch (err) {
      if (!silent) showToast(err.message);
    }
  }

  document.querySelectorAll("#actionUrgencyPills .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#actionUrgencyPills .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeActionUrgency = btn.dataset.urg;
      renderActionPlan(cachedActionPayload);
    });
  });

  document.querySelectorAll("#actionLaneFilter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#actionLaneFilter .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeActionLane = btn.dataset.lane;
      loadActionPlan();
    });
  });

  // =========================================================================
  // TAB 6B: SKIPPED SETUPS LOG (INSTANT SESSION & OUTCOME PILLS)
  // =========================================================================
  let activeGateFunnelScope = "BLOCKED";

  function renderGateDecisions() {
    if (!cachedGatePayload) return;
    const q = ($("gateSearch").value || "").trim().toUpperCase();
    const pill = $("gateReasonFilterPill");
    if (pill) {
      if (activeGateReason) {
        pill.textContent = `Rule: ${humanGate(activeGateReason)} ×`;
        pill.classList.remove("hidden");
      } else {
        pill.classList.add("hidden");
      }
    }
    const symPill = $("gateSymbolFilterPill");
    if (symPill) {
      if (activeGateSymbol) {
        symPill.textContent = `Symbol: ${activeGateSymbol} ×`;
        symPill.classList.remove("hidden");
      } else {
        symPill.classList.add("hidden");
      }
    }
    const decs = (cachedGatePayload.decisions || []).filter((x) => {
      if (activeGateStatus === "BLOCKED") {
        if (x.status !== "REJECTED_RISK" && x.status !== "REJECTED_ELIGIBILITY") return false;
      } else if (activeGateStatus !== "ALL" && x.status !== activeGateStatus) {
        return false;
      }
      if (activeGateReason && String(x.reason_code || "") !== activeGateReason) return false;
      if (activeGateSymbol && String(x.symbol || "").toUpperCase() !== activeGateSymbol) return false;
      if (!q) return true;
      return (
        String(x.symbol || "").toUpperCase().includes(q) ||
        String(x.reason_code || "").toUpperCase().includes(q) ||
        humanGate(x.reason_code).toUpperCase().includes(q)
      );
    });
    $("gateLogBody").innerHTML = decs.length
      ? decs
          .map((x) => {
            const sCls = x.status === "SIGNAL_QUEUED" ? "pill-green" : x.status === "REJECTED_RISK" ? "pill-red" : "pill-muted";
            return `
          <tr>
            <td>${esc(fmtTime(x.ts))}</td>
            <td class="muted">${esc(LANE_SHORT[x.lane] || x.lane)}</td>
            <td><strong>${esc(x.symbol)}</strong></td>
            <td><span class="pill ${sCls}">${esc(String(x.status || "").replaceAll("_", " "))}</span></td>
            <td title="${esc(x.reason_code)}">${esc(humanGate(x.reason_code))}</td>
            <td class="muted">${esc(x.detail || "—")}</td>
          </tr>`;
          })
          .join("")
      : `<tr><td colspan="6" class="empty-cell">No matching decisions.</td></tr>`;
  }

  function renderGateFunnelRows() {
    const funnel = (cachedGatePayload && cachedGatePayload.funnel) || {};
    const items =
      activeGateFunnelScope === "BLOCKED"
        ? (funnel.blocked_funnel || funnel.funnel || [])
        : (funnel.funnel || []);
    const totalBlocks = items.reduce((a, x) => a + Number(x.count || 0), 0) || 1;
    $("gateFunnelBody").innerHTML = items.length
      ? items
          .map(
            (x, idx) => `
          <tr class="clickable ${activeGateReason === x.reason ? "gate-row-active" : ""}" data-gate-reason="${esc(x.reason)}" title="Click to filter Decision Audit Trail by ${esc(x.reason)}">
            <td class="muted">${idx + 1}</td>
            <td><strong title="${esc(x.reason)}">${esc(humanGate(x.reason))}</strong></td>
            <td class="num">${x.count}</td>
            <td class="num muted">${fmtNum((Number(x.count || 0) / totalBlocks) * 100, 1)}%</td>
          </tr>`
          )
          .join("")
      : `<tr><td colspan="4" class="empty-cell">No skipped setups recorded for this date.</td></tr>`;
    document.querySelectorAll("[data-gate-reason]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const rsn = tr.dataset.gateReason;
        activeGateReason = activeGateReason === rsn ? "" : rsn;
        renderGateFunnelRows();
        renderGateDecisions();
      });
    });
  }

  function renderSymbolBlockRows() {
    const funnel = (cachedGatePayload && cachedGatePayload.funnel) || {};
    const sm = funnel.symbol_matrix || [];
    $("symbolBlockBody").innerHTML = sm.length
      ? sm
          .map((r) => {
            const symUp = String(r.symbol || "").toUpperCase();
            return `
          <tr class="clickable ${activeGateSymbol === symUp ? "gate-row-active" : ""}" data-gate-symbol="${esc(symUp)}" title="Click to filter Decision Audit Trail by ${esc(r.symbol)}">
            <td><strong>${esc(r.symbol)}</strong></td>
            <td class="num">${r.total_blocks}</td>
            <td><span class="pill pill-muted" title="${esc(r.top_reason)}">${esc(humanGate(r.top_reason))}</span></td>
            <td class="num">${r.top_count}</td>
          </tr>`;
          })
          .join("")
      : `<tr><td colspan="4" class="empty-cell">No blocked symbols yet.</td></tr>`;
    document.querySelectorAll("[data-gate-symbol]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const sym = tr.dataset.gateSymbol;
        activeGateSymbol = activeGateSymbol === sym ? "" : sym;
        renderSymbolBlockRows();
        renderGateDecisions();
      });
    });
  }

  async function loadGates() {
    try {
      const data = await apiJson(`/api/gates${activeGateDate ? `?date=${encodeURIComponent(activeGateDate)}` : ""}`);
      cachedGatePayload = data;
      activeGateReason = "";
      activeGateSymbol = "";

      const dates = (data.available_dates || []).slice(0, 5);
      $("gateDatePills").innerHTML =
        `<button class="seg-btn ${activeGateDate === "" ? "active" : ""}" data-gdate="">Latest</button>` +
        dates
          .map(
            (dt) =>
              `<button class="seg-btn ${activeGateDate === dt ? "active" : ""}" data-gdate="${esc(dt)}">${esc(dt.slice(5))}</button>`
          )
          .join("");
      document.querySelectorAll("#gateDatePills .seg-btn").forEach((b) => {
        b.addEventListener("click", () => {
          activeGateDate = b.dataset.gdate;
          loadGates();
        });
      });

      const funnel = data.funnel || {};
      const shownEv = (data.decisions || []).length;
      const totalEv = Number(data.total_decisions ?? funnel.total_events ?? shownEv);
      $("gateTotalPill").textContent = totalEv > shownEv ? `${totalEv} events (showing latest ${shownEv})` : `${totalEv} events`;
      renderGateFunnelRows();
      renderSymbolBlockRows();
      renderGateDecisions();
    } catch (err) {
      showToast(err.message);
    }
  }

  document.querySelectorAll("#gateStatusPills .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#gateStatusPills .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      activeGateStatus = b.dataset.gstatus;
      renderGateDecisions();
    });
  });
  document.querySelectorAll("#gateFunnelScope .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#gateFunnelScope .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      activeGateFunnelScope = b.dataset.fscope;
      renderGateFunnelRows();
    });
  });
  $("gateSearch").addEventListener("input", renderGateDecisions);
  if ($("gateReasonFilterPill")) {
    $("gateReasonFilterPill").addEventListener("click", () => {
      activeGateReason = "";
      renderGateFunnelRows();
      renderGateDecisions();
    });
  }
  if ($("gateSymbolFilterPill")) {
    $("gateSymbolFilterPill").addEventListener("click", () => {
      activeGateSymbol = "";
      renderSymbolBlockRows();
      renderGateDecisions();
    });
  }
  if ($("shadowGuideToggle")) {
    $("shadowGuideToggle").addEventListener("click", () => {
      const body = $("shadowGuideBody");
      const chev = $("shadowGuideChevron");
      if (!body) return;
      const isHidden = body.classList.toggle("hidden");
      $("shadowGuideToggle").setAttribute("aria-expanded", String(!isHidden));
      if (chev) chev.textContent = isHidden ? "▾" : "▴";
    });
  }
  if ($("gonogoToggle")) {
    $("gonogoToggle").addEventListener("click", () => {
      const body = $("gonogoBodyWrap");
      const chev = $("gonogoChevron");
      if (!body) return;
      const isHidden = body.classList.toggle("hidden");
      $("gonogoToggle").setAttribute("aria-expanded", String(!isHidden));
      if (chev) chev.textContent = isHidden ? "▾" : "▴";
    });
  }
  if ($("feedHealthAlertPill")) {
    $("feedHealthAlertPill").addEventListener("click", () => {
      activeSettingsSub = "ops";
      switchTab("settings", false);
    });
  }

  // =========================================================================
  // TAB 6A & 6C: PARAMETER EDITOR, CHECKPOINTS & SYSTEM LOGS
  // =========================================================================
  const SCALAR_LABELS = {
    ACCOUNT_CAPITAL_RS: "Account Capital (₹)",
    ACCOUNT_MAX_DAILY_LOSS_PCT: "Account Max Daily Loss (% of Rolling Capital)",
    ACCOUNT_MAX_DAILY_LOSS_RS: "Account Max Daily Loss (₹)",
    PROFIT_LOCK_CONFIRM_TICKS: "Profit-Lock Confirm Ticks",
    OPT_STOP_DEEP_BREACH_R: "Deep SL Bypass (R)",
    MAX_FRICTION_SPREAD_R: "Max Friction Spread (R)",
    MAX_FRICTION_FEE_R: "Max Friction Fee (R)",
    MAX_FRICTION_TOTAL_R: "Max Friction Total (R)",
    SHADOW_GHOST_LAB_ENABLED: "Filter Impact Tracker",
  };

  let activeFreezeUntil = "";
  let focusDiffTimer = null;

  function currentServerDate() {
    const ts = state && typeof state.server_ts === "string" ? state.server_ts : "";
    return ts.length >= 10 ? ts.slice(0, 10) : isoDateOffset(0);
  }

  function isFreezeActive() {
    if (state && typeof state.freeze_active === "boolean" && state.code_freeze_until === activeFreezeUntil) {
      return state.freeze_active;
    }
    return Boolean(activeFreezeUntil && activeFreezeUntil >= currentServerDate());
  }

  function applyFreezeLockUI() {
    const frozen = isFreezeActive();
    const secs = $("wbSections");
    if (secs) secs.classList.toggle("wb-frozen", frozen);

    const freezeEl = $("wbFreezeBanner");
    if (freezeEl) {
      if (frozen) {
        freezeEl.innerHTML = `<span><strong>Observation Freeze Active</strong> — Dashboard parameter saves &amp; rollbacks are locked through <strong>${esc(activeFreezeUntil)}</strong> (manual edits to <code>trading_params.py</code> remain unaffected).</span><span class="pill pill-amber">Locked until ${esc(activeFreezeUntil)}</span>`;
        freezeEl.classList.remove("hidden");
      } else {
        freezeEl.classList.add("hidden");
        freezeEl.innerHTML = "";
      }
    }

    const noteEl = $("wbCheckpointNote");
    if (noteEl) noteEl.disabled = frozen;
    const saveBtn = $("btnSaveParams");
    if (saveBtn) {
      saveBtn.disabled = frozen;
      saveBtn.title = frozen ? `Locked during Observation Freeze until ${activeFreezeUntil}` : "";
    }
    const saveRestartBtn = $("btnSaveRestart");
    if (saveRestartBtn) {
      saveRestartBtn.disabled = frozen;
      saveRestartBtn.title = frozen ? `Locked during Observation Freeze until ${activeFreezeUntil}` : "";
    }

    const focusSave = $("btnFocusSave");
    if (focusSave) {
      focusSave.disabled = frozen;
      focusSave.title = frozen ? `Locked during Observation Freeze until ${activeFreezeUntil}` : "";
    }
    const focusSaveRestart = $("btnFocusSaveRestart");
    if (focusSaveRestart) {
      focusSaveRestart.disabled = frozen;
      focusSaveRestart.title = frozen ? `Locked during Observation Freeze until ${activeFreezeUntil}` : "";
    }
    document.querySelectorAll("#wbFocusBanner .wb-focus-input").forEach((el) => {
      el.disabled = frozen;
    });

    document.querySelectorAll("[data-rollback-id]").forEach((btn) => {
      btn.disabled = frozen;
      btn.title = frozen ? `Rollback locked during Observation Freeze until ${activeFreezeUntil}` : "";
    });

    document.querySelectorAll("#wbSections input, #wbSections select").forEach((el) => {
      el.disabled = frozen || Boolean(el.closest(".wb-focus-locked"));
    });
    document.querySelectorAll("#wbSections .wb-undo-btn").forEach((btn) => {
      btn.disabled = frozen || Boolean(btn.closest(".wb-focus-locked"));
    });
  }

  function findFocusInputs(secId, card, fieldKey) {
    if (!fieldKey) return [];
    if (secId === "profiles") {
      if (card.target_profile) {
        return Array.from(
          document.querySelectorAll(
            `[data-wb-profile="${CSS.escape(card.target_profile)}"][data-wb-field="${CSS.escape(fieldKey)}"]`
          )
        );
      }
      return Array.from(document.querySelectorAll(`[data-wb-profile][data-wb-field="${CSS.escape(fieldKey)}"]`));
    }
    if (secId === "filters") {
      if (String(fieldKey).includes(":")) {
        const [pk, fn] = String(fieldKey).split(":");
        return Array.from(
          document.querySelectorAll(
            `[data-wb-filter-profile="${CSS.escape(pk)}"][data-wb-filter-name="${CSS.escape(fn)}"]`
          )
        );
      }
      return Array.from(document.querySelectorAll(`[data-wb-filter="${CSS.escape(fieldKey)}"]`));
    }
    if (secId === "global") {
      return Array.from(document.querySelectorAll(`[data-wb-scalar="${CSS.escape(fieldKey)}"]`));
    }
    return [];
  }

  async function refreshFocusDiff() {
    const pre = $("wbFocusDiffPre");
    const meta = $("wbFocusDiffMeta");
    if (!pre) return;
    try {
      const res = await apiJson("/api/params/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Titanium-Action": "params" },
        body: JSON.stringify(collectWorkbenchPayload()),
      });
      pre.textContent = res.has_changes ? res.diff : "No changes compared to current trading_params.py.";
      if (meta) meta.textContent = res.has_changes ? "Ready to apply" : "Matches current config";
    } catch (err) {
      pre.textContent = `Preview failed: ${err.message}`;
      if (meta) meta.textContent = "Error";
    }
  }

  function scheduleFocusDiff() {
    clearTimeout(focusDiffTimer);
    focusDiffTimer = setTimeout(refreshFocusDiff, 180);
  }

  function clearWorkbenchFocus(revertChanges = true) {
    activeWorkbenchFocus = null;
    if (revertChanges) {
      document.querySelectorAll("#wbSections input, #wbSections select").forEach((el) => {
        if (el.dataset.origVal !== undefined && String(el.value) !== String(el.dataset.origVal)) {
          el.value = el.dataset.origVal;
          el.dispatchEvent(new Event("change"));
        }
      });
    }
    const banner = $("wbFocusBanner");
    if (banner) {
      banner.classList.add("hidden");
      banner.innerHTML = "";
    }
    const secs = $("wbSections");
    if (secs) secs.classList.remove("wb-focus-active");
    document.querySelectorAll(".wb-section-focused").forEach((el) => el.classList.remove("wb-section-focused"));
    document.querySelectorAll(".wb-focused-box").forEach((el) => el.classList.remove("wb-focused-box"));
    document.querySelectorAll(".field-focused").forEach((el) => el.classList.remove("field-focused"));
    document.querySelectorAll(".wb-focus-locked").forEach((el) => el.classList.remove("wb-focus-locked"));
    applyFreezeLockUI();
  }

  function applyWorkbenchFocus(card) {
    if (!card) return;
    const secs = $("wbSections");
    const banner = $("wbFocusBanner");
    if (!secs || !banner) return;

    secs.classList.add("wb-focus-active");
    document.querySelectorAll(".wb-section-focused").forEach((el) => el.classList.remove("wb-section-focused"));
    document.querySelectorAll(".wb-focused-box").forEach((el) => el.classList.remove("wb-focused-box"));
    document.querySelectorAll(".field-focused").forEach((el) => el.classList.remove("field-focused"));
    document.querySelectorAll(".wb-focus-locked").forEach((el) => el.classList.remove("wb-focus-locked"));

    const secId = card.workbench_section || "profiles";
    const targetSec = document.getElementById(`wb-${secId}`);
    if (targetSec) {
      setWbBlockOpen(targetSec, true);
      targetSec.classList.add("wb-section-focused");
    }

    const changes = Array.isArray(card.changes) ? card.changes : [];
    const targetFieldSet = new Set(Array.isArray(card.target_fields) ? card.target_fields : []);
    changes.forEach((ch) => {
      if (ch && ch.field_key) targetFieldSet.add(ch.field_key);
    });
    const targetFields = Array.from(targetFieldSet);

    if (secId === "profiles") {
      if (card.target_profile) {
        const profEl = document.querySelector(`[data-profile-card="${CSS.escape(card.target_profile)}"]`);
        if (profEl) {
          profEl.classList.add("wb-focused-box");
          targetFields.forEach((fn) => {
            const row = profEl.querySelector(`[data-field-row="${CSS.escape(fn)}"]`);
            if (row) row.classList.add("field-focused");
          });
        }
      } else {
        document.querySelectorAll("#wbProfilesGrid .wb-profile-card").forEach((profEl) => {
          profEl.classList.add("wb-focused-box");
          targetFields.forEach((fn) => {
            const row = profEl.querySelector(`[data-field-row="${CSS.escape(fn)}"]`);
            if (row) row.classList.add("field-focused");
          });
        });
      }
    } else if (secId === "filters" && card.target_filter) {
      const fCard = document.querySelector(`[data-filter-row="${CSS.escape(card.target_filter)}"]`);
      if (fCard) {
        fCard.classList.add("wb-focused-box");
        const keysToFocus = targetFields.length ? targetFields : [card.target_filter];
        keysToFocus.forEach((fk) => {
          if (String(fk).includes(":")) {
            const row = fCard.querySelector(`[data-filter-lane-field="${CSS.escape(fk)}"]`);
            if (row) row.classList.add("field-focused");
          } else {
            const row = fCard.querySelector(`[data-filter-field="${CSS.escape(fk)}"]`);
            if (row) row.classList.add("field-focused");
          }
        });
      }
    } else if (secId === "global" && targetFields.length) {
      targetFields.forEach((fn) => {
        const sRow = document.querySelector(`[data-scalar-row="${CSS.escape(fn)}"]`);
        if (sRow) {
          sRow.classList.add("wb-focused-box", "field-focused");
        }
      });
    }

    // Gray out & disable every non-focused field row across all sections (including inside the focused lane card)
    document.querySelectorAll("#wbSections .field-row").forEach((row) => {
      if (!row.classList.contains("field-focused")) {
        row.classList.add("wb-focus-locked");
      }
    });

    // Bind matching inputs read-only (U3: never silently auto-mutate live config inputs on navigation)
    const editableBindings = [];
    changes.forEach((ch, idx) => {
      if (!ch || !ch.field_key || ch.proposed_value === undefined || ch.proposed_value === null) return;
      const inputs = findFocusInputs(secId, card, ch.field_key);
      if (!inputs.length) return;
      editableBindings.push({ idx, ch, inputs });
    });

    const actCls =
      card.action === "ANOMALY" ? "pill-red" : card.action === "CHANGE" ? "pill-amber" : "pill-blue";
    const changeTableHtml = changes.length
      ? `<table class="change-table" style="margin-top:8px">
          <thead><tr><th>Parameter</th><th>Current</th><th>Proposed Value</th></tr></thead>
          <tbody>${changes
            .map((ch, idx) => {
              const bind = editableBindings.find((b) => b.idx === idx);
              let propCell = `<span class="change-new">${esc(ch.proposed)}</span>`;
              if (bind) {
                const sample = bind.inputs[0];
                if (sample.tagName === "SELECT") {
                  const optsHtml = Array.from(sample.options)
                    .map(
                      (opt) =>
                        `<option value="${esc(opt.value)}" ${String(opt.value) === String(ch.proposed_value) ? "selected" : ""}>${esc(opt.textContent)}</option>`
                    )
                    .join("");
                  propCell = `<div class="wb-focus-prop-wrap"><select class="input wb-focus-input" data-focus-idx="${idx}">${optsHtml}</select><span class="change-new">${esc(ch.proposed)}</span></div>`;
                } else {
                  propCell = `<div class="wb-focus-prop-wrap"><input class="input wb-focus-input" type="number" step="any" data-focus-idx="${idx}" value="${esc(ch.proposed_value)}" /><span class="change-new">${esc(ch.proposed)}</span></div>`;
                }
              }
              return `<tr>
                <td class="change-param">${esc(ch.param)}</td>
                <td class="change-cur">${esc(ch.current)}</td>
                <td>${propCell}</td>
              </tr>`;
            })
            .join("")}</tbody>
        </table>`
      : "";

    const frozen = isFreezeActive();
    const statusNoteHtml = frozen
      ? `<span class="pill pill-amber">Observation Freeze · Locked until ${esc(activeFreezeUntil)}</span>`
      : `<span class="muted">Auto-populated below · Edit values here or save directly.</span>`;

    const ruleText = card.rule_summary || card.detail || "";
    banner.innerHTML = `
      <div class="wb-focus-banner-head">
        <div class="wb-focus-banner-title">
          <span class="pill ${actCls}">Rule to Apply · ${esc(card.scope || "Settings")}</span>
          <strong>${esc(card.headline || "Focused Parameter")}</strong>
        </div>
        <button class="btn btn-ghost btn-sm" id="btnClearWbFocus">Clear Focus (Show All)</button>
      </div>
      <div class="wb-focus-banner-desc">${esc(ruleText)}</div>
      ${changeTableHtml}
      <div class="wb-focus-diff-box">
        <div class="wb-focus-diff-head">
          <span>Live Preview Diff · trading_params.py</span>
          <span id="wbFocusDiffMeta">Computing…</span>
        </div>
        <pre class="wb-focus-diff-pre" id="wbFocusDiffPre">Computing diff…</pre>
      </div>
      <div class="wb-focus-actions">
        <div>${statusNoteHtml}</div>
        <div class="wb-focus-actions-right">
          <button class="btn btn-primary btn-sm" id="btnFocusSave">Save &amp; Reload</button>
          <button class="btn btn-ghost btn-sm" id="btnFocusSaveRestart">Save &amp; Restart</button>
        </div>
      </div>`;
    banner.classList.remove("hidden");

    const clearBtn = $("btnClearWbFocus");
    if (clearBtn) clearBtn.addEventListener("click", () => clearWorkbenchFocus(true));

    // Bidirectional sync between inline Focus inputs and underlying workbench inputs
    editableBindings.forEach(({ idx, inputs }) => {
      const fEl = banner.querySelector(`[data-focus-idx="${idx}"]`);
      if (!fEl) return;
      const pushToUnderlying = () => {
        inputs.forEach((inp) => {
          if (String(inp.value) !== String(fEl.value)) {
            inp.value = fEl.value;
            inp.dispatchEvent(new Event("change"));
          }
        });
        scheduleFocusDiff();
      };
      fEl.addEventListener("input", pushToUnderlying);
      fEl.addEventListener("change", pushToUnderlying);
      inputs.forEach((inp) => {
        const pullFromUnderlying = () => {
          if (String(fEl.value) !== String(inp.value)) fEl.value = inp.value;
          scheduleFocusDiff();
        };
        inp.addEventListener("input", pullFromUnderlying);
        inp.addEventListener("change", pullFromUnderlying);
      });
    });

    const focusSave = $("btnFocusSave");
    if (focusSave) {
      focusSave.addEventListener("click", () => {
        const noteEl = $("wbCheckpointNote");
        if (noteEl && !noteEl.value.trim()) noteEl.value = card.headline || "Applied from Action Plan";
        saveParams(false);
      });
    }
    const focusSaveRestart = $("btnFocusSaveRestart");
    if (focusSaveRestart) {
      focusSaveRestart.addEventListener("click", () => {
        const noteEl = $("wbCheckpointNote");
        if (noteEl && !noteEl.value.trim()) noteEl.value = card.headline || "Applied from Action Plan";
        saveParams(true);
      });
    }

    applyFreezeLockUI();
    refreshFocusDiff();

    requestAnimationFrame(() => {
      banner.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  async function openSettingsWithFocus(card) {
    activeWorkbenchFocus = card;
    activeSettingsSub = "params";
    await switchTab("settings", true);
  }

  function buildAutoCheckpointNote() {
    const byProfile = new Map();
    const other = [];
    document.querySelectorAll("#wbSections .field-row.field-dirty").forEach((row) => {
      const inp = row.querySelector("input, select");
      if (!inp) return;
      const rawOrig = inp.dataset.origVal ?? "";
      const rawCur = inp.value ?? "";
      const fmtVal = (v) =>
        inp.dataset.type === "bool" ? (String(v) === "true" ? "Enabled" : "Disabled") : String(v);
      const diffTxt = `${fmtVal(rawOrig)}→${fmtVal(rawCur)}`;
      if (inp.dataset.wbProfile && inp.dataset.wbField) {
        const pk = inp.dataset.wbProfile;
        if (!byProfile.has(pk)) byProfile.set(pk, []);
        byProfile.get(pk).push(`${inp.dataset.wbField} ${diffTxt}`);
      } else if (inp.dataset.wbFilterProfile && inp.dataset.wbFilterName) {
        other.push(`FILTER[${inp.dataset.wbFilterProfile}.${inp.dataset.wbFilterName}] ${diffTxt}`);
      } else if (inp.dataset.wbFilter) {
        other.push(`FILTER[${inp.dataset.wbFilter}] ${diffTxt}`);
      } else if (inp.dataset.wbScalar) {
        other.push(`${inp.dataset.wbScalar} ${diffTxt}`);
      }
    });
    const parts = [];
    byProfile.forEach((items, pk) => parts.push(`${pk}: ${items.join(", ")}`));
    parts.push(...other);
    if (!parts.length) return "";
    if (parts.length <= 3) return parts.join(" | ");
    return `${parts.slice(0, 3).join(" | ")} (+${parts.length - 3} more)`;
  }

  function syncAutoCheckpointNote() {
    const noteEl = $("wbCheckpointNote");
    if (!noteEl || noteEl.dataset.userEdited === "1") return;
    noteEl.value = buildAutoCheckpointNote();
  }

  if ($("wbCheckpointNote")) {
    $("wbCheckpointNote").addEventListener("input", (e) => {
      const el = e.target;
      el.dataset.userEdited = el.value.trim() ? "1" : "";
    });
  }

  function bindWorkbenchDirtyTracking() {
    const noteEl = $("wbCheckpointNote");
    if (noteEl) {
      noteEl.dataset.userEdited = "";
      noteEl.value = "";
    }
    const updatePreviewCount = () => {
      const dirtyCount = document.querySelectorAll("#wbSections .field-row.field-dirty").length;
      const btn = $("btnPreviewDiff");
      if (btn) btn.textContent = dirtyCount > 0 ? `Preview Diff (${dirtyCount})` : "Preview Diff";
      syncAutoCheckpointNote();
    };
    document.querySelectorAll("#wbSections .field-row").forEach((row) => {
      const inp = row.querySelector("input, select");
      const dot = row.querySelector(".wb-dirty-dot");
      const undo = row.querySelector(".wb-undo-btn");
      if (!inp) return;
      const origVal = inp.dataset.origVal ?? inp.value;
      const syncDirty = () => {
        const isDirty = inp.type === "number"
          ? Number(inp.value) !== Number(origVal) || String(inp.value).trim() === ""
          : String(inp.value) !== String(origVal);
        row.classList.toggle("field-dirty", isDirty);
        if (dot) dot.classList.toggle("hidden", !isDirty);
        if (undo) undo.classList.toggle("hidden", !isDirty);
        updatePreviewCount();
      };
      inp.addEventListener("input", syncDirty);
      inp.addEventListener("change", syncDirty);
      if (undo) {
        undo.addEventListener("click", () => {
          if (inp.disabled) return;
          inp.value = origVal;
          syncDirty();
          if (activeWorkbenchFocus) scheduleFocusDiff();
        });
      }
    });
    updatePreviewCount();
  }

  function setWbBlockOpen(blockEl, open) {
    if (!blockEl) return;
    blockEl.classList.toggle("wb-collapsed", !open);
    const btn = blockEl.querySelector(".wb-acc-toggle");
    if (btn) btn.setAttribute("aria-expanded", String(open));
    const chev = blockEl.querySelector(".wb-acc-chevron");
    if (chev) chev.textContent = open ? "▴" : "▾";
  }

  document.querySelectorAll(".wb-acc-toggle").forEach((btn) => {
    btn.addEventListener("click", () => {
      const blk = document.getElementById(btn.dataset.wbAcc);
      if (blk) setWbBlockOpen(blk, blk.classList.contains("wb-collapsed"));
    });
  });

  async function loadWorkbenchParams() {
    try {
      const p = await apiJson("/api/params");
      activeFreezeUntil = String(p.code_freeze_until || "").trim();

      const scEntries = Object.entries(p.scalars || {});
      const fltEntries = Object.entries(p.filter_action || {});
      const profEntries = Object.entries(p.profiles || {});
      if ($("wbGlobalCount")) $("wbGlobalCount").textContent = `${scEntries.length} fields`;
      if ($("wbFiltersCount")) $("wbFiltersCount").textContent = `${fltEntries.length} filters`;
      if ($("wbProfilesCount")) $("wbProfilesCount").textContent = `${profEntries.length} lanes`;

      $("wbScalarsGrid").innerHTML = scEntries
        .map(([k, v]) => {
          if (typeof v === "boolean") {
            return `<div class="field-row" data-scalar-row="${esc(k)}"><label>${esc(SCALAR_LABELS[k] || k)}<span class="wb-dirty-dot hidden"></span></label>
              <div class="wb-input-wrap"><select class="input" data-wb-scalar="${esc(k)}" data-type="bool" data-orig-val="${v ? "true" : "false"}">
                <option value="true" ${v ? "selected" : ""}>Enabled</option>
                <option value="false" ${!v ? "selected" : ""}>Disabled</option>
              </select><button type="button" class="wb-undo-btn hidden" title="Revert field">↺</button></div></div>`;
          }
          return `<div class="field-row" data-scalar-row="${esc(k)}"><label>${esc(SCALAR_LABELS[k] || k)}<span class="wb-dirty-dot hidden"></span></label>
            <div class="wb-input-wrap"><input class="input" type="number" step="any" data-wb-scalar="${esc(k)}" data-orig-val="${esc(v)}" value="${esc(v)}" /><button type="button" class="wb-undo-btn hidden" title="Revert field">↺</button></div></div>`;
        })
        .join("");

      const perLaneF = p.filter_action_by_profile || {};
      const activeExpMap = (p.experiments && p.experiments.active) || {};
      const activeExpByFilter = {};
      Object.entries(activeExpMap).forEach(([sc, ex]) => {
        if (ex && ex.filter_name) activeExpByFilter[ex.filter_name] = { scope: sc, ...ex };
      });
      const laneKeys = ["CRUDEOIL", "NATGASMINI", "NSE_STOCK"];
      $("wbFiltersGrid").innerHTML = Object.entries(p.filter_action || {})
        .map(([k, mode]) => {
          const ex = activeExpByFilter[k];
          const expBadge = ex
            ? `<span class="wb-exp-pill">Active Exp (${esc(ex.scope)})</span>`
            : "";
          const laneRowsHtml = laneKeys
            .map((pk) => {
              const ov = (perLaneF[pk] && perLaneF[pk][k]) ? String(perLaneF[pk][k]).toUpperCase() : "INHERIT";
              return `
              <div class="field-row wb-filter-lane-row" data-filter-lane-field="${esc(pk)}:${esc(k)}">
                <label>${esc(pk)}<span class="wb-dirty-dot hidden"></span></label>
                <div class="wb-input-wrap">
                  <select class="input" data-wb-filter-profile="${esc(pk)}" data-wb-filter-name="${esc(k)}" data-orig-val="${esc(ov)}">
                    ${["INHERIT", "LIVE", "SHADOW", "OFF"].map((m) => `<option value="${m}" ${m === ov ? "selected" : ""}>${m === "INHERIT" ? `Inherit (${mode})` : m}</option>`).join("")}
                  </select>
                  <button type="button" class="wb-undo-btn hidden" title="Revert field">↺</button>
                </div>
              </div>`;
            })
            .join("");
          return `
        <div class="wb-filter-card" data-filter-row="${esc(k)}">
          <div class="wb-filter-head">
            <span class="wb-filter-name" title="${esc(k)}">${esc(humanGate(k))}</span>
            ${expBadge}
          </div>
          <div class="field-row" data-filter-field="${esc(k)}">
            <label>Global Default<span class="wb-dirty-dot hidden"></span></label>
            <div class="wb-input-wrap">
              <select class="input" data-wb-filter="${esc(k)}" data-orig-val="${esc(mode)}">
                ${["LIVE", "SHADOW", "OFF"].map((m) => `<option value="${m}" ${m === mode ? "selected" : ""}>${m}</option>`).join("")}
              </select>
              <button type="button" class="wb-undo-btn hidden" title="Revert field">↺</button>
            </div>
          </div>
          <div class="wb-filter-lanes">${laneRowsHtml}</div>
        </div>`;
        })
        .join("");

      $("wbProfilesGrid").innerHTML = Object.entries(p.profiles || {})
        .map(
          ([pk, fields]) => `
        <div class="wb-profile-card" data-profile-card="${esc(pk)}">
          <h4>${esc(pk)}</h4>
          <div class="wb-profile-grid">
            ${Object.entries(fields)
              .map(
                ([fn, fv]) => `
              <div class="field-row" data-field-row="${esc(fn)}">
                <label>${esc(fn.replaceAll("_", " "))}<span class="wb-dirty-dot hidden"></span></label>
                <div class="wb-input-wrap">
                  <input class="input" type="number" step="any" data-wb-profile="${esc(pk)}" data-wb-field="${esc(fn)}" data-orig-val="${esc(fv)}" value="${esc(fv)}" />
                  <button type="button" class="wb-undo-btn hidden" title="Revert field">↺</button>
                </div>
              </div>`
              )
              .join("")}
          </div>
        </div>`
        )
        .join("");

      bindWorkbenchDirtyTracking();

      if (activeWorkbenchFocus) {
        applyWorkbenchFocus(activeWorkbenchFocus);
      } else {
        applyFreezeLockUI();
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  function collectWorkbenchPayload() {
    const scalars = {};
    document.querySelectorAll("[data-wb-scalar]").forEach((el) => {
      scalars[el.dataset.wbScalar] = el.dataset.type === "bool" ? el.value === "true" : Number(el.value);
    });
    const filter_action = {};
    document.querySelectorAll("[data-wb-filter]").forEach((el) => {
      filter_action[el.dataset.wbFilter] = el.value;
    });
    const filter_action_by_profile = { CRUDEOIL: {}, NATGASMINI: {}, NSE_STOCK: {} };
    document.querySelectorAll("[data-wb-filter-profile]").forEach((el) => {
      const pk = el.dataset.wbFilterProfile;
      const fn = el.dataset.wbFilterName;
      if (el.value && el.value !== "INHERIT") {
        filter_action_by_profile[pk] = filter_action_by_profile[pk] || {};
        filter_action_by_profile[pk][fn] = el.value;
      }
    });
    const profiles = {};
    document.querySelectorAll("[data-wb-profile]").forEach((el) => {
      const pk = el.dataset.wbProfile;
      profiles[pk] = profiles[pk] || {};
      profiles[pk][el.dataset.wbField] = Number(el.value);
    });
    return {
      scalars,
      filter_action,
      filter_action_by_profile,
      profiles,
      note: ($("wbCheckpointNote").value || "").trim() || buildAutoCheckpointNote() || "Updated via Settings",
    };
  }

  $("btnPreviewDiff").addEventListener("click", async () => {
    try {
      const payload = collectWorkbenchPayload();
      const res = await apiJson("/api/params/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Titanium-Action": "params" },
        body: JSON.stringify(payload),
      });
      lastPreviewHash = String(res.preview_hash || "");
      lastPreviewPayloadKey = JSON.stringify(payload);
      $("diffPanel").classList.remove("hidden");
      $("diffPre").textContent = res.has_changes ? res.diff : "No changes compared to current trading_params.py.";
    } catch (err) {
      showToast(err.message);
    }
  });

  async function saveParams(restart) {
    if (isFreezeActive()) {
      showToast(`Observation Freeze active until ${activeFreezeUntil}. Dashboard saves are locked (manual edits to trading_params.py remain unaffected).`);
      return;
    }
    const openCnt = state && Array.isArray(state.open_positions) ? state.open_positions.length : 0;
    if (openCnt > 0) {
      showToast(`Cannot apply parameter changes while ${openCnt} live position(s) are open. Flatten first.`);
      return;
    }
    try {
      const payload = collectWorkbenchPayload();
      const payloadKey = JSON.stringify(payload);
      if (!lastPreviewHash || lastPreviewPayloadKey !== payloadKey) {
        const prev = await apiJson("/api/params/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Titanium-Action": "params" },
          body: payloadKey,
        });
        lastPreviewHash = String(prev.preview_hash || "");
        lastPreviewPayloadKey = payloadKey;
        $("diffPanel").classList.remove("hidden");
        $("diffPre").textContent = prev.has_changes ? prev.diff : "No changes compared to current trading_params.py.";
        if (!prev.has_changes) {
          showToast("No parameter changes detected.");
          return;
        }
        showToast("Review the exact diff above, then click Save again to confirm.");
        return;
      }
      if (!window.confirm(restart ? "Apply verified diff to trading_params.py and restart daemon?" : "Apply verified diff to trading_params.py?")) {
        return;
      }
      payload.restart = restart;
      payload.preview_hash = lastPreviewHash;
      const res = await apiJson("/api/params/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Titanium-Action": "params" },
        body: JSON.stringify(payload),
      });
      if (!res.changed) {
        showToast("No parameter changes detected.");
        return;
      }
      lastPreviewHash = "";
      lastPreviewPayloadKey = "";
      $("diffPanel").classList.add("hidden");
      clearWorkbenchFocus(false);
      if (restart) {
        showToast("Saved checkpoint — restarting daemon (awaiting new boot_ts)...");
        return;
      }
      showToast("Saved & reloaded trading_params.py");
      await loadWorkbenchParams();
      await loadCheckpoints();
      await loadActionPlan(true);
      await loadShadowLab(true);
      await refreshOnce();
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  }

  $("btnSaveParams").addEventListener("click", () => saveParams(false));
  $("btnSaveRestart").addEventListener("click", () => saveParams(true));

  async function loadCheckpoints() {
    try {
      const items = await apiJson("/api/checkpoints");
      const frozen = isFreezeActive();
      const lockTip = frozen ? `Rollback locked during Observation Freeze until ${activeFreezeUntil}` : "";
      $("checkpointsBody").innerHTML = items.length
        ? items
            .map(
              (c) => `
          <tr>
            <td>${esc((c.ts || "").slice(0, 19).replace("T", " "))}</td>
            <td><span class="pill pill-blue">${esc(c.version || "—")}</span></td>
            <td>${esc(c.note || "—")}</td>
            <td class="num"><button class="btn btn-ghost btn-sm" data-rollback-id="${esc(c.id)}" ${frozen ? "disabled" : ""} title="${esc(lockTip)}">Rollback</button></td>
          </tr>`
            )
            .join("")
        : `<tr><td colspan="4" class="empty-cell">No parameter checkpoints saved yet.</td></tr>`;

      document.querySelectorAll("[data-rollback-id]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (isFreezeActive()) {
            showToast(`Observation Freeze active until ${activeFreezeUntil}. Dashboard rollbacks are locked.`);
            return;
          }
          const id = btn.dataset.rollbackId;
          if (!confirm(`Restore trading_params.py from checkpoint ${id}?`)) return;
          try {
            await apiJson("/api/checkpoints/rollback", {
              method: "POST",
              headers: { "Content-Type": "application/json", "X-Titanium-Action": "params" },
              body: JSON.stringify({ id }),
            });
            showToast(`Rolled back to checkpoint ${id}`);
            loadWorkbenchParams();
            loadActionPlan(true);
            loadShadowLab(true);
            refreshOnce();
          } catch (err) {
            showToast(err.message);
          }
        });
      });
    } catch (err) { console.warn('Dashboard non-fatal error:', err); }
  }

  async function loadOpsLogs() {
    try {
      const data = await apiJson("/api/logs");
      const alerts = data.alerts || [];
      const aBox = $("opsAlertsBox");
      if (aBox) {
        if (alerts.length) {
          const rows = alerts.slice(0, 12).map((a) => {
            const lvl = String(a.level || "INFO").toUpperCase();
            const pCls = lvl === "ERROR" || lvl === "CRITICAL" ? "pill-red" : lvl === "WARNING" ? "pill-amber" : "pill-muted";
            const ts = String(a.ts || "").slice(0, 19).replace("T", " ");
            return `<div class="ops-alert-row">
              <span class="ops-alert-ts">${esc(ts)}</span>
              <span class="pill ${pCls}">${esc(lvl)}</span>
              <div class="ops-alert-msg"><strong>${esc(a.title || "Alert")}</strong>${esc(a.message || "")}</div>
            </div>`;
          }).join("");
          aBox.innerHTML = `<div class="ops-alerts-head"><span>Recent Daemon Alerts</span><span>${alerts.length} logged</span></div>${rows}`;
          aBox.classList.remove("hidden");
        } else {
          aBox.classList.add("hidden");
        }
      }
      const lines = data.log_tail || [];
      $("opsLogBox").textContent = lines.length ? lines.join("\n") : "No daemon log entries found in ~/Library/Logs/mcx-desk/mcx_daemon.log.";
    } catch (err) { console.warn('Dashboard non-fatal error:', err); }
  }

  // =========================================================================
  // GLOBAL CONTROLS & SSE STREAM (v3.8 HARDENED LIFECYCLE)
  // =========================================================================
  let restartInProgress = false;

  function setRestartButtonsBusy(busy) {
    const btnMain = $("btnRestart");
    const btnBanner = $("btnBannerRestart");
    if (btnMain) {
      btnMain.disabled = busy;
      btnMain.textContent = busy ? "Restarting…" : "Restart";
    }
    if (btnBanner) {
      btnBanner.disabled = busy;
      btnBanner.textContent = busy ? "Restarting…" : "Restart Now";
    }
  }

  async function waitForDaemonRestart(prevBootTs, prevPid = null) {
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    await sleep(650);
    let sawDisconnect = false;
    const maxAttempts = 60;
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      const timer = controller ? setTimeout(() => controller.abort(), 2000) : null;
      try {
        const resp = await fetch(`/health?_=${Date.now()}`, {
          cache: "no-store",
          credentials: "same-origin",
          signal: controller ? controller.signal : undefined,
        });
        if (timer) clearTimeout(timer);
        if (resp.ok) {
          const health = await resp.json().catch(() => null);
          const nextBoot = parseBootTs(health && health.boot_ts);
          const nextPid = Number(health && health.pid) || null;
          const bootChanged = prevBootTs !== null && nextBoot !== null && nextBoot !== prevBootTs;
          const pidChanged = prevPid !== null && nextPid !== null && nextPid !== prevPid;
          const reconnectedAfterDrop = sawDisconnect && Boolean(health && health.ok);
          if (bootChanged || pidChanged || reconnectedAfterDrop) {
            const banner = $("codeChangedBanner");
            if (banner) banner.classList.add("hidden");
            if (nextBoot !== null) knownBootTs = nextBoot;
            reloadingForBoot = true;
            showToast("Daemon restarted — refreshing dashboard…");
            window.location.reload();
            return true;
          }
        } else {
          sawDisconnect = true;
        }
      } catch (_) {
        if (timer) clearTimeout(timer);
        sawDisconnect = true;
      }
      await sleep(500);
    }
    return false;
  }

  async function triggerRestart() {
    if (restartInProgress) return;
    if (!confirm("Restart the background paper trading daemon?")) return;
    const fallbackBootTs = knownBootTs !== null ? knownBootTs : parseBootTs(state && state.boot_ts);
    const fallbackPid = Number(state && state.pid) || null;
    restartInProgress = true;
    setRestartButtonsBusy(true);
    try {
      const res = await apiJson("/api/restart", {
        method: "POST",
        headers: { "X-Titanium-Action": "restart" },
      });
      const prevBootTs = parseBootTs(res && res.boot_ts) ?? fallbackBootTs;
      const prevPid = Number(res && res.pid) || fallbackPid;
      showToast("Daemon restarting — waiting for new instance…");
      stopLiveStream();
      const restarted = await waitForDaemonRestart(prevBootTs, prevPid);
      if (!restarted) {
        restartInProgress = false;
        setRestartButtonsBusy(false);
        showToast("Restart check timed out — refreshing state.");
        await refreshOnce();
      }
    } catch (err) {
      restartInProgress = false;
      setRestartButtonsBusy(false);
      showToast(err.message);
    }
  }

  $("btnRestart").addEventListener("click", triggerRestart);
  $("btnBannerRestart").addEventListener("click", triggerRestart);

  $("btnFlattenAll").addEventListener("click", async () => {
    if (!confirm("Emergency Flatten All: close ALL open paper positions at current market bid?")) return;
    try {
      const res = await apiJson("/api/positions/flatten_all", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Titanium-Action": "flatten" },
      });
      showToast(`Flatten All completed: ${res.closed} closed, ${res.pending} pending.`);
      refreshOnce();
    } catch (err) {
      showToast(err.message);
    }
  });

  $("btnRefreshOrders").addEventListener("click", loadOrders);
  $("btnRefreshOps").addEventListener("click", () => {
    loadOpsLogs();
    refreshOnce();
  });

  const STANDBY_POLL_MS = 60000;
  const REALTIME_WATCHDOG_CHECK_MS = 2000;
  const REALTIME_STALE_MS = 4500;
  const RETRY_BASE_MS = 1500;
  const RETRY_MAX_MS = 5000;

  let inFlightState = false;
  let sseWatchdogTimer = null;
  let standbyPollTimer = null;
  let retryTimer = null;
  let retryBackoffMs = RETRY_BASE_MS;
  let lastSseAt = 0;
  let transportMode = "IDLE"; // "IDLE" | "REALTIME" | "STANDBY"
  let pendingRenderState = null;
  let renderRafId = null;

  function scheduleRenderState(st) {
    pendingRenderState = st;
    if (renderRafId !== null) return;
    renderRafId = requestAnimationFrame(() => {
      renderRafId = null;
      const next = pendingRenderState;
      pendingRenderState = null;
      if (next) {
        try {
          renderState(next);
        } catch (err) {
          console.warn("Dashboard render error:", err);
        }
      }
    });
  }

  function stopStandbyPoll() {
    if (standbyPollTimer) {
      clearTimeout(standbyPollTimer);
      standbyPollTimer = null;
    }
  }

  function stopRetryTimer() {
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
  }

  function scheduleRetryRefresh() {
    if (document.hidden || retryTimer) return;
    const delay = retryBackoffMs;
    retryBackoffMs = Math.min(RETRY_MAX_MS, Math.round(retryBackoffMs * 1.6));
    retryTimer = setTimeout(async () => {
      retryTimer = null;
      if (document.hidden) return;
      await refreshOnce();
    }, delay);
  }

  function stopLiveStream() {
    if (es) {
      es.close();
      es = null;
    }
    if (sseWatchdogTimer) {
      clearInterval(sseWatchdogTimer);
      sseWatchdogTimer = null;
    }
    stopStandbyPoll();
    stopRetryTimer();
    transportMode = "IDLE";
  }

  function scheduleStandbyPoll() {
    stopStandbyPoll();
    if (document.hidden) return;
    standbyPollTimer = setTimeout(async () => {
      standbyPollTimer = null;
      if (document.hidden) return;
      await refreshOnce();
    }, STANDBY_POLL_MS);
  }

  function syncTransportMode(st) {
    const feedPill = $("feedPill");
    if (document.hidden) {
      stopLiveStream();
      return;
    }
    const isClosed = Boolean(st && st.market_closed);
    if (isClosed) {
      if (feedPill) feedPill.title = "Standby mode — minimal resources (60s market-open check)";
      if (transportMode !== "STANDBY" || es) {
        stopLiveStream();
        transportMode = "STANDBY";
      }
      scheduleStandbyPoll();
      return;
    }
    if (feedPill) feedPill.title = "Realtime SSE stream active during market hours";
    stopStandbyPoll();
    if (transportMode !== "REALTIME" || !es || es.readyState === EventSource.CLOSED) {
      connectStream();
    }
  }

  async function refreshOnce() {
    if (inFlightState) return;
    inFlightState = true;
    try {
      const st = await apiJson("/api/state", { timeoutMs: 8000 });
      retryBackoffMs = RETRY_BASE_MS;
      stopRetryTimer();
      try {
        renderState(st);
      } catch (renderErr) {
        console.warn("Dashboard render error:", renderErr);
      }
      syncTransportMode(st);
    } catch (_) {
      if (!document.hidden) {
        if (transportMode === "STANDBY") {
          scheduleStandbyPoll();
        } else {
          scheduleRetryRefresh();
        }
      }
    } finally {
      inFlightState = false;
    }
  }

  function connectStream() {
    if (document.hidden) return;
    stopLiveStream();
    transportMode = "REALTIME";
    lastSseAt = Date.now();
    es = new EventSource("/api/stream");
    es.onmessage = (ev) => {
      lastSseAt = Date.now();
      retryBackoffMs = RETRY_BASE_MS;
      stopRetryTimer();
      try {
        const st = JSON.parse(ev.data);
        scheduleRenderState(st);
        if (st && st.market_closed) {
          syncTransportMode(st);
        }
      } catch (err) { console.warn('Dashboard non-fatal error:', err); }
    };
    es.onerror = () => {
      if (document.hidden || transportMode !== "REALTIME") return;
      if (!es || es.readyState === EventSource.CLOSED || Date.now() - lastSseAt > REALTIME_STALE_MS) {
        refreshOnce();
        scheduleRetryRefresh();
      }
    };
    sseWatchdogTimer = setInterval(() => {
      if (document.hidden || transportMode !== "REALTIME") return;
      if (Date.now() - lastSseAt > REALTIME_STALE_MS) {
        refreshOnce();
        if (transportMode === "REALTIME") connectStream();
      }
    }, REALTIME_WATCHDOG_CHECK_MS);
  }

  window.addEventListener("pagehide", stopLiveStream);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopLiveStream();
    } else {
      refreshOnce();
    }
  });
  window.addEventListener("focus", () => {
    if (document.hidden) return;
    if (transportMode !== "REALTIME" || !es || es.readyState === EventSource.CLOSED || Date.now() - lastSseAt > REALTIME_STALE_MS) {
      refreshOnce();
    }
  });
  window.addEventListener("online", () => {
    refreshOnce();
  });

  // Initial bootstrap: establish /api/state + SSE + orders first; defer trades cache to avoid HTTP/1.1 pool contention
  refreshOnce();
  loadOrders();
  setTimeout(() => {
    if (!document.hidden) loadJournal(true);
  }, 600);
})();
