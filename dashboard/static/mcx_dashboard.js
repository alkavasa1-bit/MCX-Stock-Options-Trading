/* MCX Paper Desk — Pure Dumb-Glass UI Renderer (Zero Client Math) */
(() => {
  "use strict";

  let CSRF = document.body.dataset.csrf || "";
  const PAGE_BOOT = Number(document.body.dataset.boot || 0);
  let activeTab = location.hash === "#forensics" ? "forensics" : (location.hash === "#lab" ? "lab" : "live");
  let activeSub = "overview";
  let fScope = "all";
  let hmBucket = "session";
  let hmMetric = "net";
  let forensicsCache = null;
  let labSymbol = "CRUDEOIL";
  let labCache = null;
  let labBusy = false;
  let activeEventSource = null;
  let isRestarting = false;

  const expandedKeys = new Set();
  const excludeSetups = new Set();
  const excludeSymbols = new Set();
  const excludeSlots = new Set();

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

  async function refreshCsrfToken() {
    try {
      const r = await fetch("/", { cache: "no-store" });
      if (!r.ok) return false;
      const html = await r.text();
      const m = html.match(/data-csrf="([^"]+)"/);
      if (m && m[1] && m[1] !== CSRF) {
        CSRF = m[1];
        document.body.dataset.csrf = CSRF;
        return true;
      }
    } catch (_) {}
    return false;
  }

  async function postJson(url, body = {}, _retried = false) {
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
      if (res.status === 403 && !_retried && String(data.error || "").includes("X-Titanium-Token")) {
        if (await refreshCsrfToken()) {
          return postJson(url, body, true);
        }
        try {
          const hr = await fetch("/health", { cache: "no-store" });
          if (hr.ok) {
            const hd = await hr.json();
            const liveBoot = Number(hd && hd.boot_ts ? hd.boot_ts : 0);
            if (PAGE_BOOT > 0 && liveBoot > 0 && Math.abs(liveBoot - PAGE_BOOT) > 0.05) {
              location.reload();
              throw new Error("Daemon restarted — reloading dashboard to refresh token.");
            }
          }
        } catch (reloadErr) {
          if (String(reloadErr && reloadErr.message || "").includes("Daemon restarted")) throw reloadErr;
        }
      }
      const err = new Error(data.error || `Request failed (HTTP ${res.status})`);
      err.status = res.status;
      throw err;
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
    if (activeTab === "forensics") {
      loadForensics();
      if (activeSub === "v5micro") loadV5MicroShadow();
    }
    if (activeTab === "lab") loadInstrumentLab(labSymbol);
  }

  /* ---- TAB 1: LIVE DESK ---- */
  function renderLive(st) {
    if (isRestarting) return;
    const liveBoot = Number(st && st.boot_ts ? st.boot_ts : 0);
    if (PAGE_BOOT > 0 && liveBoot > PAGE_BOOT + 0.05) {
      isRestarting = true;
      location.reload();
      return;
    }
    const lv = st.live_view || {};
    const sm = lv.summary || {};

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

    patchHtml(
      $("ticker-strip"),
      (lv.tickers || []).map((t) =>
        `<div class="tk-item"><span class="tk-lbl">${esc(t.label)}</span>` +
        `<span>${esc(t.ltp_s)}</span>` +
        (t.chg_s ? `<span class="${signCls(t.sign)}">${esc(t.chg_s)}</span>` : "") +
        `</div>`
      ).join("")
    );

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
    setText("lv-ghosts-sub", `${sm.ghosts_live || 0} live blocked ghosts`);

    setText("lv-free", sm.free_cash_s || "—");
    setText("lv-risk", sm.open_risk_s || "₹0", "kpi-val " + (sm.open_risk_warn ? "neg" : ""));
    setText("lv-risk-pill", `${sm.open_count || 0} Open`, "pill " + (sm.open_count ? "amber" : ""));
    setText("lv-loss-rem", sm.policy_mode || sm.loss_rem_s || "Fixed-lot paper mode");
    setText("lv-sess", sm.session_val || "—", "kpi-val " + (sm.session_tone === "pos" ? "pos" : sm.session_tone === "neg" ? "neg" : "amb"));
    setText("lv-sess-pill", sm.session_val || "—", "pill " + tonePill(sm.session_tone));
    setText("lv-ttl", `Token ${sm.token_ttl_s || "—"}`);

    const lanes = lv.lanes || [];
    setText("lane-summary-pill", sm.lanes_summary_s || "0/0 Active", "pill " + tonePill(sm.lanes_summary_tone));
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

    const closed = lv.today_closed || [];
    setText("closed-meta", `${closed.length} Today`);
    patchHtml(
      $("closed-tbody"),
      closed.length === 0
        ? `<tr><td colspan="9" class="empty">No closed trades today</td></tr>`
        : closed.map((t) =>
            `<tr class="clickable" data-trade-id="${esc(t.trade_id)}">` +
            `<td class="muted">${esc(t.time_s)}</td>` +
            `<td><strong>${esc(t.contract)}</strong></td>` +
            `<td>${esc(t.setup)}</td>` +
            `<td class="muted">${esc(t.exit_reason)}</td>` +
            `<td class="num">${esc(t.hold_s)}</td>` +
            `<td class="num pos">${esc(t.mfe_s)}<span class="cell-sub">${esc(t.mfe_inr_s)}</span></td>` +
            `<td class="num amb">${esc(t.chg_s)}</td>` +
            `<td class="num ${signCls(t.sign)}"><strong>${esc(t.net_s)}</strong> <span class="sub-txt">${esc(t.r_s)}</span></td>` +
            `<td class="num">${t.gb_amb ? `<strong class="amb">${esc(t.gb_s)}</strong>` : `<span class="muted">${esc(t.gb_s)}</span>`} <span class="sub-txt">${esc(t.gb_r_s)}</span></td>` +
            `</tr>`
          ).join("")
    );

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
        `<td class="mv-read" title="${esc(r.mv_title_s || "")}">` +
          `<span class="${signCls(r.mv_mom_sign || 0)}">${esc(r.mv_mom_s || "—")}</span>` +
          (r.mv_meta_s ? `<span class="sub-txt">${esc(r.mv_meta_s)}</span>` : "") +
          (r.mv_sub_s ? `<span class="cell-sub ${r.mv_sub_tone === "pos" ? "pos" : (r.mv_sub_tone === "neg" ? "neg" : "")}">${esc(r.mv_sub_s)}</span>` : "") +
        `</td>` +
        `<td class="opt-read" title="${esc(r.opt_title_s || "")}">` +
          `<span class="pill ${tonePill(r.opt_tone)}">${esc(r.opt_verdict_s || "—")}${r.opt_ready && r.opt_score_s ? ` ${esc(r.opt_score_s)}` : ""}</span>` +
          `<span class="cell-sub opt-reason">${esc(r.opt_reason_s || "")}</span>` +
          (r.opt_day_s ? `<span class="cell-sub opt-day">${esc(r.opt_day_s)}</span>` : "") +
        `</td>` +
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
        ? `<button class="btn-xs" data-scope-symbol="${esc(r.key)}" title="Filter Forensics to ${esc(r.key)}">Scope</button>`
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
        `<div class="dr-item"><span class="dr-lbl">Ex-Best · Last 10</span><span class="dr-val"><span class="${signCls(d.ex_best_sign)}">${esc(d.ex_best_s)}</span> · <span class="${signCls(d.last10_sign)}">${esc(d.last10_s)}</span></span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Avg Hold</span><span class="dr-val">${esc(d.hold_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Avg MFE / MAE</span><span class="dr-val">${esc(d.mfe_mae_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Spread · IV Δ</span><span class="dr-val">${esc(d.spread_s)} · ${esc(d.iv_delta_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Exits (T·LK·SL·TM)</span><span class="dr-val">${esc(d.exits_s)}</span></div>` +
        `<div class="dr-item"><span class="dr-lbl">Shadow Δ · Giveback</span><span class="dr-val"><span class="${signCls(d.shadow_delta_sign)}">${esc(d.shadow_delta_s)}</span> · <span class="amb">${esc(d.gb_chg_s)}</span></span></div>` +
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
      `<button class="btn-xs ${r.muted ? "active-mute" : ""}" data-mute-type="slot" data-mute-val="${esc(r.id)}" title="Simulate skipping ${esc(r.label)}">${r.muted ? "Unmute" : "Mute"}</button></td>` +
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

    const parts = [
      f.lane === "ALL" ? "ALL LANES" : f.lane.replace("_", " "),
      f.symbol && f.symbol !== "ALL" ? f.symbol : null,
      f.variant !== "LIVE" ? f.variant : null,
      `${f.total_trades || 0} trades`,
    ].filter(Boolean);
    setText("f-meta-pill", parts.join(" · "), "pill " + (f.symbol && f.symbol !== "ALL" ? "amber" : ""));

    const ov = data.overview || {};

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
          `<span class="pill amber">WHAT-IF SIMULATION</span>` +
          `<span>Excluded <strong>${wi.excluded_count || 0}</strong> trades (${wi.remaining_n || 0} left)</span>` +
          `<span class="muted">|</span>` +
          `<span>Net: <span class="muted">${esc(wi.baseline_net_s)}</span> → <strong class="${signCls(wi.pruned_net_sign)}">${esc(wi.pruned_net_s)}</strong> ` +
          `(<strong class="${signCls(wi.delta_sign)}">Δ ${esc(wi.delta_s)}</strong>)</span>` +
          `<span class="muted">|</span>` +
          `<span>PF: <span class="muted">${esc(wi.baseline_pf_s)}</span> → <strong>${esc(wi.pruned_pf_s)}</strong></span>` +
          `</div>` +
          `<div class="whatif-chips">${chips}<button class="btn-sm" id="f-clear-prune" type="button">Clear Simulation</button></div>`
        );
      }
    }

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

    const sp = data.setups || {};
    renderLeaderboard("f-setups-tbody", sp.by_setup, "setup", "setup", false);
    renderLeaderboard("f-symbols-tbody", sp.by_symbol, "sym", "symbol", true);

    const lk = data.leaks || {};
    patchHtml(
      $("f-bakeoff-tbody"),
      (lk.shadow_bakeoff || []).length === 0
        ? `<tr><td colspan="11" class="empty">No paired shadow exit data in current filter</td></tr>`
        : (lk.shadow_bakeoff || []).map((b) =>
            `<tr class="${b.promote_ready ? "active-row" : (b.is_legacy ? "muted-row" : "")}">` +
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
        ? `<tr><td colspan="7" class="empty">No blocked setups in current filter</td></tr>`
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

    const rg = data.regimes || {};
    const cps = rg.checkpoints || [];
    setText("f-regimes-pill", `${cps.length} Versions`);
    patchHtml(
      $("f-regimes-tbody"),
      cps.length === 0
        ? `<tr><td colspan="10" class="empty">No version data</td></tr>`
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
        ? `<div class="empty">No entry quality buckets in current filter</div>`
        : (rg.micro || []).map((m) =>
            `<div class="f-bucket-box">` +
            `<div class="f-bucket-title"><span>${esc(m.title)}</span><span class="muted" style="font-size:10px;font-weight:500">${esc(m.metric)}</span></div>` +
            `<table><thead><tr>` +
            `<th>Bucket</th><th class="num">Trades</th><th class="num">WR</th><th class="num">Avg R</th><th class="num">Net ₹</th><th class="num">Giveback</th>` +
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

  /* ---- SUB-VIEW 5: V5 MICRO SHADOW ---- */
  async function loadV5MicroShadow() {
    const params = new URLSearchParams({ scope: fScope });
    const res = await fetch(`/api/v5_micro_shadow?${params.toString()}`, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    renderV5MicroShadow(data);
  }

  function renderGateTableRows(rows, emptyMsg) {
    if (!rows || !rows.length) {
      return `<tr><td colspan="10" class="empty">${esc(emptyMsg)}</td></tr>`;
    }
    return rows.map((r) =>
      `<tr>` +
      `<td><strong>${esc(r.head)}</strong><span class="sub-txt">${esc(r.setup)}</span></td>` +
      `<td class="num"><strong>${esc(r.progress_s)}</strong></td>` +
      `<td class="num">${esc(r.wl_s)} <span class="sub-txt">${esc(r.wr_s)}</span></td>` +
      `<td class="num ${signCls(r.net_sign)}"><strong>${esc(r.net_s)}</strong></td>` +
      `<td class="num ${signCls(r.slip15_sign)}"><strong>${esc(r.slip15_net_s)}</strong> <span class="sub-txt">${esc(r.slip15_r_s)}</span></td>` +
      `<td class="num amb">${esc(r.fee_drag_s)}</td>` +
      `<td class="num">${esc(r.top1_s)} · <span class="${signCls(r.ex_top2_sign)}">${esc(r.ex_top2_s)}</span></td>` +
      `<td class="num ${r.half_split_ok ? "pos" : "muted"}">${esc(r.half_split_s)}</td>` +
      `<td class="num">${esc(r.prob_pos_s)}</td>` +
      `<td><span class="pill ${tonePill(r.verdict_tone)}">${esc(r.verdict)}</span>` +
      (r.reasons_s && r.reasons_s !== "—" ? `<span class="sub-txt neg">${esc(r.reasons_s)}</span>` : "") +
      `</td>` +
      `</tr>`
    ).join("");
  }

  function renderV5MicroShadow(data) {
    if (!data || !data.ok) return;
    const sm = data.summary || {};
    setText("v5m-open-pill", `${sm.open_count || 0} Open`, "pill " + (sm.open_count ? "amber" : ""));
    setText("v5m-closed-pill", `${sm.closed_count || 0} Closed`, "pill");
    setText("v5m-verdict-pill", sm.verdict_label || "COLLECTING SAMPLE", "pill " + tonePill(sm.verdict_tone));

    const cards = [
      {
        label: "Micro Shadow Net P&L",
        value: sm.micro_net_s || "₹0",
        sign: sm.micro_net_sign || 0,
        pill: sm.micro_wr_s || "—",
        pill_tone: sm.micro_net_sign > 0 ? "pos" : (sm.micro_net_sign < 0 ? "neg" : "neu"),
        sub: `${sm.micro_wl_s || "0 (0W·0L)"} · Mean ${sm.micro_mean_r_s || "—"}`,
      },
      {
        label: "Open Micro Shadows",
        value: sm.open_unr_s || "₹0",
        sign: sm.open_unr_sign || 0,
        pill: `${sm.open_count || 0} Live`,
        pill_tone: sm.open_count ? "warn" : "neu",
        sub: "Mark-to-bid unrealized net P&L",
      },
      {
        label: "Primary Live Baseline",
        value: sm.base_net_s || "₹0",
        sign: sm.base_net_sign || 0,
        pill: `${sm.base_n || 0} Trades`,
        pill_tone: "neu",
        sub: `Same scope (${sm.since || "ALL"}) · Mean ${sm.base_mean_r_s || "—"}`,
      },
      {
        label: "Phase 3 Gate Progress",
        value: `${sm.pass_lanes || 0} Pass · ${sm.kill_lanes || 0} Kill`,
        sign: 0,
        pill: `${sm.total_lanes || 0} Lanes`,
        pill_tone: sm.verdict_tone || "neu",
        sub: `Micro Fee Drag ${sm.micro_fee_drag_s || "—"} (cap ≤ 25%)`,
      },
    ];
    patchHtml(
      $("v5m-summary-strip"),
      cards.map((c, idx) =>
        `<div class="wf-box ${idx === 0 ? "primary" : ""}">` +
        `<div class="kpi-top"><span class="k">${esc(c.label)}</span>` +
        `<span class="pill ${tonePill(c.pill_tone)}">${esc(c.pill)}</span></div>` +
        `<div class="v ${signCls(c.sign)}">${esc(c.value)}</div>` +
        `<div class="s">${esc(c.sub)}</div>` +
        `</div>`
      ).join("")
    );

    const openRows = data.open_positions || [];
    patchHtml(
      $("v5m-open-tbody"),
      openRows.length === 0
        ? `<tr><td colspan="10" class="empty">No open micro shadow positions</td></tr>`
        : openRows.map((p) =>
            `<tr class="${p.sign >= 0 ? "live-row live-pos" : "live-row live-neg"}">` +
            `<td><strong>${esc(p.contract)}</strong><span class="sub-txt">${esc(p.entry_time)}</span></td>` +
            `<td class="muted">${esc(p.lane)}</td>` +
            `<td>${esc(p.setup)}</td>` +
            `<td class="num">${esc(p.lots_s)}</td>` +
            `<td class="num">${esc(p.entry_s)}</td>` +
            `<td class="num">${esc(p.bid_s)}</td>` +
            `<td class="num">${esc(p.sl_s)}</td>` +
            `<td><span class="pill">${esc(p.stage)}</span></td>` +
            `<td class="num"><span class="pos">${esc(p.mfe_s)}</span> / <span class="muted">${esc(p.mae_s)}</span></td>` +
            `<td class="num ${signCls(p.sign)}"><strong>${esc(p.pnl_s)}</strong> <span class="sub-txt">${esc(p.r_s)}</span></td>` +
            `</tr>`
          ).join("")
    );

    patchHtml(
      $("v5m-lanes-tbody"),
      renderGateTableRows(data.lane_gates, "No closed micro shadow trades yet")
    );
    patchHtml(
      $("v5m-symbols-tbody"),
      renderGateTableRows(data.symbol_vetoes, "No symbol micro shadow trades yet")
    );

    const closedRows = data.recent_closed || [];
    patchHtml(
      $("v5m-closed-tbody"),
      closedRows.length === 0
        ? `<tr><td colspan="8" class="empty">No closed micro shadow trades in scope</td></tr>`
        : closedRows.map((t) =>
            `<tr>` +
            `<td class="muted">${esc(t.date_s)} <span class="sub-txt">${esc(t.time_s)}</span></td>` +
            `<td><strong>${esc(t.contract)}</strong></td>` +
            `<td class="muted">${esc(t.lane)}</td>` +
            `<td>${esc(t.setup)}</td>` +
            `<td class="muted">${esc(t.exit_reason)}</td>` +
            `<td class="num pos">${esc(t.mfe_s)}</td>` +
            `<td class="num amb">${esc(t.chg_s)}</td>` +
            `<td class="num ${signCls(t.sign)}"><strong>${esc(t.net_s)}</strong> <span class="sub-txt">${esc(t.r_s)}</span></td>` +
            `</tr>`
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
          `<td><strong>${esc(a.title)}</strong>${a.repeat_count > 1 ? ` <span class="pill amber">×${a.repeat_count}</span>` : ""}</td><td class="muted">${esc(a.message)}</td></tr>`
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
    } catch (err) {
      const status = Number(err && err.status ? err.status : 0);
      const msg = String(err && err.message ? err.message : err);
      if (msg.includes("Daemon restarted")) return;
      if (status >= 400) {
        isRestarting = false;
        btn.disabled = false;
        btn.classList.remove("busy");
        btn.textContent = "Restart";
        connectStream();
        openModal("Restart Failed", `<p class="neg">${esc(msg)}</p>`);
        return;
      }
      // Network drop is expected when daemon exits before flushing response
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
        // Expected while daemon is stopping & relaunching
      }
      await sleep(500);
    }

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

  async function copyDecisionBrief() {
    const md = forensicsCache && forensicsCache.brief_md;
    if (!md) return;
    await copyTextWithFeedback(md, $("f-copy-brief"));
  }

  /* ---- TAB 3: CLICKABLE INSTRUMENT LAB ---- */
  function showLabToast(text, tone = "pos", backup = "") {
    const el = $("lab-toast");
    if (!el) return;
    el.className = `lab-toast ${tone}`;
    const bk = backup ? `<span class="sub-txt">Backup: ${esc(backup)}</span>` : "";
    el.innerHTML = `<span>${esc(text)}${bk}</span><button class="btn-xs" id="lab-toast-close" type="button">Dismiss</button>`;
  }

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

  async function applyLabAction(payload) {
    if (labBusy) return;
    labBusy = true;
    try {
      const res = await postJson("/api/instrument_lab/apply", {
        symbol: labSymbol,
        ...payload,
      });
      if (res.lab) {
        labCache = res.lab;
        if (labCache.selected && labCache.selected.symbol) {
          labSymbol = labCache.selected.symbol;
        }
        renderInstrumentLab(labCache);
      } else {
        await loadInstrumentLab(labSymbol);
      }
      showLabToast(res.message || "Live setting updated.", "pos", res.backup || "");
    } catch (err) {
      showLabToast(err && err.message ? err.message : String(err), "neg");
      if (labCache) renderInstrumentLab(labCache);
    } finally {
      labBusy = false;
    }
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
        `<span class="lab-r-sym">${esc(r.symbol)}` +
        (r.paused ? ` <span class="pill amber flag-pill">PAUSED</span>` : ` <span class="lab-r-sub">${r.lots}L · ${esc(r.setups_s)}</span>`) +
        `</span>` +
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
    $("lab-paused-pill").classList.toggle("hidden", !cfgObj.paused);
    setText("lab-maturity-pill", mat.label || "—", "pill " + tonePill(mat.tone));
    setText("lab-filter-scope-pill", sel.profile_key === "NSE_STOCK" ? "ALL 8 NSE STOCKS" : `${sel.profile_key} ONLY`, "pill amber");
    setText("lab-ledger-pill", `${data.meta?.ledger_entries || 0} Recorded`, "pill");

    const pauseBtn = $("lab-pause-btn");
    if (cfgObj.paused) {
      pauseBtn.textContent = "Activate Trading";
      pauseBtn.className = "btn-subtle btn-activate";
      pauseBtn.dataset.paused = "1";
    } else {
      pauseBtn.textContent = "Pause Trading";
      pauseBtn.className = "btn-subtle btn-pause";
      pauseBtn.dataset.paused = "0";
    }

    const lotsSel = $("lab-lots-sel");
    const maxLots = Math.max(1, cfgObj.max_lots_cap || 3);
    const lotsSig = `${sel.symbol}:${cfgObj.lots}:${maxLots}`;
    if (lotsSel.__sig !== lotsSig) {
      lotsSel.__sig = lotsSig;
      let opts = "";
      for (let i = 1; i <= maxLots; i++) {
        opts += `<option value="${i}">${i} Lot${i > 1 ? "s" : ""}</option>`;
      }
      lotsSel.innerHTML = opts;
    }
    lotsSel.value = String(cfgObj.lots);

    const winSel = $("lab-win-sel");
    const curWinKey = cfgObj.has_custom_window
      ? `${cfgObj.entry_start_hhmm}-${cfgObj.entry_end_hhmm}`
      : "DEFAULT";
    const winPresets = cfgObj.is_mcx
      ? [
          ["DEFAULT", `Profile Default (${cfgObj.profile_window_s || "1330–2045 IST"})`],
          ["1330-2045", "1330–2045 IST (Full MCX)"],
          ["1530-2045", "1530–2045 IST (EU + US)"],
          ["1730-2045", "1730–2045 IST (US Only)"],
          ["1330-1930", "1330–1930 IST (Cut Late)"],
        ]
      : [
          ["DEFAULT", `Profile Default (${cfgObj.profile_window_s || "0930–1445 IST"})`],
          ["930-1200", "0930–1200 IST (Morning Only)"],
          ["930-1300", "0930–1300 IST (Morning + Midday)"],
          ["1030-1445", "1030–1445 IST (Skip Open)"],
          ["1100-1445", "1100–1445 IST (Midday + Afternoon)"],
          ["1230-1445", "1230–1445 IST (Afternoon Only)"],
        ];
    if (cfgObj.has_custom_window && !winPresets.some(([k]) => k === curWinKey)) {
      winPresets.splice(1, 0, [curWinKey, `${cfgObj.entry_window_s} (Custom)`]);
    }
    const winSig = `${sel.symbol}:${curWinKey}:${cfgObj.profile_window_s || ""}`;
    if (winSel.__sig !== winSig) {
      winSel.__sig = winSig;
      winSel.innerHTML = winPresets
        .map(([v, lbl]) => `<option value="${esc(v)}">${esc(lbl)}</option>`)
        .join("");
    }
    winSel.value = curWinKey;

    const bootChip = mat.boot_prob_pos_s && mat.boot_prob_pos_s !== "—"
      ? ` · Boot 5k: p05 <strong>${esc(mat.boot_r_p05_s)}</strong> · P(+) <strong class="${mat.boot_edge_confirmed ? "pos" : "amb"}">${esc(mat.boot_prob_pos_s)}</strong>`
      : "";
    patchHtml(
      $("lab-gate-bar"),
      `<span><strong class="${mat.tone === "pos" ? "pos" : mat.tone === "neg" ? "neg" : "amb"}">${esc(mat.label)}</strong> · ${esc(mat.reason)}</span>` +
      `<span class="muted">Since Change: <strong class="${signCls(mat.epoch_net_sign)}">${esc(mat.epoch_net_s)}</strong> (PF ${esc(mat.epoch_pf_s)}) · All-Time: <strong class="${signCls(mat.all_net_sign)}">${esc(mat.all_net_s)}</strong> (${mat.all_n} trades, PF ${esc(mat.all_pf_s)})${bootChip}</span>`
    );

    patchHtml(
      $("lab-cfg-grid"),
      [
        ["Trading Status", cfgObj.paused ? "Paused" : "Active", cfgObj.paused ? "New entries paused" : `${cfgObj.lots} Lot${cfgObj.lots > 1 ? "s" : ""} · Max ${cfgObj.max_lots_cap}L`],
        ["Trading Window", cfgObj.entry_window_s, cfgObj.has_custom_window ? "Custom symbol window" : "Using profile default"],
        ["Active Setups", `${(cfgObj.active_setups || []).length} Active`, (cfgObj.active_setups || []).join(", ") || "None"],
        ["Entry Filters", cfgObj.filters_s, sel.profile_key === "NSE_STOCK" ? "Shared across NSE stocks" : `${sel.profile_key} profile`],
        ["Exit Target", cfgObj.ladder_s ? cfgObj.ladder_s.split("→").pop().trim() : "—", cfgObj.ladder_s || "—"],
      ].map(([k, v, s]) =>
        `<div class="lab-cfg-box"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div><div class="s" title="${esc(s)}">${esc(s)}</div></div>`
      ).join("")
    );

    const allSetups = sel.setups || [];
    const activeSetups = allSetups.filter((s) => !s.is_legacy);
    const legacySetups = allSetups.filter((s) => s.is_legacy);
    const renderSetupRow = (s) => {
      const statusPill = s.is_legacy
        ? `<span class="pill">Legacy</span>`
        : (s.enabled ? `<span class="pill green">Active</span>` : `<span class="pill amber">Paused</span>`);
      const actCell = s.is_legacy
        ? `<span class="muted">Retired</span>`
        : `<button class="btn-xs ${s.enabled ? "btn-off" : "btn-on"}" data-toggle-setup="${esc(s.setup)}" data-next-enabled="${s.enabled ? "0" : "1"}">${s.enabled ? "Pause" : "Activate"}</button>`;
      return (
        `<tr class="${s.enabled ? "" : "muted-row"}">` +
        `<td><strong>${esc(s.setup)}</strong></td>` +
        `<td>${statusPill}</td>` +
        `<td class="num">${esc(s.wl_s)}</td>` +
        `<td class="num">${s.ep_n}</td>` +
        `<td class="num">${esc(s.wr_s)}</td>` +
        `<td class="num">${esc(s.pf_s)}</td>` +
        `<td class="num ${signCls(s.net_sign)}"><strong>${esc(s.net_s)}</strong></td>` +
        `<td class="num muted">${esc(s.ex_best_s)}</td>` +
        `<td class="num ${signCls(s.last10_sign)}">${esc(s.last10_s)}</td>` +
        `<td><span class="pill ${tonePill(s.verdict_tone)}">${esc(s.verdict)}</span></td>` +
        `<td class="num">${actCell}</td>` +
        `</tr>`
      );
    };
    patchHtml(
      $("lab-setups-tbody"),
      activeSetups.length === 0
        ? `<tr><td colspan="11" class="empty">No active setups configured</td></tr>`
        : activeSetups.map(renderSetupRow).join("")
    );
    const setupsLegWrap = $("lab-setups-legacy-wrap");
    if (setupsLegWrap) {
      setupsLegWrap.classList.toggle("hidden", legacySetups.length === 0);
      setText("lab-setups-legacy-summary", `Retired / Legacy Setups (${legacySetups.length})`);
      patchHtml($("lab-setups-legacy-tbody"), legacySetups.map(renderSetupRow).join(""));
    }

    const combos = sel.filter_combos || [];
    const redun = sel.redundant_pairs || [];
    let comboHtml = "";
    combos.forEach((c) => {
      comboHtml +=
        `<div class="lab-combo-row">` +
        `<div><span class="pill green">RECOMMENDED PAIR</span> <strong>${esc(c.title)}</strong> ` +
        `<span class="sub-txt">${c.n} blocked · Impact <strong class="pos">${esc(c.impact_s)}</strong> (+${esc(c.marginal_over_single_s)} vs single) · Avg ${esc(c.avg_r_s)} · ${esc(c.day_win_s)} · ${esc(c.collateral_s)}</span></div>` +
        `<button class="btn-xs btn-on" data-apply-combo="${esc(c.id)}">Apply Pair</button>` +
        `</div>`;
    });
    redun.forEach((rp) => {
      comboHtml +=
        `<div class="lab-combo-row redundant">` +
        `<div><span class="pill amber">OVERLAPPING FILTERS</span> <strong>${esc(rp.pair)}</strong> ` +
        `<span class="sub-txt">${esc(rp.overlap_pct_s)} overlap — ${esc(rp.detail)}</span></div>` +
        `</div>`;
    });
    patchHtml($("lab-combos-wrap"), comboHtml);

    const allFilters = sel.filters || [];
    const activeFilters = allFilters.filter((f) => !f.is_legacy);
    const legacyFilters = allFilters.filter((f) => f.is_legacy);
    const renderFilterRow = (f) => {
      const nextMode = f.mode === "LIVE" ? "SHADOW" : "LIVE";
      const btnTxt = f.mode === "LIVE" ? "Switch to Shadow" : "Activate Live";
      const btnCls = f.mode === "LIVE" ? "btn-off" : "btn-on";
      const actCell = f.is_legacy
        ? `<span class="muted">Retired</span>`
        : `<button class="btn-xs ${btnCls}" data-toggle-filter="${esc(f.key)}" data-next-mode="${esc(nextMode)}">${btnTxt}</button>`;
      return (
        `<tr class="${f.is_legacy ? "muted-row" : ""}">` +
        `<td title="${esc(f.key)}"><strong>${esc(f.label)}</strong><span class="sub-txt">${esc(f.key)}</span></td>` +
        `<td><span class="pill ${f.mode === "LIVE" ? "green" : f.mode === "SHADOW" ? "amber" : ""}">${esc(f.mode)}</span></td>` +
        `<td class="num"><span class="${signCls(f.sym_net_sign)}">${esc(f.sym_net_s)}</span> <span class="sub-txt">${esc(f.sym_wl_s)}</span></td>` +
        `<td class="num"><span class="${signCls(f.lane_net_sign)}">${esc(f.lane_net_s)}</span> <span class="sub-txt">${esc(f.lane_wl_s)}</span></td>` +
        `<td class="num">${esc(f.lane_r_s)}${f.boot_prob_pos_s && f.boot_prob_pos_s !== "—" ? `<span class="sub-txt">p05 ${esc(f.boot_p05_r_s)} · ${esc(f.boot_prob_pos_s)}</span>` : ""}</td>` +
        `<td class="num ${signCls(f.impact_sign)}"><strong>${esc(f.impact_s)}</strong></td>` +
        `<td class="num">${esc(f.day_win_s)}</td>` +
        `<td class="muted">${esc(f.collateral_s)}</td>` +
        `<td><span class="pill ${tonePill(f.verdict_tone)}">${esc(f.verdict)}</span></td>` +
        `<td class="num">${actCell}</td>` +
        `</tr>`
      );
    };
    patchHtml(
      $("lab-filters-tbody"),
      activeFilters.length === 0
        ? `<tr><td colspan="10" class="empty">No active filters for this profile</td></tr>`
        : activeFilters.map(renderFilterRow).join("")
    );
    const filtersLegWrap = $("lab-filters-legacy-wrap");
    if (filtersLegWrap) {
      filtersLegWrap.classList.toggle("hidden", legacyFilters.length === 0);
      setText("lab-filters-legacy-summary", `Retired / Legacy Filters (${legacyFilters.length})`);
      patchHtml($("lab-filters-legacy-tbody"), legacyFilters.map(renderFilterRow).join(""));
    }

    patchHtml(
      $("lab-timings-tbody"),
      (sel.timings || []).length === 0
        ? `<tr><td colspan="6" class="empty">No hourly trade data for ${esc(sel.symbol)}</td></tr>`
        : (sel.timings || []).map((t) =>
            `<tr>` +
            `<td><strong>${esc(t.label)}</strong></td>` +
            `<td class="num">${esc(t.sym_wl_s)}</td>` +
            `<td class="num">${esc(t.sym_wr_s)}</td>` +
            `<td class="num ${signCls(t.sym_net_sign)}"><strong>${esc(t.sym_net_s)}</strong></td>` +
            `<td class="num ${signCls(t.lane_net_sign)}">${esc(t.lane_net_s)}</td>` +
            `<td><span class="pill ${tonePill(t.verdict_tone)}">${esc(t.verdict)}</span></td>` +
            `</tr>`
          ).join("")
    );

    const allExits = sel.exits || [];
    const activeExits = allExits.filter((ex) => !ex.is_legacy);
    const legacyExits = allExits.filter((ex) => ex.is_legacy);
    const renderExitRow = (ex) =>
      `<tr class="${ex.promote_ready ? "active-row" : (ex.is_legacy ? "muted-row" : "")}">` +
      `<td><strong>${esc(ex.variant)}</strong></td>` +
      `<td class="num ${signCls(ex.sym_net_sign)}">${esc(ex.sym_net_s)}</td>` +
      `<td class="num ${signCls(ex.sym_delta_sign)}">${esc(ex.sym_delta_s)}</td>` +
      `<td class="num ${signCls(ex.lane_delta_sign)}"><strong>${esc(ex.lane_delta_s)}</strong></td>` +
      `<td class="num">${esc(ex.lane_day_win_s)}</td>` +
      `<td><span class="pill ${tonePill(ex.verdict_tone)}">${esc(ex.verdict)}</span></td>` +
      `</tr>`;
    patchHtml(
      $("lab-exits-tbody"),
      activeExits.length === 0
        ? `<tr><td colspan="6" class="empty">No paired shadow exit data</td></tr>`
        : activeExits.map(renderExitRow).join("")
    );
    const exitsLegWrap = $("lab-exits-legacy-wrap");
    if (exitsLegWrap) {
      exitsLegWrap.classList.toggle("hidden", legacyExits.length === 0);
      setText("lab-exits-legacy-summary", `Retired / Legacy Exit Variants (${legacyExits.length})`);
      patchHtml($("lab-exits-legacy-tbody"), legacyExits.map(renderExitRow).join(""));
    }

    patchHtml(
      $("lab-history-tbody"),
      (sel.change_history || []).length === 0
        ? `<tr><td colspan="7" class="empty">No config changes recorded yet</td></tr>`
        : (sel.change_history || []).map((h) =>
            `<tr class="${h.is_current ? "active-row" : ""}">` +
            `<td><strong>${esc(h.date)}</strong><span class="sub-txt">${esc(h.config_hash)}</span></td>` +
            `<td class="muted">${esc(h.checkpoint)}</td>` +
            `<td class="wrap-cell">${esc(h.diff_summary)}</td>` +
            `<td class="muted wrap-cell-sm">${esc(h.before_s)}</td>` +
            `<td class="wrap-cell-sm">${esc(h.after_s)}</td>` +
            `<td class="num ${signCls(h.after_net_sign)}"><strong>${esc(h.after_net_s)}</strong></td>` +
            `<td><span class="pill ${tonePill(h.status_tone)}">${esc(h.status)}</span></td>` +
            `</tr>`
          ).join("")
    );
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
      if (activeSub === "v5micro") loadV5MicroShadow();
      return;
    }

    const scBtn = ev.target.closest("#f-scope-seg .tab-btn");
    if (scBtn) {
      fScope = scBtn.dataset.scope;
      document.querySelectorAll("#f-scope-seg .tab-btn").forEach((b) => b.classList.toggle("active", b === scBtn));
      loadForensics();
      if (activeSub === "v5micro") loadV5MicroShadow();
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
        openModal("Close Failed", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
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

    // Tab 3: Direct Click-to-Apply Instrument Lab Controls
    const toastClose = ev.target.closest("#lab-toast-close");
    if (toastClose) {
      $("lab-toast").classList.add("hidden");
      return;
    }

    const labItem = ev.target.closest("[data-lab-sym]");
    if (labItem) {
      $("lab-toast").classList.add("hidden");
      loadInstrumentLab(labItem.dataset.labSym);
      return;
    }

    const setupBtn = ev.target.closest("[data-toggle-setup]");
    if (setupBtn && labCache && labCache.selected) {
      const setup = setupBtn.dataset.toggleSetup;
      const enabled = setupBtn.dataset.nextEnabled === "1";
      await applyLabAction({
        action: "toggle_setup",
        symbol: labCache.selected.symbol,
        setup,
        enabled,
      });
      return;
    }

    const filterBtn = ev.target.closest("[data-toggle-filter]");
    if (filterBtn && labCache && labCache.selected) {
      const sel = labCache.selected;
      const fk = filterBtn.dataset.toggleFilter;
      const mode = filterBtn.dataset.nextMode;
      const row = (sel.filters || []).find((x) => x.key === fk);
      const lbl = row ? row.label : fk;
      if (sel.profile_key === "NSE_STOCK") {
        if (!confirm(`Switch "${lbl}" to ${mode} for ALL 8 NSE stocks?`)) return;
      }
      await applyLabAction({
        action: "toggle_filter",
        symbol: sel.symbol,
        profile_key: sel.profile_key,
        filter: fk,
        mode,
      });
      return;
    }

    const comboBtn = ev.target.closest("[data-apply-combo]");
    if (comboBtn && labCache && labCache.selected) {
      const sel = labCache.selected;
      const cid = comboBtn.dataset.applyCombo;
      const combo = (sel.filter_combos || []).find((x) => x.id === cid);
      if (!combo) return;
      if (sel.profile_key === "NSE_STOCK") {
        if (!confirm(`Apply this 2-filter change to ALL 8 NSE stocks?\n${combo.title}`)) return;
      }
      await applyLabAction({
        action: "apply_filter_pair",
        symbol: sel.symbol,
        profile_key: sel.profile_key,
        changes: combo.changes.map((x) => ({ filter: x.filter, mode: x.new })),
      });
      return;
    }
  });

  ["f-lane", "f-symbol", "f-variant", "f-checkpoint"].forEach((id) => {
    $(id).addEventListener("change", loadForensics);
  });

  $("lab-pause-btn").addEventListener("click", async () => {
    if (!labCache || !labCache.selected) return;
    const sel = labCache.selected;
    const nextPaused = !sel.active_config.paused;
    await applyLabAction({
      action: "toggle_pause",
      symbol: sel.symbol,
      paused: nextPaused,
    });
  });

  $("lab-lots-sel").addEventListener("change", async () => {
    if (!labCache || !labCache.selected) return;
    const sel = labCache.selected;
    const lots = Number($("lab-lots-sel").value);
    if (lots === sel.active_config.lots) return;
    await applyLabAction({
      action: "set_lots",
      symbol: sel.symbol,
      lots,
    });
  });

  $("lab-win-sel").addEventListener("change", async () => {
    if (!labCache || !labCache.selected) return;
    const sel = labCache.selected;
    const val = $("lab-win-sel").value;
    if (val === "DEFAULT") {
      await applyLabAction({
        action: "set_window",
        symbol: sel.symbol,
        start_hhmm: null,
        end_hhmm: null,
      });
      return;
    }
    const [st, en] = val.split("-").map(Number);
    if (!Number.isFinite(st) || !Number.isFinite(en)) return;
    await applyLabAction({
      action: "set_window",
      symbol: sel.symbol,
      start_hhmm: st,
      end_hhmm: en,
    });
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

  $("f-refresh").addEventListener("click", () => {
    loadForensics();
    if (activeSub === "v5micro") loadV5MicroShadow();
  });
  $("f-copy-brief").addEventListener("click", copyDecisionBrief);
  $("btn-logs").addEventListener("click", openLogsModal);
  $("modal-close").addEventListener("click", closeModal);
  $("modal-backdrop").addEventListener("click", (e) => {
    if (e.target === $("modal-backdrop")) closeModal();
  });

  $("btn-flatten-all").addEventListener("click", async () => {
    if (!confirm("Close ALL open paper positions now?")) return;
    try {
      await postJson("/api/positions/flatten_all");
    } catch (err) {
      openModal("Close All Failed", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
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
