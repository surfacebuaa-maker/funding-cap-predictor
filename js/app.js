// Main UI controller for Funding Cap Predictor (pure DOM, zero dependencies).

import { CLAMP_BAND, evaluateMarketPrediction } from "./math.js?v=20261230-2";
import {
  EXCHANGE_ORDER,
  fetchExchange,
  invalidateExchangeCache,
  normalizeBaseSymbol,
} from "./exchanges.js?v=20261230-2";
import { renderPremiumSvg } from "./svg.js?v=20261230-2";

const HOT_SYMBOLS = ["INIT", "BTC", "PEPE", "TRUMP", "ETH", "SOL", "DOGE", "ENA"];
const RECENT_KEY = "fcp_recent_symbols_v1";
const THEME_KEY = "fcp_theme_v1";
const MAX_RECENT = 8;
const AUTO_REFRESH_MS = 30000;
const EXPIRY_RETRY_DELAYS_MS = [0, 5000, 15000, 30000, 60000];
const OKX_PROXY_HINT = "请确认代理将 www.okx.com 走非受限区节点";

const state = {
  symbol: "",
  loading: false,
  requestSeq: 0,
  autoRefresh: false,
  autoTimer: null,
  countdownTimer: null,
  assumedRemaining: null, // decimal ratio (e.g. 0.01 = 1%) or null for live P_now
  results: new Map(), // id -> exchange result object
  retrying: new Set(), // exchange ids currently retrying individually
  expiredTriggeredFor: new Map(), // id -> { tEndMs, lastAttemptMs, attempts }
  expanded: new Set(), // expanded exchange ids
  chartModes: new Map(), // id -> "zoom" | "full"
  lastUpdatedAt: null,
};

const el = {
  form: document.getElementById("search-form"),
  input: document.getElementById("symbol-input"),
  clearBtn: document.getElementById("clear-input-btn"),
  hotChips: document.getElementById("hot-chips"),
  recentGroup: document.getElementById("recent-group"),
  recentChips: document.getElementById("recent-chips"),
  themeToggle: document.getElementById("theme-toggle"),
  themeIcon: document.getElementById("theme-icon"),
  themeLabel: document.getElementById("theme-label"),
  metaThemeColor: document.querySelector('meta[name="theme-color"]'),
  refreshBtn: document.getElementById("refresh-btn"),
  refreshDot: document.getElementById("refresh-dot"),
  refreshLabel: document.getElementById("refresh-label"),
  autoToggle: document.getElementById("auto-refresh-toggle"),
  scenarioSlider: document.getElementById("scenario-slider"),
  scenarioInput: document.getElementById("scenario-input"),
  scenarioReset: document.getElementById("scenario-reset"),
  scenarioStatus: document.getElementById("scenario-status"),
  kpiSymbol: document.getElementById("kpi-symbol"),
  kpiUpdated: document.getElementById("kpi-updated"),
  kpiCoverage: document.getElementById("kpi-coverage"),
  kpiCoverageSub: document.getElementById("kpi-coverage-sub"),
  kpiCapped: document.getElementById("kpi-capped"),
  kpiCappedSub: document.getElementById("kpi-capped-sub"),
  kpiApproaching: document.getElementById("kpi-approaching"),
  kpiSoonest: document.getElementById("kpi-soonest"),
  matrixBody: document.getElementById("matrix-body"),
};

function fmtPct(v, digits = 4, signed = true) {
  if (!Number.isFinite(v)) return "—";
  const pct = v * 100;
  const sign = signed && pct > 0 ? "+" : "";
  return `${sign}${pct.toFixed(digits)}%`;
}

function fmtPctRange(range, digits = 4) {
  if (!Array.isArray(range) || range.length !== 2 || !Number.isFinite(range[0]) || !Number.isFinite(range[1])) {
    return null;
  }
  return `[${fmtPct(range[0], digits)}, ${fmtPct(range[1], digits)}]`;
}

function fmtNum(v, digits = 2) {
  if (!Number.isFinite(v)) return "—";
  return v.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtTimeStamp(ms) {
  if (!Number.isFinite(ms)) return "—";
  const d = new Date(ms);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}:${String(d.getSeconds()).padStart(2, "0")}`;
}

function getEffectiveNowMs(res) {
  return Date.now() + (res && Number.isFinite(res.clockOffsetMs) ? res.clockOffsetMs : 0);
}

function fmtCountdown(tEndMs, nowMs = Date.now()) {
  if (!Number.isFinite(tEndMs)) return "—";
  const diffSec = Math.max(0, Math.floor((tEndMs - nowMs) / 1000));
  const h = Math.floor(diffSec / 3600);
  const m = Math.floor((diffSec % 3600) / 60);
  const s = diffSec % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function rateClass(v) {
  if (!Number.isFinite(v) || Math.abs(v) < 1e-8) return "";
  return v > 0 ? "pos" : "neg";
}

function h(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "className") {
      node.className = v;
    } else if (k === "textContent") {
      node.textContent = String(v);
    } else if (k.startsWith("on") && typeof v === "function") {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (k === "dataset" && typeof v === "object") {
      for (const [dk, dv] of Object.entries(v)) {
        node.dataset[dk] = String(dv);
      }
    } else {
      node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === null || child === undefined || child === false) continue;
    if (typeof child === "string" || typeof child === "number") {
      node.appendChild(document.createTextNode(String(child)));
    } else {
      node.appendChild(child);
    }
  }
  return node;
}

function loadRecent() {
  try {
    const raw = localStorage.getItem(RECENT_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((s) => typeof s === "string" && s.length > 0).slice(0, MAX_RECENT) : [];
  } catch {
    return [];
  }
}

function saveRecent(symbol) {
  try {
    const current = loadRecent().filter((s) => s !== symbol);
    current.unshift(symbol);
    localStorage.setItem(RECENT_KEY, JSON.stringify(current.slice(0, MAX_RECENT)));
  } catch {
    // ignore storage errors
  }
}

function getStoredTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    return saved === "light" || saved === "dark" ? saved : null;
  } catch {
    return null;
  }
}

function getSystemTheme() {
  try {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
      ? "light"
      : "dark";
  } catch {
    return "dark";
  }
}

function applyTheme(theme, persist = true) {
  const normalized = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = normalized;
  if (el.metaThemeColor) {
    el.metaThemeColor.setAttribute("content", normalized === "light" ? "#f1f5f9" : "#070b11");
  }
  if (el.themeToggle) {
    const isLight = normalized === "light";
    el.themeToggle.setAttribute("aria-pressed", isLight ? "true" : "false");
    el.themeToggle.setAttribute("aria-label", isLight ? "切换到黑夜模式" : "切换到白天模式");
    if (el.themeIcon) el.themeIcon.textContent = isLight ? "🌙" : "☀️";
    if (el.themeLabel) el.themeLabel.textContent = isLight ? "黑夜" : "白天";
  }
  if (persist) {
    try {
      localStorage.setItem(THEME_KEY, normalized);
    } catch {
      // ignore storage errors
    }
  }
}

function updateUrlSymbol(symbol) {
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("symbol", symbol);
    window.history.replaceState({}, "", url.toString());
  } catch {
    // ignore history errors
  }
}

function renderChips() {
  el.hotChips.innerHTML = "";
  for (const sym of HOT_SYMBOLS) {
    el.hotChips.appendChild(
      h("button", {
        type: "button",
        className: `chip${state.symbol === sym ? " active" : ""}`,
        textContent: sym,
        onClick: () => runSearch(sym),
      })
    );
  }

  const recent = loadRecent().filter((s) => !HOT_SYMBOLS.includes(s));
  if (recent.length === 0) {
    el.recentGroup.hidden = true;
    return;
  }
  el.recentGroup.hidden = false;
  el.recentChips.innerHTML = "";
  for (const sym of recent) {
    el.recentChips.appendChild(
      h("button", {
        type: "button",
        className: `chip${state.symbol === sym ? " active" : ""}`,
        textContent: sym,
        onClick: () => runSearch(sym),
      })
    );
  }
}

function isInSettlementGrace(res, effNow) {
  return (
    Boolean(res?.twap?.isSamplingComplete) &&
    !res?.isProxy &&
    !res?.isDegraded &&
    !res?.twap?.dataDegraded &&
    !res?.isHyperliquid &&
    Number.isFinite(res?.tEndMs) &&
    effNow >= res.tEndMs &&
    effNow < res.tEndMs + 60000
  );
}

function computePredictionForRow(res) {
  if (!res || res.status !== "ok") return null;
  const twap = res.twap || {};
  const effNow = getEffectiveNowMs(res);
  const inSettlementGrace = isInSettlementGrace(res, effNow);
  const expiredNow =
    !res.isSettled &&
    (Boolean(res.isExpired) ||
      (Number.isFinite(res.tEndMs) && effNow >= res.tEndMs && !inSettlementGrace));
  return evaluateMarketPrediction({
    weightMode: res.weightMode || twap.weightMode || "linear",
    intervalHours: res.intervalHours,
    interest8h: res.interest8h,
    fMin: res.fMin,
    fMax: res.fMax,
    wTot: twap.wTot,
    wPast: twap.wPast,
    wMissing: twap.wMissing || 0,
    wRem: twap.wRem,
    sPast: twap.sPast,
    sPastLow: twap.sPastLow ?? null,
    sPastHigh: twap.sPastHigh ?? null,
    pBarPastLow: twap.pBarPastLow ?? null,
    pBarPastHigh: twap.pBarPastHigh ?? null,
    pBarPastBoundOp: twap.pBarPastBoundOp ?? null,
    k: twap.k,
    M: twap.M,
    pBarPast: twap.pBarPast,
    pNow: res.pNow,
    assumedRemainingPremium: state.assumedRemaining,
    band: CLAMP_BAND,
    dataSufficient: twap.dataSufficient !== false,
    dataDegraded: Boolean(res.isDegraded || twap.dataDegraded),
    isSamplingComplete: Boolean(twap.isSamplingComplete),
    isSettled: Boolean(res.isSettled),
    settledFundingRate: res.settledFundingRate,
    isExpired: expiredNow,
    isProxy: Boolean(res.isProxy),
    isHyperliquid: Boolean(res.isHyperliquid),
    hlCapped: Boolean(res.flags?.hlCapped),
    hlDeadzone: Boolean(res.flags?.hlDeadzone),
    missingCount: twap.missingCount || 0,
    pauseReason: twap.pauseReason || null,
  });
}

function isDeterministicSummaryRow(res, pred) {
  if (!res || !pred) return false;
  if (res.isProxy || res.isDegraded || pred.dataDegraded) return false;
  if (res.isHyperliquid) return false;
  if (pred.statusCode === "insufficient" || pred.statusCode === "expired") return false;
  return true;
}

function updateScenarioUi() {
  if (state.assumedRemaining === null) {
    el.scenarioStatus.textContent = "实时模式（各所取当前 P_now）";
    el.scenarioStatus.className = "scenario-pill";
  } else {
    el.scenarioStatus.textContent = `情景推演：假设剩余溢价 ${fmtPct(state.assumedRemaining, 2, true)}`;
    el.scenarioStatus.className = "scenario-pill simulated";
  }
}

function updateKpis() {
  el.kpiSymbol.textContent = state.symbol || "—";
  if (state.loading) {
    el.kpiUpdated.textContent = "正在并发拉取 7 所公开行情…";
  } else if (state.lastUpdatedAt) {
    el.kpiUpdated.textContent = `更新于 ${fmtTimeStamp(state.lastUpdatedAt)}`;
  } else {
    el.kpiUpdated.textContent = "等待查询";
  }

  let okCount = 0;
  let unlistedCount = 0;
  let errCount = 0;
  let capPos = 0;
  let capNeg = 0;
  let approaching = 0;
  let excludedEstimateCount = 0;
  let soonestEnd = Infinity;
  let soonestOffset = 0;

  for (const meta of EXCHANGE_ORDER) {
    const res = state.results.get(meta.id);
    if (!res) continue;
    if (res.status === "ok") {
      okCount += 1;
      const effNow = getEffectiveNowMs(res);
      if (Number.isFinite(res.tEndMs) && res.tEndMs > effNow && res.tEndMs < soonestEnd) {
        soonestEnd = res.tEndMs;
        soonestOffset = res.clockOffsetMs || 0;
      }
      const pred = computePredictionForRow(res);
      if (pred) {
        if (!isDeterministicSummaryRow(res, pred)) {
          excludedEstimateCount += 1;
        } else if (
          pred.statusCode === "cap_pos" ||
          pred.statusCode === "cap_pos_zero_rem" ||
          ((pred.statusCode === "settled" || pred.statusCode === "awaiting_settlement") &&
            Number.isFinite(pred.fPred) &&
            pred.fPred >= res.fMax - 1e-9)
        ) {
          capPos += 1;
        } else if (
          pred.statusCode === "cap_neg" ||
          pred.statusCode === "cap_neg_zero_rem" ||
          ((pred.statusCode === "settled" || pred.statusCode === "awaiting_settlement") &&
            Number.isFinite(pred.fPred) &&
            pred.fPred <= res.fMin + 1e-9)
        ) {
          capNeg += 1;
        } else if (
          pred.statusCode === "approaching_pos" ||
          pred.statusCode === "approaching_neg"
        ) {
          approaching += 1;
        }
      }
    } else if (res.status === "unlisted") {
      unlistedCount += 1;
    } else if (res.status === "error") {
      errCount += 1;
    }
  }

  el.kpiCoverage.textContent = `${okCount} / 7`;
  el.kpiCoverageSub.textContent =
    !state.symbol && state.results.size === 0
      ? "并发只读公开接口"
      : `未上架 ${unlistedCount} · 异常 ${errCount}`;

  const totalCap = capPos + capNeg;
  el.kpiCapped.textContent = String(totalCap);
  el.kpiCapped.className = `kpi-value mono${totalCap > 0 ? " has-alert" : ""}`;
  el.kpiCappedSub.textContent =
    excludedEstimateCount > 0
      ? `正满 ${capPos} · 负满 ${capNeg}（不含 ${excludedEstimateCount} 所代理/不足/反推）`
      : `正满 ${capPos} · 负满 ${capNeg}`;

  el.kpiApproaching.textContent = String(approaching);
  el.kpiApproaching.className = `kpi-value mono${approaching > 0 ? " has-warn" : ""}`;
  el.kpiSoonest.dataset.endMs = Number.isFinite(soonestEnd) ? String(soonestEnd) : "";
  el.kpiSoonest.dataset.offsetMs = Number.isFinite(soonestEnd) ? String(soonestOffset) : "0";
  el.kpiSoonest.textContent = Number.isFinite(soonestEnd)
    ? `最近结算 ${fmtCountdown(soonestEnd, Date.now() + soonestOffset)}`
    : "最近结算 —";
}

function buildStatusBadges(res, pred) {
  const stack = h("div", { className: "status-stack" });
  const badgeClassMap = {
    cap_pos: "badge badge-cap-pos",
    cap_pos_zero_rem: "badge badge-cap-pos",
    cap_neg: "badge badge-cap-neg",
    cap_neg_zero_rem: "badge badge-cap-neg",
    approaching_pos: "badge badge-approaching",
    approaching_neg: "badge badge-approaching",
    awaiting_settlement: "badge badge-locked",
    settled: "badge badge-locked",
    insufficient: "badge badge-insufficient",
    expired: "badge badge-flag-orange",
    normal: "badge badge-normal",
  };
  stack.appendChild(
    h("span", {
      className: badgeClassMap[pred.statusCode] || "badge badge-normal",
      textContent: pred.statusLabel,
      title: pred.pauseReason || "",
    })
  );
  if (res.isDegraded || res.isProxy) {
    stack.appendChild(
      h("span", {
        className: "badge badge-degraded",
        textContent: "已降级·代理估算",
        title: res.degradedReason || "原生溢价接口不可用，已降级为 Mark-Index 代理估算",
      })
    );
  }
  if (res.flags?.minuteApprox1h) {
    stack.appendChild(
      h("span", {
        className: "badge badge-approaching",
        textContent: "1m等权近似",
        title: "官方 1h 为 5s 等权采样(720点)，当前用 1m 收盘值等权近似(60点)",
      })
    );
  }
  if (res.flags?.okxNextPeriod) {
    stack.appendChild(
      h("span", {
        className: "badge badge-locked",
        textContent: "next_period",
        title: "下节点费率已锁定，情景推演不影响该固定费率",
      })
    );
  }
  if (res.flags?.hlCapped) {
    stack.appendChild(
      h("span", {
        className: "badge badge-flag-orange",
        textContent: "HL 封顶保守界",
        title: "盘中已触及 ±0.5%/h 封顶，真实累计可能更极端，当前展示单侧保守界限",
      })
    );
  } else if (res.flags?.hlDeadzone) {
    stack.appendChild(
      h("span", {
        className: "badge badge-approaching",
        textContent: "死区多解区间",
        title: "当前处于 +0.00125%/h 死区，P_bar_past ∈ [-0.04%, +0.06%]",
      })
    );
  }
  if (pred.capHintText && pred.statusCode !== "settled" && pred.statusCode !== "expired") {
    stack.appendChild(
      h("span", {
        className: "cell-hint pos",
        textContent: pred.capHintText,
      })
    );
  }
  if (pred.floorHintText && pred.statusCode !== "settled" && pred.statusCode !== "expired") {
    stack.appendChild(
      h("span", {
        className: "cell-hint neg",
        textContent: pred.floorHintText,
      })
    );
  }
  return stack;
}

function formatParamSourceSummary(sources) {
  if (!sources || typeof sources !== "object") return "—";
  const parts = [];
  const labelMap = { intervalHours: "周期", limits: "上下限", interest8h: "利率" };
  for (const [k, v] of Object.entries(sources)) {
    const isFallback = String(v).startsWith("fallback_");
    parts.push(`${labelMap[k] || k}:${isFallback ? `本地默认(${v.replace(/^fallback_default_?/, "") || "默认值"})` : v}`);
  }
  return parts.join(" · ");
}

function buildDrawerRow(res, pred) {
  const chartMode = state.chartModes.get(res.id) || "zoom";
  const alerts = [];
  const twap = res.twap || {};

  if (res.isDegraded || res.isProxy) {
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: `⚠ 数据源已降级为 Mark-Index 代理（原因：${res.degradedReason || "原生接口不可用"}）。精度降低，结果不计入确定性满费率汇总，亦不可确认锁定。`,
      })
    );
  }
  if (pred.statusCode === "expired") {
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: res.expiryRetryExhausted
          ? "⚠ 当前结算周期已结束，已多次自动重试仍未获取新周期或结算记录；请稍后手动点击「刷新行情」。"
          : "⚠ 当前结算周期已结束且暂未收到结算确认，上一周期预测已失效；系统正在自动拉取下一周期数据。",
      })
    );
  }
  if (pred.statusCode === "insufficient") {
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: `⚠ 数据不足，已暂停精确预测：${pred.pauseReason || "有效样本不足"}。`,
      })
    );
  }
  if (res.flags?.hlCapped) {
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: "⚠ Hyperliquid 盘中已触及 ±0.5%/h 封顶，真实累计可能更极端，预测费率与临界溢价均按单侧保守界限展示。",
      })
    );
  }
  if (res.flags?.hlDeadzone) {
    alerts.push(
      h("div", {
        className: "alert-banner amber",
        textContent: `ℹ Hyperliquid 死区多解：基准费率 +0.00125%/h 对应 P_bar_past ∈ [-0.04%, +0.06%]。预测费率范围 ${fmtPctRange(pred.fPredRange) || "—"}，正满临界范围 ${fmtPctRange(pred.pCapRange, 2) || "—"}，负满临界范围 ${fmtPctRange(pred.pFloorRange, 2) || "—"}。`,
      })
    );
  }
  if (res.flags?.okxNextPeriod && res.lockedPeriod) {
    alerts.push(
      h("div", {
        className: "alert-banner cyan",
        textContent: `ℹ OKX method = next_period：已锁定节点费率 ${fmtPct(res.lockedPeriod.fundingRate, 4)} 不受情景推演影响；上方情景滑块仅作用于后续可预测节点。`,
      })
    );
  }
  if (pred.isSettled) {
    alerts.push(
      h("div", {
        className: "alert-banner cyan",
        textContent: `✓ 交易所已确认本周期结算（实际结算费率 ${fmtPct(pred.fPred, 6)}，结算时间 ${fmtTimeStamp(res.settledFundingTime || res.tEndMs)}）。`,
      })
    );
  } else if (pred.statusCode === "awaiting_settlement") {
    alerts.push(
      h("div", {
        className: "alert-banner cyan",
        textContent: "ℹ 本周期采样已完成（W_rem = 0），等待交易所发布正式结算记录确认「已结算」。",
      })
    );
  }
  if (pred.capHintText) {
    alerts.push(h("div", { className: "alert-banner amber", textContent: `ℹ ${pred.capHintText}` }));
  }
  if (pred.floorHintText) {
    alerts.push(h("div", { className: "alert-banner amber", textContent: `ℹ ${pred.floorHintText}` }));
  }
  for (const n of res.notes || []) {
    if (
      n.includes("已降级") ||
      n.includes("±0.5%/h 封顶") ||
      n.includes("死区") ||
      n.includes("next_period")
    ) {
      continue;
    }
    alerts.push(h("div", { className: "alert-banner amber", textContent: `ℹ ${n}` }));
  }

  const weightLabel =
    res.weightMode === "equal"
      ? res.isHyperliquid
        ? "5s 等权 SMA (M=720)"
        : "1m 等权近似 SMA（官方 5s）"
      : "1m 线性时间递增加权 TWAP (w_i = i)";

  const chartCard = h("div", { className: "chart-card" }, [
    h("div", { className: "card-head" }, [
      h("h3", {
        textContent: res.isHyperliquid
          ? "本小时反推均值区间 vs 实时溢价（5s 等权 SMA）"
          : `本周期溢价走势与满费率平均临界线（${res.weightMode === "equal" ? "等权" : "线性加权"}）`,
      }),
      h("button", {
        type: "button",
        className: "scale-toggle",
        textContent: chartMode === "zoom" ? "切换：含临界线全览" : "切换：曲线放大",
        onClick: (e) => {
          e.stopPropagation();
          state.chartModes.set(res.id, chartMode === "zoom" ? "full" : "zoom");
          renderTable();
        },
      }),
    ]),
  ]);

  const svgHolder = h("div");
  svgHolder.innerHTML = renderPremiumSvg({
    series: twap.series,
    pBarPast: pred.pBarPast,
    pBarPastLow: twap.pBarPastLow ?? null,
    pBarPastHigh: twap.pBarPastHigh ?? null,
    pBarPastBoundOp: twap.pBarPastBoundOp ?? null,
    pNow: res.pNow,
    pBarUpper: pred.pBarUpper,
    pBarLower: pred.pBarLower,
    tStartMs: res.tStartMs,
    tEndMs: res.tEndMs,
    mode: chartMode,
    isHyperliquid: res.isHyperliquid,
    weightMode: res.weightMode || "linear",
    uid: `${res.id}-${res.contract}`,
  });
  chartCard.appendChild(svgHolder);

  const sampleText = twap.sampleCountIsEstimated
    ? `${pred.M} / ~${pred.k}（按时间估算，非真实采集）`
    : `${pred.M} / 实采 ${twap.observedCount ?? pred.k}${twap.filledCount > 0 ? ` + 填 ${twap.filledCount}` : ""}${twap.missingCount > 0 ? ` · 缺 ${twap.missingCount}` : ""}`;

  const coverageText = twap.sampleCountIsEstimated
    ? "实时快照反推（无历史条数）"
    : Number.isFinite(twap.coverageRatio)
      ? `${(twap.coverageRatio * 100).toFixed(1)}%（预期 ${twap.expectedPastCount ?? pred.k} 根已收盘）`
      : "—";

  const paramItems = [
    ["总样本 M / 采样情况", sampleText],
    ["数据覆盖率", coverageText],
    ["W_rem / W_tot", `${fmtNum(pred.wRem, 0)} / ${fmtNum(pred.wTot, 0)} (${pred.wRemPct.toFixed(1)}%)`],
    ["已过缺失权重 W_missing", fmtNum(pred.wMissing || 0, 0)],
    ["累计加权和 S_past", Number.isFinite(pred.sPast) ? pred.sPast.toFixed(6) : "—"],
    [
      "已累计均值 P_bar_past",
      pred.pBarPastBoundOp
        ? `${pred.pBarPastBoundOp} ${fmtPct(pred.pBarPast, 4)}`
        : res.flags?.hlDeadzone
          ? `${fmtPct(pred.pBarPast, 4)} (区间 [-0.04%, +0.06%])`
          : fmtPct(pred.pBarPast, 4),
    ],
    ["基准利率 I_8h", fmtPct(res.interest8h, 4)],
    ["钳位带宽 d", fmtPct(CLAMP_BAND, 4, false)],
    ["正满均值线 P_bar_upper*", fmtPct(pred.pBarUpper, 4)],
    ["负满均值线 P_bar_lower*", fmtPct(pred.pBarLower, 4)],
    [pred.isSimulated ? "推演假设剩余溢价" : "实时剩余假设 P_now", fmtPct(pred.usedRemaining, 4)],
    ["预测结算均值 P_bar_pred", fmtPct(pred.pBarPred, 4)],
    ["当前使用上限 / 下限", `${fmtPct(res.fMax, 3)} / ${fmtPct(res.fMin, 3)}`],
    ["最新采样时间", fmtTimeStamp(twap.latestSampleTs)],
    ["时钟源 / 偏移", `${res.timeSource || "local"} (${Math.round(res.clockOffsetMs || 0)}ms)`],
    ["数据源", res.dataSource || "—"],
  ];

  const paramsGrid = h("div", { className: "params-grid" });
  for (const [k, v] of paramItems) {
    paramsGrid.appendChild(
      h("div", { className: "param-item" }, [
        h("span", { className: "param-k", textContent: k }),
        h("span", { className: "param-v", textContent: v }),
      ])
    );
  }

  const paramsCard = h("div", { className: "params-card" }, [
    h("div", { className: "card-head" }, [
      h("h3", { textContent: `${weightLabel} 参数拆解` }),
      h("span", { className: "dim mono", textContent: `N=${res.intervalHours}h` }),
    ]),
    paramsGrid,
    h("div", {
      className: "drawer-foot-note",
      textContent: `参数来源：${formatParamSourceSummary(res.paramSources)} · 合约：${res.contract}`,
    }),
    h("div", {
      className: "drawer-foot-note warn",
      textContent: "提示：临界溢价是剩余整个周期所需的加权平均溢价，不是瞬间价格触及该数值就会满费率。",
    }),
  ]);

  const innerChildren = [];
  if (alerts.length > 0) {
    innerChildren.push(h("div", { className: "drawer-alerts" }, alerts));
  }
  innerChildren.push(chartCard, paramsCard);

  return h("tr", { className: "drawer-row", dataset: { exchangeId: res.id, rowKind: "drawer" } }, [
    h("td", { colSpan: 7 }, [h("div", { className: "drawer-inner" }, innerChildren)]),
  ]);
}

function buildThreshLine({ side, label, value, boundOp, range, delta, role }) {
  const colorClass = side === "cap" ? "pos" : "neg";
  if (!Number.isFinite(value)) {
    return h("div", { className: "thresh-line dim" }, [`${label} —`]);
  }
  const classes = ["thresh-line"];
  if (role === "primary") classes.push("is-primary", side === "cap" ? "cap-side" : "floor-side", colorClass);
  else if (role === "secondary") classes.push("is-secondary");
  else classes.push(colorClass);

  const children = [];
  if (role === "primary") {
    children.push(h("span", { className: "thresh-near-tag", textContent: "近" }));
  }
  const prefix = boundOp ? `${label} ${boundOp} ` : `${label} `;
  children.push(h("span", { className: "thresh-val", textContent: `${prefix}${fmtPct(value, 2)}` }));
  if (range) {
    children.push(h("span", { className: "thresh-diff", textContent: `区间 ${fmtPctRange(range, 2)}` }));
  } else if (Number.isFinite(delta)) {
    children.push(h("span", { className: "thresh-diff", textContent: `(差 ${fmtPct(delta, 2)})` }));
  }
  return h("div", { className: classes.join(" ") }, children);
}

function buildDualProgress(res, pred) {
  const twap = res.twap || {};
  const isEqual = res.weightMode === "equal";
  const timePct = pred.M > 0 ? Math.max(0, Math.min(100, (pred.k / pred.M) * 100)) : 0;
  const weightAccPct = pred.wTot > 0 ? Math.max(0, Math.min(100, (pred.wPast / pred.wTot) * 100)) : 0;
  const weightRemPct = Math.max(0, Math.min(100, pred.wRemPct));

  return h("div", { className: "dual-prog" }, [
    h(
      "div",
      {
        className: "dual-prog-row",
        title: twap.sampleCountIsEstimated
          ? `估算时间进度：约 ${pred.k} / ${pred.M} 槽位 (${timePct.toFixed(1)}%)，非真实采集条数`
          : `已收盘采样：${pred.k} / ${pred.M} (${timePct.toFixed(1)}%)${twap.missingCount > 0 ? `，缺口 ${twap.missingCount}` : ""}`,
      },
      [
        h("span", { className: "dual-prog-label", textContent: twap.sampleCountIsEstimated ? "估算" : "时间" }),
        h("div", { className: "prog-bar-wrap" }, [
          h("div", { className: "prog-bar-fill time", style: `width:${timePct.toFixed(1)}%` }),
        ]),
        h("span", {
          className: "dual-prog-val",
          textContent: twap.sampleCountIsEstimated
            ? `~${timePct.toFixed(1)}%`
            : `${timePct.toFixed(1)}% (${pred.k}/${pred.M})`,
        }),
      ]
    ),
    h(
      "div",
      {
        className: "dual-prog-row",
        title: isEqual
          ? `等权 SMA：已累计权重 ${weightAccPct.toFixed(1)}%，剩余权重 ${weightRemPct.toFixed(1)}%`
          : `线性 TWAP (w_i=i)：已累计权重 ${weightAccPct.toFixed(1)}%，剩余权重 ${weightRemPct.toFixed(1)}%`,
      },
      [
        h("span", {
          className: "dual-prog-label",
          textContent: isEqual ? "等权" : "权重",
        }),
        h("div", { className: "prog-bar-wrap" }, [
          h("div", { className: "prog-bar-fill weight", style: `width:${weightAccPct.toFixed(1)}%` }),
        ]),
        h("span", {
          className: "dual-prog-val weight-accent",
          textContent: `${isEqual ? "SMA" : "TWAP"} 剩 ${weightRemPct.toFixed(1)}%`,
        }),
      ]
    ),
  ]);
}

function replaceExchangeRow(id) {
  const meta = EXCHANGE_ORDER.find((m) => m.id === id);
  if (!meta) return;
  const existing = Array.from(el.matrixBody.querySelectorAll(`tr[data-exchange-id="${id}"]`));
  const nextRows = buildRow(meta);
  if (existing.length === 0) {
    renderTable();
    return;
  }
  const anchor = existing[0];
  const parent = anchor.parentNode;
  for (const node of nextRows) {
    parent.insertBefore(node, anchor);
  }
  for (const old of existing) {
    old.remove();
  }
}

async function retryExchange(id, { invalidateCache = false } = {}) {
  if (!state.symbol || state.retrying.has(id)) return;
  const sym = state.symbol;
  const seq = state.requestSeq;
  if (invalidateCache) invalidateExchangeCache(id);
  state.retrying.add(id);
  replaceExchangeRow(id);
  try {
    const res = await fetchExchange(id, sym);
    if (seq !== state.requestSeq || sym !== state.symbol) return;
    const prevTracker = state.expiredTriggeredFor.get(id);
    if (
      res.status === "ok" &&
      (res.isSettled || (prevTracker && Number.isFinite(res.tEndMs) && res.tEndMs > prevTracker.tEndMs))
    ) {
      state.expiredTriggeredFor.delete(id);
    }
    state.results.set(id, res);
    state.lastUpdatedAt = Date.now();
  } finally {
    if (seq === state.requestSeq) {
      state.retrying.delete(id);
      replaceExchangeRow(id);
      updateKpis();
    }
  }
}

function buildRow(meta) {
  const res = state.results.get(meta.id);
  const tierClass = res?.isDegraded ? "t3" : meta.tier === 1 ? "t1" : meta.tier === 2 ? "t2" : "t3";
  const shownTierLabel = res?.tierLabel || meta.tierLabel;

  if (!res) {
    return [
      h("tr", { className: "matrix-row muted", dataset: { exchangeId: meta.id } }, [
        h("td", {}, [
          h("div", { className: "venue-cell" }, [
            h("div", { className: "venue-top" }, [
              h("span", { className: "venue-name", textContent: meta.name }),
              h("span", { className: `tier-badge ${tierClass}`, textContent: shownTierLabel }),
            ]),
            h("span", { className: "venue-contract" }, [h("span", { className: "skel", style: "width:96px" })]),
          ]),
        ]),
        h("td", { colSpan: 6, className: "dim" }, ["正在拉取公开行情接口…"]),
      ]),
    ];
  }

  if (res.status === "unlisted") {
    const isDelisted = Boolean(res.flags?.delisted);
    return [
      h("tr", { className: "matrix-row muted", dataset: { exchangeId: meta.id } }, [
        h("td", {}, [
          h("div", { className: "venue-cell" }, [
            h("div", { className: "venue-top" }, [
              h("span", { className: "venue-name", textContent: meta.name }),
              h("span", { className: `tier-badge ${tierClass}`, textContent: meta.tierLabel }),
            ]),
            h("span", { className: "venue-contract", textContent: isDelisted ? `${state.symbol} 已下架` : `未匹配到 ${state.symbol}` }),
          ]),
        ]),
        h("td", { colSpan: 4, className: "dim" }, [
          isDelisted
            ? (res.notes?.[0] || "该合约已下架（isDelisted=true），不参与预测")
            : "该平台未上架此合约（含常见乘数前缀检索）",
        ]),
        h("td", {}, [h("span", { className: "badge badge-muted", textContent: isDelisted ? "已下架" : "未上架" })]),
        h("td", { className: "num dim" }, ["—"]),
      ]),
    ];
  }

  if (res.status === "error") {
    const isRetrying = state.retrying.has(meta.id);
    const errChildren = [
      h("div", { className: "err-msg", textContent: res.error || "接口异常" }),
    ];
    if (meta.id === "okx") {
      errChildren.push(h("div", { className: "err-hint", textContent: `排查提示：${OKX_PROXY_HINT}` }));
    }
    return [
      h("tr", { className: "matrix-row muted error-row", dataset: { exchangeId: meta.id } }, [
        h("td", {}, [
          h("div", { className: "venue-cell" }, [
            h("div", { className: "venue-top" }, [
              h("span", { className: "venue-name", textContent: meta.name }),
              h("span", { className: `tier-badge ${tierClass}`, textContent: meta.tierLabel }),
            ]),
            h("span", { className: "venue-contract", textContent: "拉取异常（不阻塞其余平台）" }),
          ]),
        ]),
        h("td", { colSpan: 4 }, errChildren),
        h("td", {}, [h("span", { className: "badge badge-err", textContent: "请求失败" })]),
        h("td", { className: "num" }, [
          h("button", {
            type: "button",
            className: "btn btn-retry",
            disabled: isRetrying,
            dataset: { retryId: meta.id },
            "aria-label": `重试 ${meta.name}`,
            textContent: isRetrying ? "重试中…" : "重试",
            onClick: (e) => {
              e.stopPropagation();
              retryExchange(meta.id);
            },
          }),
        ]),
      ]),
    ];
  }

  const pred = computePredictionForRow(res);
  const isExpanded = state.expanded.has(meta.id);

  const chevron = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  chevron.setAttribute("viewBox", "0 0 16 16");
  chevron.setAttribute("fill", "none");
  chevron.setAttribute("class", "expand-chevron");
  chevron.innerHTML = `<path d="M6 3.5L10.5 8L6 12.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`;

  const contractLine = h("span", { className: "venue-contract" }, [res.contract]);
  if (res.multiplier && res.multiplier !== "1") {
    contractLine.appendChild(h("span", { className: "mult-tag", textContent: `×${res.multiplier}` }));
  }

  let capRole = "neutral";
  let floorRole = "neutral";
  if (!pred.isLocked && pred.statusCode !== "insufficient" && pred.statusCode !== "expired") {
    const hasCapDist = Number.isFinite(pred.deltaToCap);
    const hasFloorDist = Number.isFinite(pred.deltaToFloor);
    if (hasCapDist && hasFloorDist) {
      const distCap = Math.abs(pred.deltaToCap);
      const distFloor = Math.abs(pred.deltaToFloor);
      if (Math.abs(distCap - distFloor) >= 1e-9) {
        capRole = distCap < distFloor ? "primary" : "secondary";
        floorRole = distFloor < distCap ? "primary" : "secondary";
      }
    } else if (hasCapDist) {
      capRole = "primary";
      floorRole = "secondary";
    } else if (hasFloorDist) {
      capRole = "secondary";
      floorRole = "primary";
    }
  }

  const capLine =
    pred.isSettled
      ? h("div", { className: "thresh-line dim", textContent: "正满: 已结算" })
      : pred.statusCode === "awaiting_settlement"
        ? h("div", { className: "thresh-line dim", textContent: "正满: 待结算" })
        : pred.statusCode === "expired" || pred.statusCode === "insufficient"
          ? h("div", { className: "thresh-line dim", textContent: "正满: —" })
          : buildThreshLine({
              side: "cap",
              label: "正",
              value: pred.pCap,
              boundOp: pred.pCapBoundOp,
              range: pred.pCapRange,
              delta: pred.deltaToCap,
              role: capRole,
            });
  const floorLine =
    pred.isSettled
      ? h("div", { className: "thresh-line dim", textContent: "负满: 已结算" })
      : pred.statusCode === "awaiting_settlement"
        ? h("div", { className: "thresh-line dim", textContent: "负满: 待结算" })
        : pred.statusCode === "expired" || pred.statusCode === "insufficient"
          ? h("div", { className: "thresh-line dim", textContent: "负满: —" })
          : buildThreshLine({
              side: "floor",
              label: "负",
              value: pred.pFloor,
              boundOp: pred.pFloorBoundOp,
              range: pred.pFloorRange,
              delta: pred.deltaToFloor,
              role: floorRole,
            });

  const predPrefix = pred.isSettled
    ? "实结 "
    : pred.statusCode === "expired"
      ? "过期 "
      : res.flags?.okxNextPeriod
        ? (pred.isSimulated ? "下下节点推演 " : "下下节点 ")
        : (pred.isSimulated ? "推演 " : "预测 ");

  const predDisplay =
    pred.fPred === null
      ? `${predPrefix}—`
      : pred.fPredBoundOp
        ? `${predPrefix}${pred.fPredBoundOp} ${fmtPct(pred.fPred, 4)}`
        : `${predPrefix}${fmtPct(pred.fPred, 4)}`;

  const rateColChildren = [
    h("div", {
      className: `cell-primary ${rateClass(pred.fPred)}`,
      textContent: predDisplay,
    }),
  ];
  if (pred.fPredRange) {
    rateColChildren.push(
      h("div", {
        className: "cell-note",
        textContent: `范围 ${fmtPctRange(pred.fPredRange, 4)}`,
      })
    );
  }
  if (res.flags?.okxNextPeriod && res.lockedPeriod) {
    rateColChildren.push(
      h("div", {
        className: "cell-sub",
        textContent: `已锁定节点 ${fmtPct(res.lockedPeriod.fundingRate, 4)}`,
        title: res.lockedPeriod.note,
      })
    );
  } else {
    rateColChildren.push(
      h("div", {
        className: "cell-sub",
        textContent: `盘中 ${fmtPct(res.displayFundingRate, 4)}`,
        title: res.displayFundingNote || "",
      })
    );
  }
  if (pred.isSimulated) {
    rateColChildren.push(h("div", { className: "cell-note", textContent: `按假设 ${fmtPct(pred.usedRemaining, 2)}` }));
  }

  const row = h(
    "tr",
    {
      className: `matrix-row clickable${isExpanded ? " expanded" : ""}`,
      dataset: { exchangeId: meta.id },
      onClick: () => {
        if (state.expanded.has(meta.id)) {
          state.expanded.delete(meta.id);
        } else {
          state.expanded.add(meta.id);
        }
        renderTable();
      },
    },
    [
      h("td", {}, [
        h("div", { className: "venue-cell" }, [
          h("div", { className: "venue-top" }, [
            chevron,
            h("span", { className: "venue-name", textContent: meta.name }),
            h("span", { className: `tier-badge ${tierClass}`, textContent: shownTierLabel }),
          ]),
          contractLine,
        ]),
      ]),
      h("td", {}, [
        h("div", { className: "cell-primary" }, [
          `${res.intervalHours}h · `,
          h("span", {
            className: "countdown-cell",
            dataset: {
              exchangeId: meta.id,
              endMs: String(res.tEndMs),
              offsetMs: String(res.clockOffsetMs || 0),
            },
            textContent: fmtCountdown(res.tEndMs, getEffectiveNowMs(res)),
          }),
        ]),
        buildDualProgress(res, pred),
      ]),
      h("td", { className: "num" }, [
        h("div", { className: "cell-primary pos", textContent: fmtPct(res.fMax, 3) }),
        h("div", { className: "cell-sub neg", textContent: fmtPct(res.fMin, 3) }),
      ]),
      h("td", { className: "num" }, [
        h("div", {
          className: `cell-primary ${rateClass(res.pNow)}`,
          textContent: `今 ${fmtPct(res.pNow, 4)}`,
        }),
        h("div", {
          className: `cell-sub ${rateClass(pred.pBarPast)}`,
          textContent: pred.pBarPastBoundOp
            ? `均 ${pred.pBarPastBoundOp} ${fmtPct(pred.pBarPast, 4)}`
            : `均 ${fmtPct(pred.pBarPast, 4)}`,
        }),
      ]),
      h("td", { className: "num" }, rateColChildren),
      h("td", {}, [buildStatusBadges(res, pred)]),
      h("td", { className: "num" }, [h("div", { className: "thresh-grid" }, [capLine, floorLine])]),
    ]
  );

  return isExpanded ? [row, buildDrawerRow(res, pred)] : [row];
}

function renderTable() {
  el.matrixBody.innerHTML = "";
  if (!state.symbol) {
    el.matrixBody.appendChild(
      h("tr", { className: "empty-state-row" }, [
        h("td", { colSpan: 7 }, [
          h("div", { className: "empty-state" }, [
            h("p", { className: "empty-state-title", textContent: "暂未选择币种" }),
            h("p", {
              className: "empty-state-desc",
              textContent: "请输入基础币名并点击「查询」，或点击上方「热门」/「最近」筹码开始查询 7 所资金费率。",
            }),
          ]),
        ]),
      ])
    );
    updateKpis();
    return;
  }
  for (const meta of EXCHANGE_ORDER) {
    for (const tr of buildRow(meta)) {
      el.matrixBody.appendChild(tr);
    }
  }
  updateKpis();
}

function setLoadingUi(loading) {
  state.loading = loading;
  el.refreshBtn.disabled = loading;
  el.refreshDot.className = loading ? "btn-dot loading" : "btn-dot";
  el.refreshLabel.textContent = loading ? "刷新中…" : "刷新行情";
}

async function runSearch(rawSymbol, { silent = false, invalidateCaches = false } = {}) {
  const base = normalizeBaseSymbol(rawSymbol);
  if (!base) return;
  const changed = base !== state.symbol;
  state.symbol = base;
  el.input.value = base;
  el.clearBtn.hidden = false;
  updateUrlSymbol(base);
  saveRecent(base);
  renderChips();

  const seq = ++state.requestSeq;
  state.retrying.clear();
  if (changed) {
    state.expanded.clear();
    state.expiredTriggeredFor.clear();
  }
  if (invalidateCaches) {
    state.expiredTriggeredFor.clear();
    invalidateExchangeCache();
  }
  if (!silent) {
    state.results.clear();
    renderTable();
  }
  setLoadingUi(true);
  updateKpis();

  const jobs = EXCHANGE_ORDER.map((meta) =>
    fetchExchange(meta.id, base).then((res) => {
      if (seq !== state.requestSeq) return;
      state.results.set(meta.id, res);
      state.lastUpdatedAt = Date.now();
      renderTable();
    })
  );

  await Promise.allSettled(jobs);
  if (seq === state.requestSeq) {
    state.lastUpdatedAt = Date.now();
    setLoadingUi(false);
    updateKpis();
  }
}

function syncAutoRefresh() {
  if (state.autoTimer) {
    clearInterval(state.autoTimer);
    state.autoTimer = null;
  }
  if (state.autoRefresh) {
    state.autoTimer = setInterval(() => {
      if (!state.loading && state.symbol && document.visibilityState === "visible") {
        runSearch(state.symbol, { silent: true });
      }
    }, AUTO_REFRESH_MS);
  }
}

function tickCountdowns() {
  const nowLocal = Date.now();
  const expiredIds = [];
  for (const meta of EXCHANGE_ORDER) {
    const res = state.results.get(meta.id);
    if (!res || res.status !== "ok" || !Number.isFinite(res.tEndMs)) continue;
    const effNow = nowLocal + (Number.isFinite(res.clockOffsetMs) ? res.clockOffsetMs : 0);
    if (effNow >= res.tEndMs && !res.isSettled) {
      const inSettlementGrace = isInSettlementGrace(res, effNow);
      let needsRender = false;
      if (!inSettlementGrace && !res.isExpired) {
        res.isExpired = true;
        needsRender = true;
      }
      if (state.symbol && !state.retrying.has(meta.id)) {
        const rec = state.expiredTriggeredFor.get(meta.id);
        const tracker = rec && rec.tEndMs === res.tEndMs
          ? rec
          : { tEndMs: res.tEndMs, lastAttemptMs: 0, attempts: 0 };
        if (tracker.attempts < EXPIRY_RETRY_DELAYS_MS.length) {
          const delay = EXPIRY_RETRY_DELAYS_MS[tracker.attempts];
          if (tracker.attempts === 0 || nowLocal - tracker.lastAttemptMs >= delay) {
            tracker.lastAttemptMs = nowLocal;
            tracker.attempts += 1;
            state.expiredTriggeredFor.set(meta.id, tracker);
            res.expiryRetryExhausted = false;
            expiredIds.push(meta.id);
          }
        } else if (!res.expiryRetryExhausted) {
          res.expiryRetryExhausted = true;
          needsRender = true;
        }
      }
      if (needsRender) {
        replaceExchangeRow(meta.id);
        updateKpis();
      }
    }
  }

  // Auto-invalidate cache and fetch next cycle even when 30s auto-refresh is OFF.
  for (const id of expiredIds) {
    retryExchange(id, { invalidateCache: true });
  }

  const cells = document.querySelectorAll(".countdown-cell");
  for (const node of cells) {
    const endMs = Number(node.dataset.endMs);
    const offsetMs = Number(node.dataset.offsetMs || 0);
    if (Number.isFinite(endMs) && endMs > 0) {
      node.textContent = fmtCountdown(endMs, Date.now() + (Number.isFinite(offsetMs) ? offsetMs : 0));
    }
  }
  const soonestMs = Number(el.kpiSoonest.dataset.endMs);
  const soonestOffset = Number(el.kpiSoonest.dataset.offsetMs || 0);
  if (Number.isFinite(soonestMs) && soonestMs > 0) {
    el.kpiSoonest.textContent = `最近结算 ${fmtCountdown(soonestMs, Date.now() + (Number.isFinite(soonestOffset) ? soonestOffset : 0))}`;
  }
}

function bindEvents() {
  el.form.addEventListener("submit", (e) => {
    e.preventDefault();
    const base = normalizeBaseSymbol(el.input.value);
    if (!base) {
      el.input.focus();
      return;
    }
    runSearch(base);
  });

  el.input.addEventListener("input", () => {
    el.clearBtn.hidden = el.input.value.trim().length === 0;
  });

  el.clearBtn.addEventListener("click", () => {
    el.input.value = "";
    el.clearBtn.hidden = true;
    el.input.focus();
  });

  el.refreshBtn.addEventListener("click", () => {
    if (!state.symbol) {
      el.input.focus();
      return;
    }
    runSearch(state.symbol, { silent: true, invalidateCaches: true });
  });

  if (el.themeToggle) {
    el.themeToggle.addEventListener("click", () => {
      const current = document.documentElement.dataset.theme === "light" ? "light" : "dark";
      applyTheme(current === "light" ? "dark" : "light", true);
    });
  }

  try {
    const mq = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)");
    if (mq && typeof mq.addEventListener === "function") {
      mq.addEventListener("change", (ev) => {
        if (!getStoredTheme()) {
          applyTheme(ev.matches ? "light" : "dark", false);
        }
      });
    }
  } catch {
    // ignore matchMedia listener errors
  }

  el.autoToggle.addEventListener("change", () => {
    state.autoRefresh = el.autoToggle.checked;
    syncAutoRefresh();
  });

  el.scenarioSlider.addEventListener("input", () => {
    const pct = Number(el.scenarioSlider.value);
    el.scenarioInput.value = pct.toFixed(2);
    state.assumedRemaining = pct / 100;
    updateScenarioUi();
    renderTable();
  });

  el.scenarioInput.addEventListener("input", () => {
    const raw = el.scenarioInput.value.trim();
    if (raw === "") {
      state.assumedRemaining = null;
      el.scenarioSlider.value = "0";
    } else {
      const pct = Number(raw);
      if (Number.isFinite(pct)) {
        state.assumedRemaining = pct / 100;
        el.scenarioSlider.value = String(Math.max(-10, Math.min(10, pct)));
      }
    }
    updateScenarioUi();
    renderTable();
  });

  el.scenarioReset.addEventListener("click", () => {
    state.assumedRemaining = null;
    el.scenarioInput.value = "";
    el.scenarioSlider.value = "0";
    updateScenarioUi();
    renderTable();
  });
}

function init() {
  applyTheme(document.documentElement.dataset.theme || getStoredTheme() || getSystemTheme(), false);
  bindEvents();
  const params = new URLSearchParams(window.location.search);
  const urlSym = normalizeBaseSymbol(params.get("symbol"));
  state.symbol = urlSym;
  el.input.value = urlSym;
  el.clearBtn.hidden = urlSym.length === 0;
  updateScenarioUi();
  renderChips();
  renderTable();
  if (urlSym) {
    runSearch(urlSym);
  }
  state.countdownTimer = setInterval(tickCountdowns, 1000);
}

init();
