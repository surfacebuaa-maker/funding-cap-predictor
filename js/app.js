// Main UI controller for Funding Cap Predictor (pure DOM, zero dependencies).

import { CLAMP_BAND, evaluateMarketPrediction } from "./math.js";
import { EXCHANGE_ORDER, fetchExchange, normalizeBaseSymbol } from "./exchanges.js?v=20261222-1";
import { renderPremiumSvg } from "./svg.js?v=20261222-1";

const HOT_SYMBOLS = ["INIT", "BTC", "PEPE", "TRUMP", "ETH", "SOL", "DOGE", "ENA"];
const RECENT_KEY = "fcp_recent_symbols_v1";
const THEME_KEY = "fcp_theme_v1";
const MAX_RECENT = 8;
const AUTO_REFRESH_MS = 30000;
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

function fmtNum(v, digits = 2) {
  if (!Number.isFinite(v)) return "—";
  return v.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtCountdown(tEndMs) {
  if (!Number.isFinite(tEndMs)) return "—";
  const diffSec = Math.max(0, Math.floor((tEndMs - Date.now()) / 1000));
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

function computePredictionForRow(res) {
  if (!res || res.status !== "ok") return null;
  const twap = res.twap;
  return evaluateMarketPrediction({
    intervalHours: res.intervalHours,
    interest8h: res.interest8h,
    fMin: res.fMin,
    fMax: res.fMax,
    wTot: twap.wTot,
    wPast: twap.wPast,
    wRem: twap.wRem,
    sPast: twap.sPast,
    k: twap.k,
    M: twap.M,
    pBarPast: twap.pBarPast,
    pNow: res.pNow,
    assumedRemainingPremium: state.assumedRemaining,
    band: CLAMP_BAND,
  });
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
    const d = new Date(state.lastUpdatedAt);
    el.kpiUpdated.textContent = `更新于 ${d.toTimeString().slice(0, 8)}`;
  } else {
    el.kpiUpdated.textContent = "等待查询";
  }

  let okCount = 0;
  let unlistedCount = 0;
  let errCount = 0;
  let capPos = 0;
  let capNeg = 0;
  let approaching = 0;
  let soonestEnd = Infinity;

  for (const meta of EXCHANGE_ORDER) {
    const res = state.results.get(meta.id);
    if (!res) continue;
    if (res.status === "ok") {
      okCount += 1;
      if (Number.isFinite(res.tEndMs) && res.tEndMs > Date.now() && res.tEndMs < soonestEnd) {
        soonestEnd = res.tEndMs;
      }
      const pred = computePredictionForRow(res);
      if (pred) {
        if (pred.statusCode === "cap_pos") capPos += 1;
        else if (pred.statusCode === "cap_neg") capNeg += 1;
        else if (pred.statusCode === "approaching") approaching += 1;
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
  el.kpiCappedSub.textContent = `正满 ${capPos} · 负满 ${capNeg}`;

  el.kpiApproaching.textContent = String(approaching);
  el.kpiApproaching.className = `kpi-value mono${approaching > 0 ? " has-warn" : ""}`;
  el.kpiSoonest.dataset.endMs = Number.isFinite(soonestEnd) ? String(soonestEnd) : "";
  el.kpiSoonest.textContent = Number.isFinite(soonestEnd)
    ? `最近结算 ${fmtCountdown(soonestEnd)}`
    : "最近结算 —";
}

function buildStatusBadges(res, pred) {
  const stack = h("div", { className: "status-stack" });
  const badgeClassMap = {
    cap_pos: "badge badge-cap-pos",
    cap_neg: "badge badge-cap-neg",
    approaching: "badge badge-approaching",
    locked: "badge badge-locked",
    normal: "badge badge-normal",
  };
  stack.appendChild(
    h("span", {
      className: badgeClassMap[pred.statusCode] || "badge badge-normal",
      textContent: pred.statusLabel,
    })
  );
  if (pred.lockLikelyText && !pred.isLocked) {
    stack.appendChild(
      h("span", {
        className: "badge badge-flag-orange",
        textContent: "大概率锁定",
        title: pred.lockLikelyText,
      })
    );
  }
  if (res.flags?.okxNextPeriod) {
    stack.appendChild(
      h("span", {
        className: "badge badge-locked",
        textContent: "next_period",
        title: "下节点费率已锁定，当前溢价计入下下节点",
      })
    );
  }
  if (res.flags?.hlCapped) {
    stack.appendChild(
      h("span", {
        className: "badge badge-flag-orange",
        textContent: "HL 已封顶保守",
        title: "盘中已触及 ±0.5% 封顶，真实累计可能更极端，临界值为保守值",
      })
    );
  } else if (res.flags?.hlDeadzone) {
    stack.appendChild(
      h("span", {
        className: "badge badge-approaching",
        textContent: "死区近似",
        title: "当前处于死区（≈+0.00125%/h），按基准 I_8h = +0.01% 近似",
      })
    );
  }
  return stack;
}

function buildDrawerRow(res, pred) {
  const chartMode = state.chartModes.get(res.id) || "zoom";
  const alerts = [];

  if (res.flags?.hlCapped) {
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: "⚠ 盘中已触及 ±0.5% 封顶，真实累计可能更极端，临界值为保守值（按 ±4.05% 计算）。",
      })
    );
  }
  if (res.flags?.hlDeadzone) {
    alerts.push(
      h("div", {
        className: "alert-banner amber",
        textContent: "ℹ Hyperliquid 实时费率位于死区（≈0.00125%/h），已累计均值按基准 I_8h = +0.01% 近似反推。",
      })
    );
  }
  if (res.flags?.okxNextPeriod) {
    alerts.push(
      h("div", {
        className: "alert-banner cyan",
        textContent: "ℹ OKX method = next_period：下节点费率已锁定，当前溢价计入下下节点。",
      })
    );
  }
  if (pred.isLocked) {
    alerts.push(
      h("div", {
        className: "alert-banner cyan",
        textContent: "ℹ 剩余权重 W_rem = 0：本周期结算费率已锁定。",
      })
    );
  } else if (pred.lockLikelyText) {
    const dir = pred.pCapLockHint ? "正满（p_cap < 0）" : "负满（p_floor > 0）";
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: `⚠ ${dir}：${pred.lockLikelyText}。`,
      })
    );
  }
  for (const n of res.notes || []) {
    if (
      n.includes("±0.5% 封顶") ||
      n.includes("死区") ||
      n.includes("next_period") ||
      n.includes("下节点费率已锁定")
    ) {
      continue;
    }
    alerts.push(h("div", { className: "alert-banner amber", textContent: `ℹ ${n}` }));
  }

  const chartCard = h("div", { className: "chart-card" }, [
    h("div", { className: "card-head" }, [
      h("h3", {
        textContent: res.isHyperliquid
          ? "本小时反推均值 vs 实时溢价（5s 等权 SMA）"
          : "本周期 1m 溢价走势与满费率平均临界线",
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
    series: res.twap.series,
    pBarPast: pred.pBarPast,
    pNow: res.pNow,
    pBarUpper: pred.pBarUpper,
    pBarLower: pred.pBarLower,
    tStartMs: res.tStartMs,
    tEndMs: res.tEndMs,
    mode: chartMode,
    isHyperliquid: res.isHyperliquid,
    uid: `${res.id}-${res.contract}`,
  });
  chartCard.appendChild(svgHolder);

  const paramItems = [
    ["总样本 M / 已采集 k", `${pred.M} / ${pred.k}`],
    ["W_rem / W_tot", `${fmtNum(pred.wRem, 0)}/${fmtNum(pred.wTot, 0)} (${pred.wRemPct.toFixed(1)}%)`],
    ["累计加权和 S_past", Number.isFinite(pred.sPast) ? pred.sPast.toFixed(6) : "—"],
    ["已累计均值 P_bar_past", fmtPct(pred.pBarPast, 4)],
    ["基准利率 I_8h", fmtPct(res.interest8h, 4)],
    ["钳位带宽 d", fmtPct(CLAMP_BAND, 4, false)],
    ["正满均值线 P_bar_upper*", fmtPct(pred.pBarUpper, 4)],
    ["负满均值线 P_bar_lower*", fmtPct(pred.pBarLower, 4)],
    [
      pred.isSimulated ? "推演假设剩余溢价" : "实时剩余假设 P_now",
      fmtPct(pred.usedRemaining, 4),
    ],
    ["预测结算均值 P_bar_pred", fmtPct(pred.pBarPred, 4)],
    ["当前使用上限 / 下限", `${fmtPct(res.fMax, 3)} / ${fmtPct(res.fMin, 3)}`],
    ["费率占上限比例", `${pred.utilizationPct.toFixed(1)}%`],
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
      h("h3", {
        textContent: res.isHyperliquid ? "等权 SMA 反解参数拆解" : "线性时间加权 TWAP 参数拆解",
      }),
      h("span", { className: "dim mono", textContent: `N=${res.intervalHours}h` }),
    ]),
    paramsGrid,
    h("div", {
      className: "drawer-foot-note",
      textContent: `权重模型：${res.isHyperliquid ? "M=720 等权每 5s 采样" : `w_i = i (i=1..${pred.M})，实际观测 ${res.twap.observedCount} 根，缺口填充 ${res.twap.filledCount} 根`} · 合约：${res.contract}`,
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

function buildThreshLine({ side, label, value, delta, role }) {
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
  children.push(h("span", { className: "thresh-val", textContent: `${label} ${fmtPct(value, 2)}` }));
  if (Number.isFinite(delta)) {
    children.push(h("span", { className: "thresh-diff", textContent: `(差 ${fmtPct(delta, 2)})` }));
  }
  return h("div", { className: classes.join(" ") }, children);
}

function buildDualProgress(res, pred) {
  const timePct = pred.M > 0 ? Math.max(0, Math.min(100, (pred.k / pred.M) * 100)) : 0;
  const weightAccPct = Math.max(0, Math.min(100, 100 - pred.wRemPct));
  const weightRemPct = Math.max(0, Math.min(100, pred.wRemPct));

  return h("div", { className: "dual-prog" }, [
    h(
      "div",
      {
        className: "dual-prog-row",
        title: `时间进度：已过 ${pred.k} / ${pred.M} 样本 (${timePct.toFixed(1)}%)`,
      },
      [
        h("span", { className: "dual-prog-label", textContent: "时间" }),
        h("div", { className: "prog-bar-wrap" }, [
          h("div", { className: "prog-bar-fill time", style: `width:${timePct.toFixed(1)}%` }),
        ]),
        h("span", { className: "dual-prog-val", textContent: `${timePct.toFixed(1)}% (${pred.k}/${pred.M})` }),
      ]
    ),
    h(
      "div",
      {
        className: "dual-prog-row",
        title: res.isHyperliquid
          ? `Hyperliquid 5s 等权 SMA：已累计 ${weightAccPct.toFixed(1)}%，剩余权重 ${weightRemPct.toFixed(1)}%`
          : `线性 TWAP (w_i=i)：已累计权重 ${weightAccPct.toFixed(1)}%，剩余权重 ${weightRemPct.toFixed(1)}%`,
      },
      [
        h("span", {
          className: "dual-prog-label",
          textContent: res.isHyperliquid ? "等权" : "权重",
        }),
        h("div", { className: "prog-bar-wrap" }, [
          h("div", { className: "prog-bar-fill weight", style: `width:${weightAccPct.toFixed(1)}%` }),
        ]),
        h("span", {
          className: "dual-prog-val weight-accent",
          textContent: res.isHyperliquid
            ? `SMA 剩 ${weightRemPct.toFixed(1)}%`
            : `${weightAccPct.toFixed(1)}% · 剩 ${weightRemPct.toFixed(1)}%`,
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

async function retryExchange(id) {
  if (!state.symbol || state.retrying.has(id)) return;
  const sym = state.symbol;
  const seq = state.requestSeq;
  state.retrying.add(id);
  replaceExchangeRow(id);
  try {
    const res = await fetchExchange(id, sym);
    if (seq !== state.requestSeq || sym !== state.symbol) return;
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
  const tierClass = meta.tier === 1 ? "t1" : meta.tier === 2 ? "t2" : "t3";

  // Loading placeholder
  if (!res) {
    return [
      h("tr", { className: "matrix-row muted", dataset: { exchangeId: meta.id } }, [
        h("td", {}, [
          h("div", { className: "venue-cell" }, [
            h("div", { className: "venue-top" }, [
              h("span", { className: "venue-name", textContent: meta.name }),
              h("span", { className: `tier-badge ${tierClass}`, textContent: meta.tierLabel }),
            ]),
            h("span", { className: "venue-contract" }, [h("span", { className: "skel", style: "width:96px" })]),
          ]),
        ]),
        h("td", { colSpan: 6, className: "dim" }, ["正在拉取公开行情接口…"]),
      ]),
    ];
  }

  // Unlisted graceful mute
  if (res.status === "unlisted") {
    return [
      h("tr", { className: "matrix-row muted", dataset: { exchangeId: meta.id } }, [
        h("td", {}, [
          h("div", { className: "venue-cell" }, [
            h("div", { className: "venue-top" }, [
              h("span", { className: "venue-name", textContent: meta.name }),
              h("span", { className: `tier-badge ${tierClass}`, textContent: meta.tierLabel }),
            ]),
            h("span", { className: "venue-contract", textContent: `未匹配到 ${state.symbol}` }),
          ]),
        ]),
        h("td", { colSpan: 4, className: "dim" }, ["该平台未上架此合约（含常见乘数前缀检索）"]),
        h("td", {}, [h("span", { className: "badge badge-muted", textContent: "未上架" })]),
        h("td", { className: "num dim" }, ["—"]),
      ]),
    ];
  }

  // Error isolated row with single-exchange retry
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
  if (!pred.isLocked) {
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

  const capLine = pred.isLocked
    ? h("div", { className: "thresh-line dim", textContent: "正满: 已锁定" })
    : buildThreshLine({ side: "cap", label: "正", value: pred.pCap, delta: pred.deltaToCap, role: capRole });
  const floorLine = pred.isLocked
    ? h("div", { className: "thresh-line dim", textContent: "负满: 已锁定" })
    : buildThreshLine({ side: "floor", label: "负", value: pred.pFloor, delta: pred.deltaToFloor, role: floorRole });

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
            h("span", { className: `tier-badge ${tierClass}`, textContent: meta.tierLabel }),
          ]),
          contractLine,
        ]),
      ]),
      h("td", {}, [
        h("div", { className: "cell-primary" }, [
          `${res.intervalHours}h · `,
          h("span", {
            className: "countdown-cell",
            dataset: { endMs: String(res.tEndMs) },
            textContent: fmtCountdown(res.tEndMs),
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
          textContent: `均 ${fmtPct(pred.pBarPast, 4)}`,
        }),
      ]),
      h("td", { className: "num" }, [
        h("div", {
          className: `cell-primary ${rateClass(pred.fPred)}`,
          textContent: `${pred.isSimulated ? "推演 " : "预测 "}${fmtPct(pred.fPred, 4)}`,
        }),
        h("div", {
          className: "cell-sub",
          textContent: `盘中 ${fmtPct(res.displayFundingRate, 4)}`,
          title: res.displayFundingNote || "",
        }),
        pred.isSimulated
          ? h("div", { className: "cell-note", textContent: `按假设 ${fmtPct(pred.usedRemaining, 2)}` })
          : res.flags?.okxNextPeriod
            ? h("div", { className: "cell-note", textContent: "下节点已锁定" })
            : null,
      ]),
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

async function runSearch(rawSymbol, { silent = false } = {}) {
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
  if (changed || !silent) {
    if (changed) state.expanded.clear();
    if (!silent) {
      state.results.clear();
      renderTable();
    }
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
  const cells = document.querySelectorAll(".countdown-cell");
  for (const node of cells) {
    const endMs = Number(node.dataset.endMs);
    if (Number.isFinite(endMs) && endMs > 0) {
      node.textContent = fmtCountdown(endMs);
    }
  }
  const soonestMs = Number(el.kpiSoonest.dataset.endMs);
  if (Number.isFinite(soonestMs) && soonestMs > 0) {
    el.kpiSoonest.textContent = `最近结算 ${fmtCountdown(soonestMs)}`;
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
    runSearch(state.symbol, { silent: true });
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
