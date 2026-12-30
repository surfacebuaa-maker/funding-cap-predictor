// Lightweight pure SVG mini-chart renderer for expanded row drawers.
// Uses CSS custom properties strictly so dark and light themes stay consistent.

import {
  formatExactPctNumber,
  formatOneSidedBoundPct,
  getCriticalDigits,
  roundCriticalPct,
} from "./math.js?v=20261230-4";

function fmtPctShort(v, side = null, nearSettlement = false, forcedDigits = null) {
  if (!Number.isFinite(v)) return "—";
  const digits = forcedDigits !== null ? forcedDigits : getCriticalDigits(v, nearSettlement);
  const out = side === "cap" || side === "floor"
    ? roundCriticalPct(v, side, digits)
    : v * 100;
  const rounded = Number(out.toFixed(digits));
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : out;
  return formatExactPctNumber(normalized, digits, true);
}

function escapeAttr(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatClock(ms) {
  if (!Number.isFinite(ms)) return "";
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

/**
 * Render an inline SVG chart of premium series vs critical cap/floor lines.
 * mode: "zoom" (smart scale, pins out-of-range thresholds) | "full" (forces both thresholds into view)
 */
export function renderPremiumSvg({
  series,
  pBarPast,
  pBarPastLow = null,
  pBarPastHigh = null,
  pBarPastBoundOp = null,
  pNow,
  pBarUpper,
  pBarLower,
  tStartMs,
  tEndMs,
  mode = "zoom",
  isHyperliquid = false,
  weightMode = "linear",
  nearSettlement = false,
  criticalDigits = null,
  uid = "chart",
}) {
  const W = 620;
  const H = 196;
  const padL = 62;
  const padR = 116;
  const padT = 22;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const valid = (Array.isArray(series) ? series : []).filter(
    (s) => s && Number.isFinite(s.p) && Number.isFinite(s.ts)
  );
  const values = valid.map((s) => s.p);
  values.push(0);
  if (Number.isFinite(pBarPast)) values.push(pBarPast);
  if (Number.isFinite(pBarPastLow)) values.push(pBarPastLow);
  if (Number.isFinite(pBarPastHigh)) values.push(pBarPastHigh);
  if (Number.isFinite(pNow)) values.push(pNow);

  let yMin = Math.min(...values);
  let yMax = Math.max(...values);
  const baseSpan = Math.max(yMax - yMin, 0.0004);

  if (mode === "full") {
    if (Number.isFinite(pBarUpper)) yMax = Math.max(yMax, pBarUpper);
    if (Number.isFinite(pBarLower)) yMin = Math.min(yMin, pBarLower);
  } else {
    if (Number.isFinite(pBarUpper) && pBarUpper <= yMax + baseSpan * 2.2) {
      yMax = Math.max(yMax, pBarUpper);
    }
    if (Number.isFinite(pBarLower) && pBarLower >= yMin - baseSpan * 2.2) {
      yMin = Math.min(yMin, pBarLower);
    }
  }

  const finalSpan = Math.max(yMax - yMin, 0.0004);
  yMin -= finalSpan * 0.1;
  yMax += finalSpan * 0.1;

  const xStart = Number.isFinite(tStartMs)
    ? tStartMs
    : valid.length > 0
      ? valid[0].ts
      : Date.now() - 3600000;
  const xEnd = Number.isFinite(tEndMs) && tEndMs > xStart ? tEndMs : xStart + 3600000;

  const xOf = (ts) => {
    const ratio = Math.max(0, Math.min(1, (ts - xStart) / (xEnd - xStart)));
    return padL + ratio * plotW;
  };
  const yOf = (val) => {
    const ratio = (val - yMin) / (yMax - yMin);
    return padT + (1 - Math.max(0, Math.min(1, ratio))) * plotH;
  };

  // Horizontal grid ticks (4 intervals)
  const gridTicks = [];
  for (let i = 0; i <= 4; i++) {
    const val = yMin + ((yMax - yMin) * i) / 4;
    const y = yOf(val);
    gridTicks.push(
      `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + plotW}" y2="${y.toFixed(1)}" stroke="var(--svg-grid)" stroke-width="1" />` +
        `<text x="${padL - 7}" y="${(y + 3.5).toFixed(1)}" fill="var(--svg-text)" font-size="10" font-family="ui-monospace, Menlo, monospace" text-anchor="end">${escapeAttr(fmtPctShort(val))}</text>`
    );
  }

  // Zero axis
  const yZero = yOf(0);
  const zeroLine = `<line x1="${padL}" y1="${yZero.toFixed(1)}" x2="${padL + plotW}" y2="${yZero.toFixed(1)}" stroke="var(--svg-zero)" stroke-width="1.2" stroke-dasharray="2,2" />`;

  // Critical lines or pinned edge badges
  const extras = [];
  const drawThreshold = (val, label, color, isTopEdge, side) => {
    if (!Number.isFinite(val)) return;
    const d = criticalDigits !== null ? Math.max(getCriticalDigits(val, nearSettlement), criticalDigits) : getCriticalDigits(val, nearSettlement);
    const formatted = fmtPctShort(val, side, nearSettlement, d);
    if (val >= yMin && val <= yMax) {
      const y = yOf(val);
      extras.push(
        `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + plotW}" y2="${y.toFixed(1)}" stroke="${color}" stroke-width="1.25" stroke-dasharray="5,4" opacity="0.9"><title>${escapeAttr(label)} ${escapeAttr(formatted)}</title></line>` +
          `<text x="${padL + plotW + 6}" y="${(y + 3.5).toFixed(1)}" fill="${color}" font-size="9.2" font-weight="600" font-family="ui-monospace, Menlo, monospace"><title>${escapeAttr(label)} ${escapeAttr(formatted)}</title>${escapeAttr(label)} ${escapeAttr(formatted)}</text>`
      );
    } else {
      const yText = isTopEdge ? padT + 12 : padT + plotH - 6;
      const arrow = val > yMax ? "↑" : "↓";
      extras.push(
        `<text x="${padL + 6}" y="${yText}" fill="${color}" font-size="9.5" font-weight="600" font-family="ui-monospace, Menlo, monospace"><title>${escapeAttr(label)} ${escapeAttr(formatted)}</title>${arrow} ${escapeAttr(label)} ${escapeAttr(formatted)}（超出视图）</text>`
      );
    }
  };
  drawThreshold(pBarUpper, "正满线", "var(--pos)", true, "cap");
  drawThreshold(pBarLower, "负满线", "var(--neg)", false, "floor");

  // Hyperliquid deadzone band [-0.04%, +0.06%]
  let deadzoneBand = "";
  if (
    isHyperliquid &&
    Number.isFinite(pBarPastLow) &&
    Number.isFinite(pBarPastHigh) &&
    pBarPastHigh > pBarPastLow
  ) {
    const yHi = yOf(Math.min(yMax, pBarPastHigh));
    const yLo = yOf(Math.max(yMin, pBarPastLow));
    const hBand = Math.max(2, yLo - yHi);
    deadzoneBand = `<rect x="${padL}" y="${yHi.toFixed(1)}" width="${plotW}" height="${hBand.toFixed(1)}" fill="var(--amber-soft)" opacity="0.6" />`;
  }

  // Average past line
  let avgLine = "";
  if (Number.isFinite(pBarPast) && pBarPast >= yMin && pBarPast <= yMax) {
    const yp = yOf(pBarPast);
    const avgTag = pBarPastBoundOp
      ? `均值${formatOneSidedBoundPct(pBarPast, pBarPastBoundOp, nearSettlement ? 6 : 4)}`
      : `${weightMode === "equal" ? "均" : "加权"}${fmtPctShort(pBarPast, null, nearSettlement)}`;
    avgLine =
      `<line x1="${padL}" y1="${yp.toFixed(1)}" x2="${padL + plotW}" y2="${yp.toFixed(1)}" stroke="var(--amber)" stroke-width="1" stroke-dasharray="3,3" opacity="0.85" />` +
      `<text x="${padL + plotW + 6}" y="${(yp + 3.5).toFixed(1)}" fill="var(--warn)" font-size="9.2" font-family="ui-monospace, Menlo, monospace">${escapeAttr(avgTag)}</text>`;
  }

  // Curve path (distinguish filled interior gaps with small amber markers)
  let curveMarkup = "";
  const gradId = `fill-${escapeAttr(uid).replace(/[^a-zA-Z0-9_-]/g, "")}`;
  if (valid.length >= 2) {
    const pts = valid.map((s) => `${xOf(s.ts).toFixed(1)},${yOf(s.p).toFixed(1)}`);
    const lastPt = valid[valid.length - 1];
    const firstPt = valid[0];
    const lineD = `M ${pts.join(" L ")}`;
    const areaD = `${lineD} L ${xOf(lastPt.ts).toFixed(1)},${yZero.toFixed(1)} L ${xOf(firstPt.ts).toFixed(1)},${yZero.toFixed(1)} Z`;
    const lastDotTitle = `最新采样 ${fmtPctShort(lastPt.p, null, nearSettlement)}`;
    if (isHyperliquid) {
      curveMarkup =
        `<path d="${lineD}" fill="none" stroke="var(--amber)" stroke-width="2" stroke-dasharray="5,3" />` +
        `<circle cx="${xOf(firstPt.ts).toFixed(1)}" cy="${yOf(firstPt.p).toFixed(1)}" r="3.5" fill="var(--amber)" />` +
        `<circle cx="${xOf(lastPt.ts).toFixed(1)}" cy="${yOf(lastPt.p).toFixed(1)}" r="4" fill="var(--accent)" stroke="var(--bg)" stroke-width="1.5"><title>${escapeAttr(lastDotTitle)}</title></circle>` +
        `<text x="${xOf(firstPt.ts) + 6}" y="${Math.max(padT + 11, yOf(firstPt.p) - 6).toFixed(1)}" fill="var(--amber-text)" font-size="9.5" font-family="ui-monospace, Menlo, monospace">${escapeAttr(pBarPastBoundOp ? `保守${pBarPastBoundOp}` : "反推均值")}</text>` +
        `<text x="${Math.min(padL + plotW - 44, xOf(lastPt.ts) - 18)}" y="${Math.max(padT + 11, yOf(lastPt.p) - 7).toFixed(1)}" fill="var(--accent-text)" font-size="9.5" font-family="ui-monospace, Menlo, monospace">当前</text>`;
    } else {
      const filledDots = valid
        .filter((s) => s.filled)
        .map((s) => `<circle cx="${xOf(s.ts).toFixed(1)}" cy="${yOf(s.p).toFixed(1)}" r="2.2" fill="var(--amber)" stroke="var(--bg)" stroke-width="0.8" />`)
        .join("");
      curveMarkup =
        `<defs><linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">` +
        `<stop offset="0%" style="stop-color:var(--accent);stop-opacity:0.24" />` +
        `<stop offset="100%" style="stop-color:var(--accent);stop-opacity:0.02" />` +
        `</linearGradient></defs>` +
        `<path d="${areaD}" fill="url(#${gradId})" />` +
        `<path d="${lineD}" fill="none" stroke="var(--accent)" stroke-width="1.75" stroke-linejoin="round" stroke-linecap="round" />` +
        filledDots +
        `<circle cx="${xOf(lastPt.ts).toFixed(1)}" cy="${yOf(lastPt.p).toFixed(1)}" r="3.4" fill="var(--accent)" stroke="var(--bg)" stroke-width="1.5"><title>${escapeAttr(lastDotTitle)}</title></circle>`;
    }
  } else if (valid.length === 1) {
    const pt = valid[0];
    curveMarkup = `<circle cx="${xOf(pt.ts).toFixed(1)}" cy="${yOf(pt.p).toFixed(1)}" r="4" fill="var(--accent)" />`;
  } else {
    curveMarkup = `<text x="${padL + plotW / 2}" y="${padT + plotH / 2}" fill="var(--svg-text)" font-size="12" text-anchor="middle">本周期暂无已收盘采样</text>`;
  }

  // X axis labels
  const xMid = (xStart + xEnd) / 2;
  const xAxis =
    `<text x="${padL}" y="${H - 8}" fill="var(--svg-text)" font-size="9.5" font-family="ui-monospace, Menlo, monospace" text-anchor="start">${escapeAttr(formatClock(xStart))}</text>` +
    `<text x="${padL + plotW / 2}" y="${H - 8}" fill="var(--svg-text)" font-size="9.5" font-family="ui-monospace, Menlo, monospace" text-anchor="middle">${escapeAttr(formatClock(xMid))}</text>` +
    `<text x="${padL + plotW}" y="${H - 8}" fill="var(--svg-text)" font-size="9.5" font-family="ui-monospace, Menlo, monospace" text-anchor="end">${escapeAttr(formatClock(xEnd))} (结算)</text>`;

  const plotBox = `<rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="none" stroke="var(--svg-border)" stroke-width="1" />`;

  return `<svg class="svg-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="本周期溢价曲线与满费率临界线">${gridTicks.join("")}${deadzoneBand}${plotBox}${zeroLine}${avgLine}${extras.join("")}${curveMarkup}${xAxis}</svg>`;
}
