// Main UI controller for Funding Cap Predictor (pure DOM, zero dependencies).

import { CLAMP_BAND, evaluateMarketPrediction } from "./math.js";
import { EXCHANGE_ORDER, fetchExchange, normalizeBaseSymbol } from "./exchanges.js";
import { renderPremiumSvg } from "./svg.js";

const HOT_SYMBOLS = ["INIT", "BTC", "PEPE", "TRUMP", "ETH", "SOL", "DOGE", "ENA"];
const RECENT_KEY = "fcp_recent_symbols_v1";
const MAX_RECENT = 8;
const AUTO_REFRESH_MS = 30000;

const state = {
  symbol: "INIT",
  loading: false,
  requestSeq: 0,
  autoRefresh: false,
  autoTimer: null,
  countdownTimer: null,
  assumedRemaining: null, // decimal ratio (e.g. 0.01 = 1%) or null for live P_now
  results: new Map(), // id -> exchange result object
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
  el.kpiCoverageSub.textContent = `未上架 ${unlistedCount} · 异常 ${errCount}`;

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
    ["权重比 W_rem / W_tot", `${fmtNum(pred.wRem, 0)} / ${fmtNum(pred.wTot, 0)} (${pred.wRemPct.toFixed(1)}%)`],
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

  return h("tr", { className: "drawer-row" }, [
    h("td", { colSpan: 7 }, [h("div", { className: "drawer-inner" }, innerChildren)]),
  ]);
}

function buildRow(meta) {
  const res = state.results.get(meta.id);
  const tierClass = meta.tier === 1 ? "t1" : meta.tier === 2 ? "t2" : "t3";

  // Loading placeholder
  if (!res) {
    return [
      h("tr", { className: "matrix-row muted" }, [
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
      h("tr", { className: "matrix-row muted" }, [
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

  // Error isolated row
  if (res.status === "error") {
    return [
      h("tr", { className: "matrix-row muted" }, [
        h("td", {}, [
          h("div", { className: "venue-cell" }, [
            h("div", { className: "venue-top" }, [
              h("span", { className: "venue-name", textContent: meta.name }),
              h("span", { className: `tier-badge ${tierClass}`, textContent: meta.tierLabel }),
            ]),
            h("span", { className: "venue-contract", textContent: "拉取异常（不阻塞其余平台）" }),
          ]),
        ]),
        h("td", { colSpan: 4, className: "neg" }, [res.error || "接口异常"]),
        h("td", {}, [h("span", { className: "badge badge-err", textContent: "请求失败" })]),
        h("td", { className: "num dim" }, ["—"]),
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

  const weightFill = h("div", {
    className: "weight-bar-fill",
    style: `width:${Math.max(0, Math.min(100, 100 - pred.wRemPct)).toFixed(1)}%`,
  });

  const capLine = pred.isLocked
    ? h("div", { className: "thresh-line dim", textContent: "正满: 已锁定" })
    : h("div", { className: "thresh-line" }, [
        h("span", { className: "pos", textContent: `正 ${fmtPct(pred.pCap, 2)}` }),
        h("span", {
          className: "thresh-diff",
          textContent: `(差 ${fmtPct(pred.deltaToCap, 2)})`,
        }),
      ]);
  const floorLine = pred.isLocked
    ? h("div", { className: "thresh-line dim", textContent: "负满: 已锁定" })
    : h("div", { className: "thresh-line" }, [
        h("span", { className: "neg", textContent: `负 ${fmtPct(pred.pFloor, 2)}` }),
        h("span", {
          className: "thresh-diff",
          textContent: `(差 ${fmtPct(pred.deltaToFloor, 2)})`,
        }),
      ]);

  const row = h(
    "tr",
    {
      className: `matrix-row clickable${isExpanded ? " expanded" : ""}`,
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
        h("div", {
          className: "cell-sub",
          textContent: `剩余权重 ${pred.wRemPct.toFixed(1)}% (${pred.k}/${pred.M})`,
        }),
        h("div", { className: "weight-bar-wrap" }, [weightFill]),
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
      if (!state.loading && document.visibilityState === "visible") {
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
    runSearch(el.input.value);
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
    runSearch(state.symbol, { silent: true });
  });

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
  bindEvents();
  const params = new URLSearchParams(window.location.search);
  const urlSym = normalizeBaseSymbol(params.get("symbol"));
  state.symbol = urlSym || "INIT";
  updateScenarioUi();
  renderChips();
  renderTable();
  runSearch(state.symbol);
  state.countdownTimer = setInterval(tickCountdowns, 1000);
}

init();
