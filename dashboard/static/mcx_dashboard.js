/* MCX Paper Desk — Pure Dumb-Glass UI Renderer (Zero Client Math) */
(() => {
  "use strict";

  const CSRF = document.body.dataset.csrf || "";
  let activeTab = location.hash === "#forensics" ? "forensics" : (location.hash === "#lab" ? "lab" : "live");
  let activeSub = "overview";
  let fScope = "all";
  let hmBucket = "session";
  let hmMetric = "net";
  let forensicsCache = null;
  let labSymbol = "CRUDEOIL";
  let labCache = null;
  let activeEventSource = null;
  let isRestarting = false;

  const expandedKeys = new Set();
  const excludeSetups = new Set();
  const excludeSymbols = new Set();
  const excludeSlots = new Set();
  const stagedChanges = new Map();

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");

  const signCls = (n) => (n > 0 ? "pos" : n < 0 ? "neg" : "");
  const tonePill = (t) => (t === "pos" ? "green" : t === "neg" ? "red" : t === "warn" ? "amber" : "");

  function patchHtml(el, html) {
    if (!el || el.__lastHtml === html) return;
    el.__lastHtml = html;
    el.innerHTML = html;
  }

  function setText(id, val, cls) {
    const el = $(id);
    if (!el) return;
    if (el.textContent !== String(val ?? "")) el.textContent = String(val ?? "");
    if (cls !== undefined && el.className !== cls) el.className = cls;
  }

  async function postJson(url, body = {}) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Titanium-Token": CSRF },
      body: JSON.stringify(body),
    });
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      data = {};
    }
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `Request failed (HTTP ${res.status})`);
    }
    return data;
  }

  function switchTab(tab) {
    activeTab = tab === "forensics" ? "forensics" : (tab === "lab" ? "lab" : "live");
    document.querySelectorAll(".topbar .tab-btn").forEach((b) =>
      b.classList.toggle("active", b.dataset.tab === activeTab)
    );
    document.querySelectorAll(".tab-pane").forEach((p) =>
      p.classList.toggle("active", p.id === `tab-${activeTab}`)
    );
    history.replaceState(null, "", `#${activeTab}`);
    if (activeTab === "forensics") loadForensics();
    if (activeTab === "lab") loadInstrumentLab(labSymbol);
  }

  /* ---- TAB 1: LIVE DESK ---- */
  function renderLive(st) {
    if (isRestarting) return;
    const lv = st.live_view || {};
    const sm = lv.summary || {};

    // Topbar status
    const dotCls = st.market_closed ? "warn" : (st.feed_paused ? "warn" : (st.ws_connected ? "live" : "neg"));
    $("feed-dot").className = "dot " + dotCls;
    const fpLabel = st.market_closed ? "Feed: CLOSED" : (st.feed_paused ? "Feed: PAUSED" : (st.ws_connected ? "Feed: LIVE" : "Feed: OFFLINE"));
    const fpTone = st.market_closed || st.feed_paused ? "amber" : (st.ws_connected ? "green" : "red");
    setText("feed-pill", fpLabel, "pill " + fpTone);

    const btnRestart = $("btn-restart");
    const chgCount = (st.changed_files || []).length;
    if (st.code_changed && chgCount > 0) {
      btnRestart.textContent = `Restart Needed (${chgCount})`;
      btnRestart.classList.add("needs-restart");
      btnRestart.title = `Modified: ${(st.changed_files || []).join(", ")}`;
    } else {
      btnRestart.textContent = "Restart";
      btnRestart.classList.remove("needs-restart");
      btnRestart.title = "Restart daemon";
    }
    btnRestart.disabled = !st.restart_supported;

    const openList = lv.open_positions || [];
    $("btn-flatten-all").classList.toggle("hidden", openList.length === 0 || !st.controls_supported);

    // Tickers
    patchHtml(
      $("ticker-strip"),
      (lv.tickers || []).map((t) =>
        `<div class="tk-item"><span class="tk-lbl">${esc(t.label)}</span>` +
        `<span>${esc(t.ltp_s)}</span>` +
        (t.chg_s ? `<span class="${signCls(t.sign)}">${esc(t.chg_s)}</span>` : "") +
        `</div>`
      ).join("")
    );

    // Attention Rail (hidden when healthy)
    const attn = lv.attention || [];
    const attnEl = $("live-attention");
    if (attnEl) {
      attnEl.classList.toggle("hidden", attn.length === 0);
      patchHtml(
        attnEl,
        attn.map((a) =>
          `<div class="attn-item ${esc(a.tone)}">` +
          `<span class="pill ${tonePill(a.tone)}">${esc(a.tag)}</span>` +
          `<span>${esc(a.text)}</span>` +
          `</div>`
        ).join("")
      );
    }

    // Symmetrical Hero Card
    setText("lv-cap", sm.capital_s || "—");
    setText("lv-dep", sm.deployed_s || "₹0");
    setText("lv-date", sm.today_iso || "Today");
    setText("lv-net", sm.net_s || "₹0", "v " + signCls(sm.net_sign || 0));
    setText("lv-gross", sm.gross_s || "₹0", "v " + signCls(sm.gross_sign || 0));
    setText("lv-chg", sm.charges_s || "₹0", "v amb");
    setText("lv-real", sm.realized_s || "₹0", "v " + signCls(sm.realized_sign || 0));
    setText("lv-wl", sm.wl_s || "0W · 0L");
    setText("lv-unr", sm.unrealized_s || "₹0", "v " + signCls(sm.unrealized_sign || 0));
    setText("lv-open-sub", `${sm.open_count || 0} active positions`);
    setText("lv-gb", sm.giveback_s || "₹0", "v amb");
    setText("lv-closed-cnt", sm.closed_count ?? 0);
    setText("lv-ghosts-sub", `${sm.ghosts_live || 0} ghosts live`);

    // Right 3 KPI tiles
    setText("lv-free", sm.free_cash_s || "—");
    setText("lv-risk", sm.open_risk_s || "₹0", "kpi-val " + (sm.open_risk_warn ? "neg" : ""));
    setText("lv-risk-pill", `${sm.open_count || 0} Open`, "pill " + (sm.open_count ? "amber" : ""));
    setText("lv-loss-rem", sm.policy_mode || sm.loss_rem_s || "DATA COLLECTION — NO DAILY LOCKS");
    setText("lv-sess", sm.session_val || "—", "kpi-val " + (sm.session_tone === "pos" ? "pos" : sm.session_tone === "neg" ? "neg" : "amb"));
    setText("lv-sess-pill", sm.session_val || "—", "pill " + tonePill(sm.session_tone));
    setText("lv-ttl", `Token ${sm.token_ttl_s || "—"}`);

    // 3-Lane Control Strip
    const lanes = lv.lanes || [];
    const activeLanes = lanes.filter((l) => !l.paused).length;
    setText("lane-summary-pill", `${activeLanes}/${lanes.length} Active`, "pill " + (activeLanes === lanes.length ? "green" : "amber"));
    patchHtml(
      $("lane-bar"),
      lanes.map((ln) =>
        `<div class="lane-box">` +
        `<div class="lane-top"><span class="lane-name">${esc(ln.label)}</span>` +
        `<span class="pill ${tonePill(ln.status_tone)}">${esc(ln.status)}</span></div>` +
        `<div class="lane-bot">` +
        `<div><span class="lane-pnl ${signCls(ln.pnl_sign)}">${esc(ln.pnl_s)}</span><span class="sub-txt">${esc(ln.trades_s)}</span></div>` +
        (st.controls_supported
          ? `<button class="btn-sm" data-lane-toggle="${esc(ln.key)}" data-paused="${ln.paused ? "1" : "0"}">${ln.paused ? "Resume" : "Pause"}</button>`
          : "") +
        `</div></div>`
      ).join("")
    );

    // Open Positions
    setText("open-meta", `${openList.length} Open`, "pill " + (openList.length ? "amber" : ""));
    patchHtml(
      $("open-tbody"),
      openList.length === 0
        ? `<tr><td colspan="10" class="empty">No open positions</td></tr>`
        : openList.map((p) => {
            const rowCls = p.sign >= 0 ? "live-row live-pos" : "live-row live-neg";
            return (
              `<tr class="${rowCls}">` +
              `<td><span class="live-dot ${signCls(p.sign)}"></span><strong>${esc(p.contract)}</strong><span class="sub-txt">${esc(p.entry_time)}</span></td>` +
              `<td>${esc(p.setup)}</td>` +
              `<td class="num">${esc(p.lots_s)}</td>` +
              `<td class="num">${esc(p.entry_s)}</td>` +
              `<td class="num">${esc(p.bid_s)}</td>` +
              `<td class="num">${esc(p.sl_s)}</td>` +
              `<td><span class="pill">${esc(p.stage)}</span> <span class="pos">${esc(p.locked_s)}</span></td>` +
              `<td class="num pos">${esc(p.mfe_s)}</td>` +
              `<td class="num ${signCls(p.sign)}"><strong>${esc(p.pnl_s)}</strong> <span class="sub-txt">${esc(p.r_s)}</span></td>` +
              `<td class="num">${st.controls_supported ? `<button class="btn-sm btn-danger" data-flatten="${esc(p.trade_id)}">Close</button>` : "—"}</td>` +
              `</tr>`
            );
          }).join("")
    );

    // Today's Closed Trades
    const closed = lv.today_closed || [];
    setText("closed-meta", `${closed.length} Today`);
    patchHtml(
      $("closed-tbody"),
      closed.length === 0
        ? `<tr><td colspan="8" class="empty">No closed trades today</td></tr>`
        : closed.map((t) =>
            `<tr class="clickable" data-trade-id="${esc(t.trade_id)}">` +
            `<td class="muted">${esc(t.time_s)}</td>` +
            `<td><strong>${esc(t.contract)}</strong></td>` +
            `<td>${esc(t.setup)}</td>` +
            `<td class="muted">${esc(t.exit_reason)}</td>` +
            `<td class="num">${esc(t.hold_s)}</td>` +
            `<td class="num pos">${esc(t.mfe_s)}</td>` +
            `<td class="num amb">${esc(t.chg_s)}</td>` +
            `<td class="num ${signCls(t.sign)}"><strong>${esc(t.net_s)}</strong> <span class="sub-txt">${esc(t.r_s)}</span></td>` +
            `</tr>`
          ).join("")
    );

    // 10-Instrument Live Tape (clickable -> scope Forensics to symbol)
    const tape = lv.tape || [];
    setText("tape-meta", st.market_closed ? "Market Closed" : (st.feed_state || "Live"));
    patchHtml(
      $("tape-tbody"),
      tape.map((r) =>
        `<tr class="clickable ${r.in_trade ? "live-row live-pos" : ""}" data-jump-symbol="${esc(r.symbol)}" title="Click to open Forensics for ${esc(r.symbol)}">` +
        `<td><strong>${esc(r.symbol)}</strong></td>` +
        `<td class="muted">${esc(r.lane)}</td>` +
        `<td class="num">${esc(r.ltp_s)}</td>` +
        `<td class="num ${signCls(r.chg_sign)}">${esc(r.chg_s)}</td>` +
        `<td class="muted">${esc(r.bias)}</td>` +
        `<td class="num ${signCls(r.ofi_sign)}">${esc(r.ofi_s)}</td>` +
        `<td class="num">${esc(r.adx_s)}</td>` +
        `<td><span class="pill ${tonePill(r.tone)}">${esc(r.status)}</span></td>` +
        `</tr>`
      ).join("")
    );
  }

  /* ---- TAB 2: FORENSICS ---- */
  function hasExclusions() {
    return excludeSetups.size > 0 || excludeSymbols.size > 0 || excludeSlots.size > 0;
  }

  function toggleMute(type, value) {
    const target = type === "setup" ? excludeSetups : (type === "symbol" ? excludeSymbols : excludeSlots);
    const key = type === "symbol" ? String(value).toUpperCase() : String(value);
    if (target.has(key)) target.delete(key);
    else target.add(key);
    loadForensics();
  }

  function updateResetBtn() {
    const dirty =
      fScope !== "all" ||
      $("f-lane").value !== "ALL" ||
      $("f-symbol").value !== "ALL" ||
      $("f-variant").value !== "LIVE" ||
      $("f-checkpoint").value !== "ALL" ||
      hasExclusions();
    $("f-reset").classList.toggle("hidden", !dirty);
  }

  async function loadForensics() {
    updateResetBtn();
    const params = new URLSearchParams({
      scope: fScope,
      lane: $("f-lane").value,
      symbol: $("f-symbol").value,
      variant: $("f-variant").value,
      checkpoint: $("f-checkpoint").value,
      bucket: hmBucket,
    });
    if (excludeSetups.size) params.set("exclude_setups", [...excludeSetups].join(","));
    if (excludeSymbols.size) params.set("exclude_symbols", [...excludeSymbols].join(","));
    if (excludeSlots.size) params.set("exclude_slots", [...excludeSlots].join(","));
    const res = await fetch(`/api/forensics?${params.toString()}`, { cache: "no-store" });
    if (!res.ok) return;
    forensicsCache = await res.json();
    renderForensics(forensicsCache);
  }

  function renderLeaderboard(tbodyId, rows, prefix, muteType, allowScope) {
    const tb = $(tbodyId);
    if (!rows || !rows.length) {
      patchHtml(tb, `<tr><td colspan="9" class="empty">No trades in current filter</td></tr>`);
      return;
    }
    const html = rows.map((r) => {
      const ek = `${prefix}:${r.key}`;
      const isOpen = expandedKeys.has(ek);
      const d = r.drawer || {};
      const flagsHtml = (r.flags || [])
        .map((fl) => `<span class="pill flag-pill ${tonePill(fl.tone)}">${esc(fl.label)}</span>`)
        .join("");
      const scopeBtn = allowScope
        ? `<button class="btn-xs" data-scope-symbol="${esc(r.key)}" title="Filter entire Forensics to ${esc(r.key)}">Scope</button>`
        : "";
      const muteBtn =
        `<button class="btn-xs ${r.muted ? "active-mute" : ""}" data-mute-type="${esc(muteType)}" data-mute-val="${esc(r.key)}" title="Simulate excluding ${esc(r.key)}">` +
        `${r.muted ? "Unmute" : "Mute"}</button>`;
      const mainRow =
        `<tr class="clickable ${r.muted ? "muted-row" : ""}" data-expand="${esc(ek)}">` +
        `<td><strong>${esc(r.key)}</strong><span class="sub-txt">${esc(r.sub)}</span>` +
        `${flagsHtml}<span class="sub-txt">${isOpen ? "▾" : "▸"}</span>${scopeBtn}${muteBtn}</td>` +
        `<td class="num">${esc(r.wl_s)}</td>` +
        `<td class="num">${esc(r.wr_s)}</td>` +
        `<td class="num ${signCls(r.exp_sign)}">${esc(r.exp_s)}</td>` +
        `<td class="num">${esc(r.pf_s)}</td>` +
        `<td class="num"><span class="muted">${esc(r.gross_s)} −</span> <span class="amb">${esc(r.chg_s)}</span> <span class="muted">=</span> <strong class="${signCls(r.net_sign)}">${esc(r.net_s)}</strong></td>` +
        `<td class="num amb">${esc(r.fric_s)}</td>` +
        `<td class="num">${esc(r.cap_gb_s)}</td>` +
        `<td><span class="pill ${tonePill(r.verdict_tone)}">${esc(r.verdict)}</span></td>` +
        `</tr>`;
      if (!isOpen) return mainRow;
      return (
        mainRow +
        `<tr class="drawer-row"><td colspan="9"><div class="drawer-grid">` +
        `<div class="dr-item"><span class="dr-lbl">Ex-Best · Last-10</span><span class="dr-val"><span class="${signCls(d.ex_best_sign)}">${esc(d.ex_best_s)}</span> · <span class="${signCls(d.last10_sign)}">${esc(d.last10_s)}</span></span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Avg Hold</span><span class="dr-val">${esc(d.hold_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Avg MFE / MAE</span><span class="dr-val">${esc(d.mfe_mae_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Spread · IV Δ</span><span class="dr-val">${esc(d.spread_s)} · ${esc(d.iv_delta_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Exits (T·LK·SL·TM)</span><span class="dr-val">${esc(d.exits_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Shadow Δ · GB</span><span class="dr-val"><span class="${signCls(d.shadow_delta_sign)}">${esc(d.shadow_delta_s)}</span> · <span class="amb">${esc(d.gb_chg_s)}</span></span></div>` +
        `</div></td></tr>`
      );
    }).join("");
    patchHtml(tb, html);
  }

  function renderHeatmap(hm) {
    const el = $("f-heatmap");
    if (!hm || !hm.columns || !hm.columns.length) {
      patchHtml(el, `<div class="empty">No heatmap data in current filter</div>`);
      return;
    }
    const cellHtml = (c, extra = "") => {
      if (!c || c.empty) return `<td class="hm-cell hm-empty ${extra}">·</td>`;
      const top = hmMetric === "wr" ? c.wr_s : (hmMetric === "chg" ? c.chg_s : c.net_s);
      const sub = hmMetric === "wr" ? (c.sub_wr || "") : (hmMetric === "chg" ? (c.sub_chg || "") : (c.sub_net || ""));
      let bg = "";
      if (hmMetric === "chg") {
        bg = "background:rgba(245,158,11,0.08)";
      } else if (c.sign !== 0) {
        const a = (0.08 + c.intensity * 0.30).toFixed(2);
        bg = c.sign > 0 ? `background:rgba(34,197,94,${a})` : `background:rgba(239,68,68,${a})`;
      }
      const cls = hmMetric === "chg" ? "amb" : signCls(c.sign);
      return (
        `<td class="hm-cell ${extra}" style="${bg}" title="${esc(c.tip)}">` +
        `<div class="hm-top ${cls}">${esc(top)}</div>` +
        (sub ? `<div class="hm-sub">${esc(sub)}</div>` : "") +
        `</td>`
      );
    };
    const thead =
      `<thead><tr><th>Window (IST)</th>` +
      hm.columns.map((col) => `<th class="num">${esc(col)}</th>`).join("") +
      `<th class="num hm-tot">TOTAL</th></tr></thead>`;
    const body = hm.rows.map((r) =>
      `<tr class="${r.muted ? "muted-row" : ""}">` +
      `<td><strong>${esc(r.label)}</strong>` +
      `<button class="btn-xs ${r.muted ? "active-mute" : ""}" data-mute-type="slot" data-mute-val="${esc(r.id)}" title="Simulate muting window ${esc(r.label)}">${r.muted ? "Unmute" : "Mute"}</button></td>` +
      r.cells.map((c) => cellHtml(c)).join("") +
      cellHtml(r.total, "hm-tot") +
      `</tr>`
    ).join("");
    const foot = hm.footer
      ? `<tr class="hm-foot"><td>${esc(hm.footer.label)}</td>` +
        hm.footer.cells.map((c) => cellHtml(c)).join("") +
        cellHtml(hm.footer.total, "hm-tot") +
        `</tr>`
      : "";
    patchHtml(el, `<table>${thead}<tbody>${body}${foot}</tbody></table>`);
  }

  function renderForensics(data) {
    if (!data) return;
    const f = data.filters || {};

    // Sync Instrument dropdown options
    const symSel = $("f-symbol");
    const symList = f.symbols || [];
    const symSig = symList.map((s) => `${s.symbol}:${s.count}`).join("|");
    if (symSel.__optsSig !== symSig && document.activeElement !== symSel) {
      symSel.__optsSig = symSig;
      symSel.innerHTML =
        `<option value="ALL">All Instruments (${symList.length})</option>` +
        symList.map((s) => `<option value="${esc(s.symbol)}">${esc(s.label)}</option>`).join("");
    }
    symSel.value = f.symbol || "ALL";

    // Sync Variant dropdown options (SSOT active + legacy keys from API)
    const varSel = $("f-variant");
    const varOpts = f.variants || ["LIVE"];
    const varSig = varOpts.join("|");
    if (varSel.__optsSig !== varSig && document.activeElement !== varSel) {
      varSel.__optsSig = varSig;
      varSel.innerHTML = varOpts
        .map((v) => `<option value="${esc(v)}">${v === "LIVE" ? "LIVE Exits" : esc(v)}</option>`)
        .join("");
    }
    varSel.value = f.variant || "LIVE";

    // Sync Checkpoint dropdown options
    const cpSel = $("f-checkpoint");
    const cpOpts = ["ALL", ...(f.checkpoints || [])];
    const cpSig = cpOpts.join("|");
    if (cpSel.__optsSig !== cpSig && document.activeElement !== cpSel) {
      cpSel.__optsSig = cpSig;
      cpSel.innerHTML = cpOpts
        .map((c) => `<option value="${esc(c)}">${c === "ALL" ? "All Checkpoints" : esc(c)}</option>`)
        .join("");
    }
    cpSel.value = f.checkpoint || "ALL";
    updateResetBtn();

    // Active scope summary pill
    const parts = [
      f.lane === "ALL" ? "ALL LANES" : f.lane.replace("_", " "),
      f.symbol && f.symbol !== "ALL" ? f.symbol : null,
      f.variant !== "LIVE" ? f.variant : null,
      `${f.total_trades || 0} trades`,
    ].filter(Boolean);
    setText("f-meta-pill", parts.join(" · "), "pill " + (f.symbol && f.symbol !== "ALL" ? "amber" : ""));

    const ov = data.overview || {};

    // What-If Prune Banner
    const wi = ov.what_if || {};
    const wiEl = $("f-whatif-bar");
    if (wiEl) {
      wiEl.classList.toggle("hidden", !wi.active);
      if (wi.active) {
        const chips = (wi.excluded_tags || []).map((t) =>
          `<button class="wi-chip" data-mute-type="${esc(t.type)}" data-mute-val="${esc(t.value)}" title="Click to unmute">${esc(t.label)} ×</button>`
        ).join("");
        patchHtml(
          wiEl,
          `<div class="whatif-main">` +
          `<span class="pill amber">WHAT-IF PRUNE</span>` +
          `<span>Excluded <strong>${wi.excluded_count || 0}</strong> trades (${wi.remaining_n || 0} left)</span>` +
          `<span class="muted">|</span>` +
          `<span>Net: <span class="muted">${esc(wi.baseline_net_s)}</span> → <strong class="${signCls(wi.pruned_net_sign)}">${esc(wi.pruned_net_s)}</strong> ` +
          `(<strong class="${signCls(wi.delta_sign)}">Δ ${esc(wi.delta_s)}</strong>)</span>` +
          `<span class="muted">|</span>` +
          `<span>PF: <span class="muted">${esc(wi.baseline_pf_s)}</span> → <strong>${esc(wi.pruned_pf_s)}</strong></span>` +
          `</div>` +
          `<div class="whatif-chips">${chips}<button class="btn-sm" id="f-clear-prune" type="button">Clear Prune</button></div>`
        );
      }
    }

    // 1. Overview: Pinned 3-Card Verdict Strip, Waterfall, Heatmap, Top 4 Actions
    patchHtml(
      $("f-verdict-strip"),
      (ov.verdict_strip || []).map((c) => {
        const ma = c.mute_action;
        const muteBtn = ma
          ? `<button class="btn-sm" data-mute-type="${esc(ma.type)}" data-mute-val="${esc(ma.value)}">${esc(ma.label)}</button>`
          : "";
        return (
          `<div class="v-card tone-${esc(c.tone)}">` +
          `<div class="v-top"><span class="v-kicker">${esc(c.kicker)}</span><span class="pill ${tonePill(c.tone)}">${esc(c.tag)}</span></div>` +
          `<div class="v-mid"><div class="v-title">${esc(c.title)}</div><div class="v-metric ${c.metric_tone === "pos" ? "pos" : c.metric_tone === "neg" ? "neg" : c.metric_tone === "warn" ? "amb" : ""}">${esc(c.metric)}</div></div>` +
          `<div class="v-foot"><span class="v-detail">${esc(c.detail)}</span>${muteBtn}</div>` +
          `</div>`
        );
      }).join("")
    );

    patchHtml(
      $("f-waterfall"),
      (ov.waterfall || []).map((c, idx) =>
        `<div class="wf-box ${idx === 0 ? "primary" : ""}">` +
        `<div class="kpi-top"><span class="k">${esc(c.label)}</span>` +
        (c.pill ? `<span class="pill ${tonePill(c.pill_tone)}">${esc(c.pill)}</span>` : "") +
        `</div>` +
        `<div class="v ${c.tone ? esc(c.tone) : signCls(c.sign)}">${esc(c.value)}</div>` +
        (typeof c.bar_pct === "number"
          ? `<div class="cap-bar"><div class="cap-seg-keep" style="width:${c.bar_pct}%"></div><div class="cap-seg-gb" style="width:${c.gb_pct || 0}%"></div></div>`
          : "") +
        `<div class="s" title="${esc(c.sub)}">${esc(c.sub)}</div>` +
        `</div>`
      ).join("")
    );

    renderHeatmap(ov.heatmap);

    patchHtml(
      $("f-actions"),
      (ov.actions || []).map((a) =>
        `<div class="act-card">` +
        `<div class="act-head"><span class="pill ${tonePill(a.tone)}">${esc(a.tag)}</span><span class="act-title">${esc(a.title)}</span></div>` +
        `<div class="act-detail">${esc(a.detail)}</div>` +
        `</div>`
      ).join("")
    );

    // 2. Setups & Symbols
    const sp = data.setups || {};
    renderLeaderboard("f-setups-tbody", sp.by_setup, "setup", "setup", false);
    renderLeaderboard("f-symbols-tbody", sp.by_symbol, "sym", "symbol", true);

    // 3. Leaks & Exits (5-Row Shadow Exit Bake-Off + Exit Attribution + Givebacks + Ghosts)
    const lk = data.leaks || {};
    patchHtml(
      $("f-bakeoff-tbody"),
      (lk.shadow_bakeoff || []).length === 0
        ? `<tr><td colspan="11" class="empty">No paired shadow exit data in current filter</td></tr>`
        : (lk.shadow_bakeoff || []).map((b) =>
            `<tr class="${b.promote_ready ? "active-row" : ""}">` +
            `<td><strong>${esc(b.variant)}</strong></td>` +
            `<td class="num">${esc(b.wl_s)}</td>` +
            `<td class="num">${esc(b.wr_s)}</td>` +
            `<td class="num">${esc(b.pf_s)}</td>` +
            `<td class="num neg">${esc(b.max_dd_s)}</td>` +
            `<td class="num amb">${esc(b.gb_s)}</td>` +
            `<td class="num ${signCls(b.net_sign)}"><strong>${esc(b.net_s)}</strong></td>` +
            `<td class="num ${signCls(b.delta_sign)}"><strong>${esc(b.delta_s)}</strong></td>` +
            `<td class="num">${esc(b.beat_live_pct_s)}</td>` +
            `<td class="num">${esc(b.day_win_pct_s)}</td>` +
            `<td><span class="pill ${tonePill(b.verdict_tone)}">${esc(b.verdict)}</span></td>` +
            `</tr>`
          ).join("")
    );

    patchHtml(
      $("f-exits-tbody"),
      (lk.exits || []).length === 0
        ? `<tr><td colspan="8" class="empty">No exit data</td></tr>`
        : (lk.exits || []).map((e) =>
            `<tr>` +
            `<td><strong>${esc(e.reason)}</strong></td>` +
            `<td class="num">${esc(e.wl_s)}</td>` +
            `<td class="num">${esc(e.wr_s)}</td>` +
            `<td class="num ${signCls(e.net_sign)}"><strong>${esc(e.net_s)}</strong></td>` +
            `<td class="num amb">${esc(e.gb_s)}</td>` +
            `<td class="num">${esc(e.cap_s)}</td>` +
            `<td class="num muted">${esc(e.hold_s)}</td>` +
            `<td class="num ${signCls(e.shadow_delta_sign)}">${esc(e.shadow_delta_s)}</td>` +
            `</tr>`
          ).join("")
    );

    patchHtml(
      $("f-givebacks-tbody"),
      (lk.givebacks || []).length === 0
        ? `<tr><td colspan="6" class="empty">No giveback trades</td></tr>`
        : (lk.givebacks || []).map((g) =>
            `<tr class="clickable" data-trade-id="${esc(g.trade_id)}">` +
            `<td><span class="muted">${esc(g.date)}</span> <strong>${esc(g.symbol)}</strong></td>` +
            `<td>${esc(g.setup)}</td>` +
            `<td class="num pos">${esc(g.peak_s)}</td>` +
            `<td class="num ${signCls(g.exit_sign)}">${esc(g.exit_s)}</td>` +
            `<td class="num amb"><strong>${esc(g.gb_s)}</strong></td>` +
            `<td class="muted">${esc(g.exit_reason)}</td>` +
            `</tr>`
          ).join("")
    );

    patchHtml(
      $("f-ghosts-tbody"),
      (lk.ghosts || []).length === 0
        ? `<tr><td colspan="7" class="empty">No ghost blocks in current filter</td></tr>`
        : (lk.ghosts || []).map((g) =>
            `<tr>` +
            `<td title="${esc(g.tag)}"><strong>${esc(g.label)}</strong></td>` +
            `<td class="num">${esc(g.wl_s)}</td>` +
            `<td class="num">${esc(g.wr_s)}</td>` +
            `<td class="num">${esc(g.avg_r_s)}</td>` +
            `<td class="num muted">${esc(g.avg_net_s)}</td>` +
            `<td class="num ${signCls(g.tot_sign)}"><strong>${esc(g.tot_net_s)}</strong></td>` +
            `<td><span class="pill ${tonePill(g.verdict_tone)}">${esc(g.verdict)}</span></td>` +
            `</tr>`
          ).join("")
    );

    // 4. Regimes & Micro
    const rg = data.regimes || {};
    const cps = rg.checkpoints || [];
    setText("f-regimes-pill", `${cps.length} Regimes`);
    patchHtml(
      $("f-regimes-tbody"),
      cps.length === 0
        ? `<tr><td colspan="10" class="empty">No regime data</td></tr>`
        : cps.map((c) =>
            `<tr class="clickable ${c.active ? "active-row" : ""}" data-regime-cp="${esc(c.checkpoint)}">` +
            `<td><strong>${esc(c.checkpoint)}</strong></td>` +
            `<td class="muted">${esc(c.version)}</td>` +
            `<td class="muted">${esc(c.window)}</td>` +
            `<td class="num">${esc(c.wl_s)}</td>` +
            `<td class="num">${esc(c.wr_s)}</td>` +
            `<td class="num">${esc(c.pf_s)}</td>` +
            `<td class="num amb">${esc(c.chg_s)}</td>` +
            `<td class="num ${signCls(c.net_sign)}"><strong>${esc(c.net_s)}</strong></td>` +
            `<td class="num">${esc(c.cap_s)}</td>` +
            `<td><span class="pill ${tonePill(c.verdict_tone)}">${esc(c.verdict)}</span></td>` +
            `</tr>`
          ).join("")
    );

    patchHtml(
      $("f-micro-grid"),
      (rg.micro || []).length === 0
        ? `<div class="empty">No microstructure telemetry buckets in current filter</div>`
        : (rg.micro || []).map((m) =>
            `<div class="f-bucket-box">` +
            `<div class="f-bucket-title"><span>${esc(m.title)}</span><span class="muted" style="font-size:10px;font-weight:500">${esc(m.metric)}</span></div>` +
            `<table><thead><tr>` +
            `<th>Bucket</th><th class="num">n</th><th class="num">WR</th><th class="num">Avg R</th><th class="num">Net ₹</th><th class="num">GB ₹</th>` +
            `</tr></thead><tbody>` +
            m.rows.map((r) =>
              `<tr>` +
              `<td>${esc(r.bucket)}</td>` +
              `<td class="num">${r.n}</td>` +
              `<td class="num">${esc(r.wr_s)}</td>` +
              `<td class="num">${esc(r.avg_r_s)}</td>` +
              `<td class="num ${signCls(r.net_sign)}"><strong>${esc(r.net_s)}</strong></td>` +
              `<td class="num amb">${esc(r.gb_s)}</td>` +
              `</tr>`
            ).join("") +
            `</tbody></table></div>`
          ).join("")
    );
  }

  /* ---- MODALS ---- */
  function openModal(title, html) {
    $("modal-title").textContent = title;
    $("modal-body").innerHTML = html;
    $("modal-backdrop").classList.remove("hidden");
  }
  function closeModal() {
    $("modal-backdrop").classList.add("hidden");
  }

  async function openTradeModal(tradeId) {
    const res = await fetch(`/api/trade/${encodeURIComponent(tradeId)}`, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    if (!data.ok) return;
    const t = data.trade;
    const kv = [
      ["Contract", t.contract], ["Setup", t.setup], ["Exit Reason", t.exit_reason],
      ["Net P&L", `${t.net_s} (${t.r_s})`], ["Gross / Charges", `${t.gross_s} / ${t.chg_s}`],
      ["MFE / MAE", t.mfe_mae_s], ["Giveback", t.gb_s], ["Spread · OFI · ADX", `${t.spread_s} · ${t.ofi_s} · ${t.adx_s}`],
    ].map(([k, v]) => `<div class="kv"><div class="dr-lbl">${esc(k)}</div><div class="dr-val">${esc(v)}</div></div>`).join("");

    const vTable = (data.variants || []).length
      ? `<table><thead><tr><th>Shadow Exit Variant</th><th>Exit Reason</th><th class="num">Net P&amp;L</th><th class="num">Net R</th></tr></thead><tbody>` +
        data.variants.map((v) =>
          `<tr><td><strong>${esc(v.name)}</strong></td><td class="muted">${esc(v.exit_reason)}</td>` +
          `<td class="num ${signCls(v.sign)}"><strong>${esc(v.net_s)}</strong></td><td class="num">${esc(v.r_s)}</td></tr>`
        ).join("") + `</tbody></table>`
      : "";
    openModal(`${t.symbol} · ${t.trade_id}`, `<div class="kv-grid">${kv}</div>${vTable}`);
  }

  async function openLogsModal() {
    const res = await fetch("/api/logs", { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    const alertsHtml = (data.alerts || []).length
      ? `<table><thead><tr><th>Time</th><th>Level</th><th>Title</th><th>Message</th></tr></thead><tbody>` +
        data.alerts.map((a) =>
          `<tr><td class="muted">${esc((a.ts || "").slice(11, 19))}</td>` +
          `<td><span class="pill ${a.level === "ERROR" || a.level === "CRITICAL" ? "red" : "amber"}">${esc(a.level)}</span></td>` +
          `<td><strong>${esc(a.title)}</strong></td><td class="muted">${esc(a.message)}</td></tr>`
        ).join("") + `</tbody></table>`
      : `<div class="muted">No recent daemon alerts.</div>`;
    const tail = `<pre class="log-pre">${esc((data.log_tail || []).join("\n") || "No log lines available.")}</pre>`;
    openModal("Daemon Alerts & Log Tail", alertsHtml + tail);
  }

  /* ---- SAFE HEALTH-POLLED RESTART ---- */
  async function handleRestart() {
    if (isRestarting) return;
    if (!confirm("Restart MCX daemon now?")) return;
    isRestarting = true;
    const oldBootNum = Number(document.body.dataset.boot || 0);
    const startedAt = Date.now();
    const btn = $("btn-restart");
    btn.disabled = true;
    btn.classList.remove("needs-restart");
    btn.classList.add("busy");
    btn.textContent = "Restarting… 0s";
    $("feed-dot").className = "dot warn";
    setText("feed-pill", "Feed: RESTARTING", "pill amber");

    if (activeEventSource) {
      try { activeEventSource.close(); } catch (_) {}
      activeEventSource = null;
    }

    try {
      await postJson("/api/restart");
    } catch (_) {
      // Server may terminate before flushing response
    }

    const deadline = startedAt + 60000;
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    await sleep(1000);

    while (Date.now() < deadline) {
      const elapsed = Math.max(1, Math.floor((Date.now() - startedAt) / 1000));
      btn.textContent = `Restarting… ${elapsed}s`;
      try {
        const ctrl = new AbortController();
        const tid = setTimeout(() => ctrl.abort(), 1800);
        const res = await fetch("/health", { cache: "no-store", signal: ctrl.signal });
        clearTimeout(tid);
        if (res.ok) {
          const data = await res.json();
          const newBootNum = Number(data && data.boot_ts ? data.boot_ts : 0);
          if (data && data.ok && newBootNum > oldBootNum + 0.05) {
            const rootRes = await fetch("/", { cache: "no-store" });
            if (rootRes.ok) {
              location.reload();
              return;
            }
          }
        }
      } catch (_) {
        // Expected while daemon is stopping & relaunching (~10-14s)
      }
      await sleep(500);
    }

    // Timeout fallback: restore UI & reconnect stream
    isRestarting = false;
    btn.disabled = false;
    btn.classList.remove("busy");
    btn.textContent = "Restart";
    connectStream();
  }

  async function copyTextWithFeedback(text, btn) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    if (btn) {
      const prev = btn.textContent;
      btn.textContent = "Copied ✓";
      setTimeout(() => { btn.textContent = prev; }, 1800);
    }
  }

  /* ---- COPY DECISION BRIEF ---- */
  async function copyDecisionBrief() {
    const md = forensicsCache && forensicsCache.brief_md;
    if (!md) return;
    await copyTextWithFeedback(md, $("f-copy-brief"));
  }

  /* ---- TAB 3: INSTRUMENT LAB ---- */
  async function loadInstrumentLab(sym) {
    if (sym) labSymbol = String(sym).toUpperCase();
    const res = await fetch(`/api/instrument_lab?symbol=${encodeURIComponent(labSymbol)}`, { cache: "no-store" });
    if (!res.ok) return;
    labCache = await res.json();
    if (labCache && labCache.selected && labCache.selected.symbol) {
      labSymbol = labCache.selected.symbol;
    }
    renderInstrumentLab(labCache);
  }

  function toggleStagedChange(id, item) {
    if (stagedChanges.has(id)) stagedChanges.delete(id);
    else stagedChanges.set(id, item);
    if (labCache) renderInstrumentLab(labCache);
  }

  function buildAgentChangeSpec() {
    if (!labCache || !labCache.selected || stagedChanges.size === 0) return "";
    const meta = labCache.meta || {};
    const sel = labCache.selected;
    const mat = sel.maturity || {};
    const cfgObj = sel.active_config || {};
    const items = [...stagedChanges.values()];
    const today = meta.today_iso || "YYYY-MM-DD";
    const slugDate = today.replace(/-/g, "");
    const newCp = `cp_${slugDate}_${sel.symbol.toLowerCase().replace(/[^a-z0-9]/g, "")}_lab_tune`;

    const warnings = [];
    if (!mat.gate_unlocked) {
      warnings.push(`SAMPLE GATE OVERRIDE: ${sel.symbol} only has ${mat.epoch_n}/${meta.min_trades_gate || 20} trades in the current epoch (${mat.label}). Confirm you intentionally want to override the 20-trade anti-overfit gate.`);
    }
    if (sel.profile_key === "NSE_STOCK" && items.some((x) => x.scope === "NSE_STOCK")) {
      warnings.push("PROFILE-WIDE CHANGE: One or more staged filter/timing/exit edits target NSE_STOCK and will affect all 8 NSE stocks.");
    }
    if (items.length > 2) {
      warnings.push(`CONFOUNDING RISK: ${items.length} changes staged simultaneously. Prefer 1–2 atomic changes per epoch for clean Before-vs-After attribution.`);
    }

    const lines = [
      `# MCX Desk — Systematic Instrument Change Spec`,
      `- **Date (IST):** ${today}`,
      `- **Target Instrument:** ${sel.symbol} (Profile: \`${sel.profile_key}\`, Lane: \`${sel.lane}\`)`,
      `- **Current Checkpoint:** \`${cfgObj.checkpoint || "—"}\` (\`config_hash\`: \`${cfgObj.config_hash || "—"}\`)`,
      `- **Sample Gate Status:** **${mat.label}** — ${mat.reason}`,
      `- **Performance Snapshot:** All=${mat.all_n}t (${mat.all_net_s}, PF ${mat.all_pf_s}, WR ${mat.all_wr_s}, Ex-Best ${mat.all_ex_best_s}, Last-10 ${mat.all_last10_s}) | Current Epoch=${mat.epoch_n}t (${mat.epoch_net_s}, PF ${mat.epoch_pf_s})`,
      ``,
    ];

    if (warnings.length) {
      lines.push(`## Guardrail Warnings`);
      warnings.forEach((w) => lines.push(`- ${w}`));
      lines.push(``);
    }

    lines.push(`## Proposed \`trading_params.py\` Changes (Apply Atomically)`);
    lines.push(`| # | Scope | \`trading_params.py\` Key | Current | Proposed | Quantitative Evidence |`);
    lines.push(`| :--- | :--- | :--- | :--- | :--- | :--- |`);
    items.forEach((it, idx) => {
      lines.push(
        `| ${idx + 1} | \`${it.scope}\` | \`${it.param_key}\` | ${it.old_val} | **${it.new_val}** | ${it.evidence} |`
      );
    });

    lines.push(``);
    lines.push(`## Pre-Registered Monitoring & Revert Contract`);
    lines.push(`- **New Checkpoint Name:** \`${newCp}\``);
    lines.push(`- **Monitoring Window:** \`20\` closed trades on \`${sel.symbol}\` (auto-detected & tracked in \`checkpoints/config_ledger.jsonl\` via \`config_hash\` diff on next restart).`);
    lines.push(`- **Success Criteria:** Post-change epoch PF >= 1.15 and Net Expectancy improves vs prior epoch.`);
    lines.push(`- **Auto-Revert Trigger:** Revert immediately if after >= 10 trades epoch PF < 0.50 or Net <= -₹5,000.`);
    lines.push(``);
    lines.push(`## Agent Execution Checklist`);
    lines.push(`1. Edit ONLY \`/Users/raj/Desktop/MCX & Stock Options Trading/trading_params.py\` (apply the exact table above and update \`STRATEGY_CHECKPOINT = "${newCp}"\`).`);
    lines.push(`2. Do NOT edit \`/Users/raj/Desktop/Sahi\` or any backend strategy/execution/feed/daemon logic.`);
    lines.push(`3. Run the Verification Gate (\`py_compile\`, JS syntax check, \`ops/\` lint) and clean all \`__pycache__\`.`);
    lines.push(`4. Restart the MCX daemon and confirm Tab 3 (**Instrument Lab**) auto-logs the new \`config_hash\` diff and starts the \`0/20\` monitoring epoch.`);

    return lines.join("\n");
  }

  function renderStagedTray() {
    const items = [...stagedChanges.entries()];
    setText("lab-stage-count", `${items.length} Staged`, "pill " + (items.length ? "green" : "amber"));
    $("lab-stage-clear").classList.toggle("hidden", items.length === 0);
    $("lab-copy-spec").disabled = items.length === 0;

    const warnEl = $("lab-stage-warnings");
    const preEl = $("lab-spec-pre");
    if (!items.length) {
      warnEl.classList.add("hidden");
      preEl.classList.add("hidden");
      patchHtml(
        $("lab-stage-chips"),
        `<span class="muted">No changes staged yet. Use Stage buttons in Setups, Filters, Mix &amp; Match, Timings, or Exits below.</span>`
      );
      return;
    }

    const sel = labCache && labCache.selected ? labCache.selected : {};
    const mat = sel.maturity || {};
    const warns = [];
    if (!mat.gate_unlocked) {
      warns.push(`Sample Gate Warning: ${sel.symbol} is ${mat.label} — staging overrides the 20-trade anti-overfit gate.`);
    }
    if (sel.profile_key === "NSE_STOCK" && items.some(([, v]) => v.scope === "NSE_STOCK")) {
      warns.push("Profile Scope Warning: NSE_STOCK filter/timing/exit edits apply to all 8 NSE stocks.");
    }
    if (items.length > 2) {
      warns.push(`Confounding Warning: ${items.length} simultaneous changes make Before-vs-After attribution harder.`);
    }
    warnEl.classList.toggle("hidden", warns.length === 0);
    patchHtml(warnEl, warns.map((w) => `<div>⚠ ${esc(w)}</div>`).join(""));

    patchHtml(
      $("lab-stage-chips"),
      items.map(([id, it]) =>
        `<button class="wi-chip" data-unstage-id="${esc(id)}" title="Click to remove">${esc(it.title)} ×</button>`
      ).join("")
    );

    const specMd = buildAgentChangeSpec();
    preEl.classList.remove("hidden");
    preEl.textContent = specMd;
  }

  function renderInstrumentLab(data) {
    if (!data || !data.selected) return;
    const sel = data.selected;
    const mat = sel.maturity || {};
    const cfgObj = sel.active_config || {};

    patchHtml(
      $("lab-roster"),
      (data.roster || []).map((r) =>
        `<div class="lab-roster-item ${r.selected ? "active" : ""}" data-lab-sym="${esc(r.symbol)}">` +
        `<div class="lab-r-top">` +
        `<span class="lab-r-sym">${esc(r.symbol)} <span class="lab-r-sub">${r.lots}L · ${esc(r.setups_s)}</span></span>` +
        `<strong class="${signCls(r.net_sign)}">${esc(r.net_s)}</strong>` +
        `</div>` +
        `<div class="lab-r-bot">` +
        `<span class="pill ${tonePill(r.maturity_tone)}">${esc(r.maturity)}</span>` +
        `<span class="lab-r-sub">PF ${esc(r.pf_s)} · L10 <span class="${signCls(r.last10_sign)}">${esc(r.last10_s)}</span></span>` +
        `</div></div>`
      ).join("")
    );

    setText("lab-sym-title", sel.symbol);
    setText("lab-lane-pill", `${sel.lane.replace("_", " ")} · ${sel.profile_key}`, "pill");
    setText("lab-maturity-pill", mat.label || "—", "pill " + tonePill(mat.tone));
    setText("lab-hash-pill", `hash: ${cfgObj.config_hash || "—"}`, "pill");
    setText("lab-filter-scope-pill", `${sel.profile_key} FILTERS`, "pill amber");
    setText("lab-ledger-pill", `${data.meta?.ledger_entries || 0} Epochs`, "pill");

    const lotsSel = $("lab-lots-sel");
    const maxLots = Math.max(3, cfgObj.max_lots_cap || 3);
    const lotsSig = `${sel.symbol}:${cfgObj.lots}:${maxLots}`;
    if (lotsSel.__sig !== lotsSig) {
      lotsSel.__sig = lotsSig;
      let opts = "";
      for (let i = 0; i <= maxLots; i++) {
        opts += `<option value="${i}">${i === 0 ? "0 (Disable)" : `${i} Lot${i > 1 ? "s" : ""}`}${i === cfgObj.lots ? " (Active)" : ""}</option>`;
      }
      lotsSel.innerHTML = opts;
      lotsSel.value = String(cfgObj.lots);
    }

    const winSel = $("lab-win-sel");
    const winPresets = cfgObj.is_mcx
      ? [
          [cfgObj.entry_window_s, `${cfgObj.entry_window_s} (Active)`],
          ["1530–2100 IST", "1530–2100 IST (EU+US)"],
          ["1730–2100 IST", "1730–2100 IST (US Only)"],
          ["1330–2000 IST", "1330–2000 IST (Cut Late)"],
        ]
      : [
          [cfgObj.entry_window_s, `${cfgObj.entry_window_s} (Active)`],
          ["0930–1130 IST", "0930–1130 IST (Morning Only)"],
          ["0930–1330 IST", "0930–1330 IST (Skip Close)"],
          ["1000–1445 IST", "1000–1445 IST (Skip Open)"],
        ];
    const winSig = `${sel.symbol}:${cfgObj.entry_window_s}`;
    if (winSel.__sig !== winSig) {
      winSel.__sig = winSig;
      const seen = new Set();
      winSel.innerHTML = winPresets
        .filter(([v]) => { if (seen.has(v)) return false; seen.add(v); return true; })
        .map(([v, lbl]) => `<option value="${esc(v)}">${esc(lbl)}</option>`)
        .join("");
      winSel.value = cfgObj.entry_window_s;
    }

    const recs = sel.recommendations || [];
    const btnPassed = $("lab-stage-passed");
    btnPassed.textContent = recs.length ? `Stage Gate-Passed (${recs.length})` : "No Gate-Passed Edits";
    btnPassed.disabled = recs.length === 0;

    patchHtml(
      $("lab-gate-bar"),
      `<span><strong class="${mat.tone === "pos" ? "pos" : mat.tone === "neg" ? "neg" : "amb"}">${esc(mat.label)}</strong> · ${esc(mat.reason)}</span>` +
      `<span class="muted">Epoch: <strong class="${signCls(mat.epoch_net_sign)}">${esc(mat.epoch_net_s)}</strong> (PF ${esc(mat.epoch_pf_s)}) · All-Time: <strong class="${signCls(mat.all_net_sign)}">${esc(mat.all_net_s)}</strong> (${mat.all_n}t, PF ${esc(mat.all_pf_s)})</span>`
    );

    patchHtml(
      $("lab-cfg-grid"),
      [
        ["Active Lots", `${cfgObj.lots} Lots`, `Max cap ${cfgObj.max_lots_cap}L · FIXED_LOTS`],
        ["Entry Window", cfgObj.entry_window_s, `SL ATR ×${cfgObj.sl_atr_mult}`],
        ["Active Setups", `${(cfgObj.active_setups || []).length} Enabled`, (cfgObj.active_setups || []).join(", ") || "None"],
        ["Profile Filters", cfgObj.filters_s, `${sel.profile_key} profile`],
        ["Exit Ladder", cfgObj.ladder_s ? cfgObj.ladder_s.split("→").pop().trim() : "—", cfgObj.ladder_s || "—"],
      ].map(([k, v, s]) =>
        `<div class="lab-cfg-box"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div><div class="s" title="${esc(s)}">${esc(s)}</div></div>`
      ).join("")
    );

    patchHtml(
      $("lab-setups-tbody"),
      (sel.setups || []).length === 0
        ? `<tr><td colspan="11" class="empty">No setups configured</td></tr>`
        : (sel.setups || []).map((s) => {
            const sid = `setup:${sel.symbol}:${s.setup}`;
            const isStaged = stagedChanges.has(sid);
            const actLbl = isStaged ? "Staged ✓" : (s.enabled ? "Stage Disable" : "Stage Enable");
            return (
              `<tr class="${s.enabled ? "" : "muted-row"}">` +
              `<td><strong>${esc(s.setup)}</strong></td>` +
              `<td><span class="pill ${s.enabled ? "green" : ""}">${s.enabled ? "ENABLED" : "DISABLED"}</span></td>` +
              `<td class="num">${esc(s.wl_s)}</td>` +
              `<td class="num">${s.ep_n}</td>` +
              `<td class="num">${esc(s.wr_s)}</td>` +
              `<td class="num">${esc(s.pf_s)}</td>` +
              `<td class="num ${signCls(s.net_sign)}"><strong>${esc(s.net_s)}</strong></td>` +
              `<td class="num muted">${esc(s.ex_best_s)}</td>` +
              `<td class="num ${signCls(s.last10_sign)}">${esc(s.last10_s)}</td>` +
              `<td><span class="pill ${tonePill(s.verdict_tone)}">${esc(s.verdict)}</span></td>` +
              `<td class="num"><button class="btn-xs ${isStaged ? "staged" : ""}" data-stage-setup="${esc(s.setup)}">${actLbl}</button></td>` +
              `</tr>`
            );
          }).join("")
    );

    const combos = sel.filter_combos || [];
    const redun = sel.redundant_pairs || [];
    let comboHtml = "";
    combos.forEach((c) => {
      const cid = `combo:${sel.profile_key}:${c.id}`;
      const isStaged = stagedChanges.has(cid);
      comboHtml +=
        `<div class="lab-combo-row">` +
        `<div><span class="pill green">MIX &amp; MATCH PASS</span> <strong>${esc(c.title)}</strong> ` +
        `<span class="sub-txt">n=${c.n} · Impact <strong class="pos">${esc(c.impact_s)}</strong> (+${esc(c.marginal_over_single_s)} over single) · Avg ${esc(c.avg_r_s)} · Day-Win ${esc(c.day_win_s)} · ${esc(c.collateral_s)}</span></div>` +
        `<button class="btn-xs ${isStaged ? "staged" : ""}" data-stage-combo="${esc(c.id)}">${isStaged ? "Staged ✓" : "Stage Pair"}</button>` +
        `</div>`;
    });
    redun.forEach((rp) => {
      comboHtml +=
        `<div class="lab-combo-row redundant">` +
        `<div><span class="pill amber">REDUNDANT PAIR</span> <strong>${esc(rp.pair)}</strong> ` +
        `<span class="sub-txt">${esc(rp.overlap_pct_s)} overlap — ${esc(rp.detail)}</span></div>` +
        `</div>`;
    });
    patchHtml($("lab-combos-wrap"), comboHtml);

    patchHtml(
      $("lab-filters-tbody"),
      (sel.filters || []).length === 0
        ? `<tr><td colspan="10" class="empty">No filter telemetry for this profile</td></tr>`
        : (sel.filters || []).map((f) => {
            const fid = `filter:${sel.profile_key}:${f.key}`;
            const isStaged = stagedChanges.has(fid);
            const btnTxt = isStaged ? "Staged ✓" : (f.mode === "LIVE" ? "Stage Loosen" : "Stage Promote");
            return (
              `<tr>` +
              `<td title="${esc(f.key)}"><strong>${esc(f.label)}</strong><span class="sub-txt">${esc(f.key)}</span></td>` +
              `<td><span class="pill ${f.mode === "LIVE" ? "green" : f.mode === "SHADOW" ? "amber" : ""}">${esc(f.mode)}</span></td>` +
              `<td class="num"><span class="${signCls(f.sym_net_sign)}">${esc(f.sym_net_s)}</span> <span class="sub-txt">${esc(f.sym_wl_s)}</span></td>` +
              `<td class="num"><span class="${signCls(f.lane_net_sign)}">${esc(f.lane_net_s)}</span> <span class="sub-txt">${esc(f.lane_wl_s)}</span></td>` +
              `<td class="num">${esc(f.lane_r_s)}</td>` +
              `<td class="num ${signCls(f.impact_sign)}"><strong>${esc(f.impact_s)}</strong></td>` +
              `<td class="num">${esc(f.day_win_s)}</td>` +
              `<td class="muted">${esc(f.collateral_s)}</td>` +
              `<td><span class="pill ${tonePill(f.verdict_tone)}">${esc(f.verdict)}</span></td>` +
              `<td class="num"><button class="btn-xs ${isStaged ? "staged" : ""}" data-stage-filter="${esc(f.key)}">${btnTxt}</button></td>` +
              `</tr>`
            );
          }).join("")
    );

    patchHtml(
      $("lab-timings-tbody"),
      (sel.timings || []).length === 0
        ? `<tr><td colspan="7" class="empty">No hourly timing data for ${esc(sel.symbol)}</td></tr>`
        : (sel.timings || []).map((t) => {
            const tid = `timing:${sel.symbol}:${t.hour_id}`;
            const isStaged = stagedChanges.has(tid);
            return (
              `<tr>` +
              `<td><strong>${esc(t.label)}</strong></td>` +
              `<td class="num">${esc(t.sym_wl_s)}</td>` +
              `<td class="num">${esc(t.sym_wr_s)}</td>` +
              `<td class="num ${signCls(t.sym_net_sign)}"><strong>${esc(t.sym_net_s)}</strong></td>` +
              `<td class="num ${signCls(t.lane_net_sign)}">${esc(t.lane_net_s)}</td>` +
              `<td><span class="pill ${tonePill(t.verdict_tone)}">${esc(t.verdict)}</span></td>` +
              `<td class="num"><button class="btn-xs ${isStaged ? "staged" : ""}" data-stage-timing="${esc(t.hour_id)}">${isStaged ? "Staged ✓" : "Stage Avoid"}</button></td>` +
              `</tr>`
            );
          }).join("")
    );

    patchHtml(
      $("lab-exits-tbody"),
      (sel.exits || []).length === 0
        ? `<tr><td colspan="7" class="empty">No paired shadow exit data</td></tr>`
        : (sel.exits || []).map((ex) => {
            const eid = `exit:${sel.profile_key}:${ex.variant}`;
            const isStaged = stagedChanges.has(eid);
            return (
              `<tr class="${ex.promote_ready ? "active-row" : ""}">` +
              `<td><strong>${esc(ex.variant)}</strong></td>` +
              `<td class="num ${signCls(ex.sym_net_sign)}">${esc(ex.sym_net_s)}</td>` +
              `<td class="num ${signCls(ex.sym_delta_sign)}">${esc(ex.sym_delta_s)}</td>` +
              `<td class="num ${signCls(ex.lane_delta_sign)}"><strong>${esc(ex.lane_delta_s)}</strong></td>` +
              `<td class="num">${esc(ex.lane_day_win_s)}</td>` +
              `<td><span class="pill ${tonePill(ex.verdict_tone)}">${esc(ex.verdict)}</span></td>` +
              `<td class="num">${ex.is_live ? "—" : `<button class="btn-xs ${isStaged ? "staged" : ""}" data-stage-exit="${esc(ex.variant)}">${isStaged ? "Staged ✓" : "Stage Exit"}</button>`}</td>` +
              `</tr>`
            );
          }).join("")
    );

    patchHtml(
      $("lab-history-tbody"),
      (sel.change_history || []).length === 0
        ? `<tr><td colspan="7" class="empty">No config epochs recorded yet</td></tr>`
        : (sel.change_history || []).map((h) =>
            `<tr class="${h.is_current ? "active-row" : ""}">` +
            `<td><strong>${esc(h.date)}</strong><span class="sub-txt">${esc(h.config_hash)}</span></td>` +
            `<td class="muted">${esc(h.checkpoint)}</td>` +
            `<td>${esc(h.diff_summary)}</td>` +
            `<td class="muted">${esc(h.before_s)}</td>` +
            `<td>${esc(h.after_s)}</td>` +
            `<td class="num ${signCls(h.after_net_sign)}"><strong>${esc(h.after_net_s)}</strong></td>` +
            `<td><span class="pill ${tonePill(h.status_tone)}">${esc(h.status)}</span></td>` +
            `</tr>`
          ).join("")
    );

    renderStagedTray();
  }

  /* ---- EVENTS ---- */
  document.addEventListener("click", async (ev) => {
    const tabBtn = ev.target.closest(".topbar .tab-btn");
    if (tabBtn) { switchTab(tabBtn.dataset.tab); return; }

    const subBtn = ev.target.closest("#f-subtabs .tab-btn");
    if (subBtn) {
      activeSub = subBtn.dataset.sub;
      document.querySelectorAll("#f-subtabs .tab-btn").forEach((b) => b.classList.toggle("active", b === subBtn));
      document.querySelectorAll(".sub-pane").forEach((p) => p.classList.toggle("active", p.id === `sub-${activeSub}`));
      return;
    }

    const scBtn = ev.target.closest("#f-scope-seg .tab-btn");
    if (scBtn) {
      fScope = scBtn.dataset.scope;
      document.querySelectorAll("#f-scope-seg .tab-btn").forEach((b) => b.classList.toggle("active", b === scBtn));
      loadForensics();
      return;
    }

    const bSeg = ev.target.closest("#hm-bucket-seg .tab-btn");
    if (bSeg) {
      hmBucket = bSeg.dataset.bucket;
      excludeSlots.clear();
      document.querySelectorAll("#hm-bucket-seg .tab-btn").forEach((b) => b.classList.toggle("active", b === bSeg));
      loadForensics();
      return;
    }

    const mSeg = ev.target.closest("#hm-metric-seg .tab-btn");
    if (mSeg) {
      hmMetric = mSeg.dataset.metric;
      document.querySelectorAll("#hm-metric-seg .tab-btn").forEach((b) => b.classList.toggle("active", b === mSeg));
      if (forensicsCache) renderHeatmap(forensicsCache.overview?.heatmap);
      return;
    }

    const clearPrune = ev.target.closest("#f-clear-prune");
    if (clearPrune) {
      excludeSetups.clear();
      excludeSymbols.clear();
      excludeSlots.clear();
      loadForensics();
      return;
    }

    const muteBtn = ev.target.closest("[data-mute-type]");
    if (muteBtn) {
      ev.stopPropagation();
      toggleMute(muteBtn.dataset.muteType, muteBtn.dataset.muteVal);
      return;
    }

    const scopeSymBtn = ev.target.closest("[data-scope-symbol]");
    if (scopeSymBtn) {
      ev.stopPropagation();
      const sym = scopeSymBtn.dataset.scopeSymbol;
      const sel = $("f-symbol");
      sel.value = (sel.value === sym) ? "ALL" : sym;
      loadForensics();
      return;
    }

    const jumpSymRow = ev.target.closest("[data-jump-symbol]");
    if (jumpSymRow) {
      const sym = jumpSymRow.dataset.jumpSymbol;
      const sel = $("f-symbol");
      if (![...sel.options].some((o) => o.value === sym)) {
        const opt = document.createElement("option");
        opt.value = sym;
        opt.textContent = sym;
        sel.appendChild(opt);
      }
      sel.value = sym;
      $("f-lane").value = "ALL";
      switchTab("forensics");
      return;
    }

    const expRow = ev.target.closest("[data-expand]");
    if (expRow) {
      const k = expRow.dataset.expand;
      if (expandedKeys.has(k)) expandedKeys.delete(k); else expandedKeys.add(k);
      if (forensicsCache) renderForensics(forensicsCache);
      return;
    }

    const regRow = ev.target.closest("[data-regime-cp]");
    if (regRow) {
      const cp = regRow.dataset.regimeCp;
      $("f-checkpoint").value = ($("f-checkpoint").value === cp) ? "ALL" : cp;
      loadForensics();
      return;
    }

    const trRow = ev.target.closest("[data-trade-id]");
    if (trRow && !ev.target.closest("button")) {
      openTradeModal(trRow.dataset.tradeId);
      return;
    }

    const flatBtn = ev.target.closest("[data-flatten]");
    if (flatBtn) {
      if (!confirm(`Close open position ${flatBtn.dataset.flatten}?`)) return;
      try {
        await postJson("/api/position/flatten", { trade_id: flatBtn.dataset.flatten });
      } catch (err) {
        openModal("Flatten Failed", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
      }
      return;
    }

    const laneBtn = ev.target.closest("[data-lane-toggle]");
    if (laneBtn) {
      const paused = laneBtn.dataset.paused !== "1";
      try {
        await postJson("/api/lane/pause", { lane: laneBtn.dataset.laneToggle, paused });
      } catch (err) {
        openModal("Lane Control Failed", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
      }
      return;
    }

    // Tab 3: Instrument Lab interactions
    const labItem = ev.target.closest("[data-lab-sym]");
    if (labItem) {
      stagedChanges.clear();
      loadInstrumentLab(labItem.dataset.labSym);
      return;
    }

    const unstageBtn = ev.target.closest("[data-unstage-id]");
    if (unstageBtn) {
      stagedChanges.delete(unstageBtn.dataset.unstageId);
      if (labCache) renderInstrumentLab(labCache);
      return;
    }

    const stSetup = ev.target.closest("[data-stage-setup]");
    if (stSetup && labCache && labCache.selected) {
      const sel = labCache.selected;
      const sname = stSetup.dataset.stageSetup;
      const row = (sel.setups || []).find((x) => x.setup === sname);
      if (row) {
        const id = `setup:${sel.symbol}:${sname}`;
        const paramKey = sel.profile_key === "NSE_STOCK"
          ? `SYMBOL_ALLOWED_SETUPS['${sel.symbol}']`
          : `PROFILE_CONFIGS['${sel.profile_key}']['allowed_setups']`;
        toggleStagedChange(id, {
          scope: sel.symbol,
          title: `${row.enabled ? "Disable" : "Enable"} ${sname}`,
          param_key: paramKey,
          old_val: `${sname} ${row.enabled ? "ENABLED" : "DISABLED"}`,
          new_val: `${sname} ${row.enabled ? "REMOVED" : "ENABLED"}`,
          evidence: `All=${row.wl_s}, Epoch n=${row.ep_n}, WR ${row.wr_s}, PF ${row.pf_s}, Net ${row.net_s}, Last-10 ${row.last10_s}`,
        });
      }
      return;
    }

    const stFilter = ev.target.closest("[data-stage-filter]");
    if (stFilter && labCache && labCache.selected) {
      const sel = labCache.selected;
      const fk = stFilter.dataset.stageFilter;
      const row = (sel.filters || []).find((x) => x.key === fk);
      if (row) {
        const id = `filter:${sel.profile_key}:${fk}`;
        toggleStagedChange(id, {
          scope: sel.profile_key,
          title: `${fk}: ${row.mode}→${row.proposed_mode}`,
          param_key: `FILTER_ACTION_BY_PROFILE['${sel.profile_key}']['${fk}']`,
          old_val: `"${row.mode}"`,
          new_val: `"${row.proposed_mode}"`,
          evidence: `Sym=${row.sym_net_s} (${row.sym_wl_s}) | Lane=${row.lane_net_s} (${row.lane_wl_s}, Impact ${row.impact_s}, Day-Win ${row.day_win_s}, ${row.collateral_s})`,
        });
      }
      return;
    }

    const stCombo = ev.target.closest("[data-stage-combo]");
    if (stCombo && labCache && labCache.selected) {
      const sel = labCache.selected;
      const cidRaw = stCombo.dataset.stageCombo;
      const c = (sel.filter_combos || []).find((x) => x.id === cidRaw);
      if (c) {
        const id = `combo:${sel.profile_key}:${c.id}`;
        toggleStagedChange(id, {
          scope: sel.profile_key,
          title: `Pair: ${c.title}`,
          param_key: `FILTER_ACTION_BY_PROFILE['${sel.profile_key}'] (2 filters)`,
          old_val: c.changes.map((x) => `${x.filter}=${x.old}`).join(", "),
          new_val: c.changes.map((x) => `${x.filter}=${x.new}`).join(", "),
          evidence: `Mix&Match n=${c.n}, Impact ${c.impact_s} (+${c.marginal_over_single_s} vs single), Avg ${c.avg_r_s}, Day-Win ${c.day_win_s}, ${c.collateral_s}`,
        });
      }
      return;
    }

    const stTiming = ev.target.closest("[data-stage-timing]");
    if (stTiming && labCache && labCache.selected) {
      const sel = labCache.selected;
      const hid = stTiming.dataset.stageTiming;
      const row = (sel.timings || []).find((x) => x.hour_id === hid);
      if (row) {
        const id = `timing:${sel.symbol}:${hid}`;
        toggleStagedChange(id, {
          scope: sel.profile_key,
          title: `Avoid ${row.label} IST`,
          param_key: `PROFILE_CONFIGS['${sel.profile_key}'] entry window / blackout`,
          old_val: sel.active_config?.entry_window_s || "Active",
          new_val: `Exclude ${row.label} IST`,
          evidence: `Sym=${row.sym_net_s} (${row.sym_wl_s}, WR ${row.sym_wr_s}) | Lane=${row.lane_net_s}`,
        });
      }
      return;
    }

    const stExit = ev.target.closest("[data-stage-exit]");
    if (stExit && labCache && labCache.selected) {
      const sel = labCache.selected;
      const vname = stExit.dataset.stageExit;
      const row = (sel.exits || []).find((x) => x.variant === vname);
      if (row) {
        const id = `exit:${sel.profile_key}:${vname}`;
        toggleStagedChange(id, {
          scope: sel.profile_key,
          title: `Promote Exit ${vname}`,
          param_key: `PROFILE_CONFIGS['${sel.profile_key}'] exit ladder`,
          old_val: "LIVE",
          new_val: vname,
          evidence: `Sym Δ=${row.sym_delta_s} | Lane Δ=${row.lane_delta_s}, Day-Win ${row.lane_day_win_s} (${row.verdict})`,
        });
      }
      return;
    }
  });

  ["f-lane", "f-symbol", "f-variant", "f-checkpoint"].forEach((id) => {
    $(id).addEventListener("change", loadForensics);
  });

  $("lab-lots-sel").addEventListener("change", () => {
    if (!labCache || !labCache.selected) return;
    const sel = labCache.selected;
    const cur = sel.active_config.lots;
    const next = Number($("lab-lots-sel").value);
    const id = `lots:${sel.symbol}`;
    if (next === cur) {
      stagedChanges.delete(id);
    } else {
      stagedChanges.set(id, {
        scope: sel.symbol,
        title: `Lots ${cur}→${next}`,
        param_key: `FIXED_LOTS_BY_SYMBOL['${sel.symbol}']`,
        old_val: String(cur),
        new_val: String(next),
        evidence: `All=${sel.maturity.all_n}t (${sel.maturity.all_net_s}, PF ${sel.maturity.all_pf_s}), Epoch=${sel.maturity.epoch_n}t (${sel.maturity.epoch_net_s})`,
      });
    }
    renderInstrumentLab(labCache);
  });

  $("lab-win-sel").addEventListener("change", () => {
    if (!labCache || !labCache.selected) return;
    const sel = labCache.selected;
    const cur = sel.active_config.entry_window_s;
    const next = $("lab-win-sel").value;
    const id = `window:${sel.profile_key}`;
    if (next === cur) {
      stagedChanges.delete(id);
    } else {
      stagedChanges.set(id, {
        scope: sel.profile_key,
        title: `Window ${next}`,
        param_key: `PROFILE_CONFIGS['${sel.profile_key}'].entry_start/end_hhmm`,
        old_val: cur,
        new_val: next,
        evidence: `Profile window adjustment for ${sel.profile_key} (current ${cur})`,
      });
    }
    renderInstrumentLab(labCache);
  });

  $("lab-stage-passed").addEventListener("click", () => {
    if (!labCache || !labCache.selected) return;
    (labCache.selected.recommendations || []).forEach((r) => {
      stagedChanges.set(r.id, {
        scope: r.scope,
        title: r.title,
        param_key: r.param_key,
        old_val: r.old_val,
        new_val: r.new_val,
        evidence: r.evidence,
      });
    });
    renderInstrumentLab(labCache);
  });

  $("lab-stage-clear").addEventListener("click", () => {
    stagedChanges.clear();
    if (labCache) renderInstrumentLab(labCache);
  });

  $("lab-copy-spec").addEventListener("click", async () => {
    const spec = buildAgentChangeSpec();
    if (!spec) return;
    await copyTextWithFeedback(spec, $("lab-copy-spec"));
  });

  $("lab-refresh").addEventListener("click", () => loadInstrumentLab(labSymbol));

  $("f-reset").addEventListener("click", () => {
    fScope = "all";
    document.querySelectorAll("#f-scope-seg .tab-btn").forEach((b) =>
      b.classList.toggle("active", b.dataset.scope === "all")
    );
    $("f-lane").value = "ALL";
    $("f-symbol").value = "ALL";
    $("f-variant").value = "LIVE";
    $("f-checkpoint").value = "ALL";
    excludeSetups.clear();
    excludeSymbols.clear();
    excludeSlots.clear();
    loadForensics();
  });

  $("f-refresh").addEventListener("click", loadForensics);
  $("f-copy-brief").addEventListener("click", copyDecisionBrief);
  $("btn-logs").addEventListener("click", openLogsModal);
  $("modal-close").addEventListener("click", closeModal);
  $("modal-backdrop").addEventListener("click", (e) => {
    if (e.target === $("modal-backdrop")) closeModal();
  });

  $("btn-flatten-all").addEventListener("click", async () => {
    if (!confirm("Emergency flatten ALL open paper positions?")) return;
    try {
      await postJson("/api/positions/flatten_all");
    } catch (err) {
      openModal("Flatten All Failed", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
    }
  });

  $("btn-restart").addEventListener("click", handleRestart);

  /* ---- SSE LIVE STREAM ---- */
  function connectStream() {
    if (activeEventSource) {
      try { activeEventSource.close(); } catch (_) {}
    }
    fetch("/api/state", { cache: "no-store" }).then((r) => r.json()).then(renderLive).catch(() => {});
    activeEventSource = new EventSource("/api/stream");
    activeEventSource.onmessage = (ev) => {
      try { renderLive(JSON.parse(ev.data)); } catch (_) {}
    };
    activeEventSource.onerror = () => {
      if (isRestarting) return;
      $("feed-dot").className = "dot neg";
      setText("feed-pill", "Feed: RECONNECTING", "pill red");
    };
  }

  switchTab(activeTab);
  connectStream();
})();
