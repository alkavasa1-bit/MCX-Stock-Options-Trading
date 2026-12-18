/* Shared UI formatting helpers loaded before mcx_dashboard.js (#44) */
(() => {
  "use strict";

  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const fmtInr = (v, signed = false) => {
    const n = Number(v || 0);
    const abs = Math.abs(n).toLocaleString("en-IN", { maximumFractionDigits: 0 });
    if (n < 0) return `-₹${abs}`;
    return signed && n > 0 ? `+₹${abs}` : `₹${abs}`;
  };

  const fmtNum = (v, d = 2) =>
    v == null || Number.isNaN(Number(v)) ? "—" : Number(v).toFixed(d);

  const fmtTime = (iso) =>
    iso && iso.length >= 19 ? iso.slice(11, 19) : iso || "—";

  const pnlCls = (v) =>
    Number(v) > 0 ? "pos" : Number(v) < 0 ? "neg" : "muted";

  window.MCXHelpers = Object.freeze({
    esc,
    fmtInr,
    fmtNum,
    fmtTime,
    pnlCls,
  });
})();
