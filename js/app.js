// Main UI controller for Funding Cap Predictor (pure DOM, zero dependencies).

import {
  CLAMP_BAND,
  evaluateMarketPrediction,
  formatExactPctNumber,
  formatOneSidedBoundPct,
  getCriticalDigits,
  getFundingLimitStatus,
  isReliableIntervalSource,
  roundBoundPct,
  roundCriticalPct,
  validatePeriodConsistency,
} from "./math.js?v=20261230-5";
import {
  EXCHANGE_ORDER,
  fetchExchange,
  invalidateExchangeCache,
  normalizeBaseSymbol,
} from "./exchanges.js?v=20261230-5";
import { renderPremiumSvg } from "./svg.js?v=20261230-5";

const HOT_SYMBOLS = ["INIT", "BTC", "PEPE", "TRUMP", "ETH", "SOL", "DOGE", "ENA"];
const RECENT_KEY = "fcp_recent_symbols_v1";
const THEME_KEY = "fcp_theme_v1";
const MAX_RECENT = 8;
const AUTO_REFRESH_MS = 30000;
const ROLLOVER_RETRY_DELAYS_MS = [0, 5000, 10000, 20000, 30000, 60000];
const ROLLOVER_LOW_FREQ_RETRY_MS = 60000;
const OKX_PROXY_HINT = "请确认代理将 www.okx.com 走非受限区节点";

const state = {
  symbol: "",
  loading: false,
  requestSeq: 0,
  exchangeSeq: new Map(), // id -> monotonic per-exchange fetch sequence
  autoRefresh: false,
  autoTimer: null,
  countdownTimer: null,
  assumedRemaining: null, // decimal ratio (e.g. 0.01 = 1%) or null for live P_now
  assumedRemainingRaw: null, // exact raw percentage string typed by user (preserves trailing/6+ decimals)
  results: new Map(), // id -> exchange result object
  retrying: new Set(), // exchange ids currently retrying individually
  inFlightExchanges: new Set(), // exchange ids with ANY active fetch (runSearch or retryExchange)
  rolloverTrackers: new Map(), // id -> { exchangeId, symbol, previousFundingTime, previousIntervalHours, attempts, lastAttemptMs, nextRetryMs, inFlight, completed, exhausted, stopAutoRetry, reason, lastSettled, isPeriodSyncOnly }
  trustedPeriods: new Map(), // `${id}|${symbol}|${contract}` -> { exchangeId, symbol, contract, intervalHours, tStartMs, tEndMs, confirmedAtMs, intervalSource, lastSettledTimeMs, clockOffsetMs }
  latestTrustedContract: new Map(), // `${id}|${symbol}` -> contract
  lastSettledByExchange: new Map(), // id -> { fundingTime, tEndMs, fundingRate, intervalHours }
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
  kpiCappedLabel: document.getElementById("kpi-capped-label"),
  kpiCapped: document.getElementById("kpi-capped"),
  kpiCappedSub: document.getElementById("kpi-capped-sub"),
  kpiApproaching: document.getElementById("kpi-approaching"),
  kpiSoonest: document.getElementById("kpi-soonest"),
  matrixBody: document.getElementById("matrix-body"),
};

function fmtPct(v, digits = 4, signed = true) {
  if (!Number.isFinite(v)) return "—";
  const pct = v * 100;
  const rounded = Number(pct.toFixed(digits));
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : pct;
  const sign = signed && normalized > 0 ? "+" : "";
  return `${sign}${normalized.toFixed(digits)}%`;
}

function fmtPctExactNum(pctNum, digits = 4, signed = true) {
  return formatExactPctNumber(pctNum, digits, signed);
}

function getScenarioDisplayDigits(decimalVal, rawPctText = null, floorDigits = 2, maxDigits = 10) {
  let digits = floorDigits;
  if (typeof rawPctText === "string") {
    const trimmed = rawPctText.trim();
    const m = trimmed.match(/^[+-]?\d*\.(\d+)$/);
    if (m) {
      digits = Math.max(digits, m[1].length);
    }
  }
  if (Number.isFinite(decimalVal)) {
    const fixed = Math.abs(decimalVal * 100).toFixed(maxDigits);
    const trimmedFrac = (fixed.split(".")[1] || "").replace(/0+$/, "");
    digits = Math.max(digits, trimmedFrac.length);
  }
  return Math.min(maxDigits, Math.max(floorDigits, digits));
}

function formatScenarioPct(decimalVal, rawPctText = null, minDigits = 2, maxDigits = 10) {
  if (!Number.isFinite(decimalVal)) return "—";
  const digits = getScenarioDisplayDigits(decimalVal, rawPctText, minDigits, maxDigits);
  return fmtPct(decimalVal, digits, true);
}

function formatRateWithLimitGuard(fPred, fMin, fMax, baseDigits, limitHitSide) {
  if (!Number.isFinite(fPred)) return "—";
  const baseText = fmtPct(fPred, baseDigits);
  if (limitHitSide !== null && limitHitSide !== undefined) return baseText;
  const maxText = Number.isFinite(fMax) ? fmtPct(fMax, baseDigits) : null;
  const minText = Number.isFinite(fMin) ? fmtPct(fMin, baseDigits) : null;
  if (baseText !== maxText && baseText !== minText) return baseText;
  for (let d = baseDigits + 1; d <= 8; d++) {
    const cand = fmtPct(fPred, d);
    const mx = Number.isFinite(fMax) ? fmtPct(fMax, d) : null;
    const mn = Number.isFinite(fMin) ? fmtPct(fMin, d) : null;
    if (cand !== mx && cand !== mn) return cand;
  }
  // If still rounded onto the cap/floor at 8dp while strictly inside, round strictly inward away from the colliding bound.
  const at8 = fmtPct(fPred, 8);
  const max8 = Number.isFinite(fMax) ? fmtPct(fMax, 8) : null;
  const min8 = Number.isFinite(fMin) ? fmtPct(fMin, 8) : null;
  const inwardSide = at8 === max8 ? "low" : at8 === min8 ? "high" : (fPred >= 0 ? "low" : "high");
  const inwardPct = roundBoundPct(fPred, inwardSide, 8);
  return fmtPctExactNum(inwardPct, 8, true);
}

function getResultExchangeNowMs(res) {
  if (res && Number.isFinite(res.exchangeNowMs)) return res.exchangeNowMs;
  return getEffectiveNowMs(res);
}

function isPermanentExitResult(res) {
  return Boolean(
    res &&
    (res.status === "unlisted" ||
      res.flags?.delisted ||
      res.flags?.unsupportedFormula ||
      res.formulaType === "noRate")
  );
}

function trustedPeriodKey(id, sym, contract) {
  return `${id}|${sym}|${contract}`;
}

function getTrustedPeriod(id, sym, contract = null) {
  if (!id || !sym) return null;
  if (contract) {
    return state.trustedPeriods.get(trustedPeriodKey(id, sym, contract)) || null;
  }
  const latestContract = state.latestTrustedContract.get(`${id}|${sym}`);
  if (!latestContract) return null;
  return state.trustedPeriods.get(trustedPeriodKey(id, sym, latestContract)) || null;
}

function saveTrustedPeriod(id, sym, res) {
  if (!id || !sym || !res || res.status !== "ok" || !res.contract) return;
  if (isPermanentExitResult(res) || res.periodSyncing || res.periodUnverified) return;
  const intervalSource = res.paramSources?.intervalHours ?? null;
  if (!isReliableIntervalSource(intervalSource)) return;
  if (
    !Number.isFinite(res.tStartMs) ||
    !Number.isFinite(res.tEndMs) ||
    !Number.isFinite(res.intervalHours) ||
    res.intervalHours <= 0
  ) {
    return;
  }
  const key = trustedPeriodKey(id, sym, res.contract);
  const existing = state.trustedPeriods.get(key);
  const lastSettledTimeMs = Number.isFinite(res.latestSettledTimeMs)
    ? res.latestSettledTimeMs
    : (existing?.lastSettledTimeMs ?? null);
  state.trustedPeriods.set(key, {
    exchangeId: id,
    symbol: sym,
    contract: res.contract,
    intervalHours: res.intervalHours,
    tStartMs: res.tStartMs,
    tEndMs: res.tEndMs,
    confirmedAtMs: getResultExchangeNowMs(res),
    intervalSource,
    lastSettledTimeMs,
    clockOffsetMs: Number.isFinite(res.clockOffsetMs) ? res.clockOffsetMs : 0,
  });
  state.latestTrustedContract.set(`${id}|${sym}`, res.contract);
}

function isParamConflictCode(code) {
  return (
    code === "invalid_period_params" ||
    code === "invalid_clock" ||
    code === "invalid_limits" ||
    code === "invalid_interest" ||
    code === "period_span_mismatch" ||
    code === "unreliable_interval_source" ||
    code === "window_in_future" ||
    code === "stale_period_regression" ||
    code === "period_param_changed_same_end" ||
    code === "period_overlap_conflict" ||
    code === "latest_settlement_mismatch" ||
    code === "multi_period_grid_mismatch" ||
    code === "settlement_history_unavailable"
  );
}

function evaluateRolloverReadiness(res, prevFundingTime = null, options = false) {
  const opts = typeof options === "boolean" ? { isPeriodSyncOnly: options } : (options || {});
  const isPeriodSyncOnly = Boolean(opts.isPeriodSyncOnly);
  const isAwaitingDataOnly = Boolean(opts.isAwaitingDataOnly);
  const trustedSnap = opts.trustedSnap || null;
  if (isPermanentExitResult(res)) {
    return {
      permanentExit: true,
      valid: false,
      periodTimeConfirmed: false,
      periodParamsConfirmed: false,
      periodMarketDataReady: false,
      intervalChanged: false,
      reason: null,
      code: "permanent_exit",
    };
  }
  if (!res || res.status !== "ok") {
    return {
      permanentExit: false,
      valid: false,
      periodTimeConfirmed: false,
      periodParamsConfirmed: false,
      periodMarketDataReady: false,
      intervalChanged: false,
      reason: null,
      code: "fetch_error",
    };
  }
  const hasRolloverPrev = Number.isFinite(prevFundingTime) && !isPeriodSyncOnly;
  const useTrustedSameEnd = !hasRolloverPrev && Boolean(trustedSnap);
  const comparePrevFundingTime = hasRolloverPrev
    ? prevFundingTime
    : useTrustedSameEnd
      ? trustedSnap.tEndMs
      : null;
  const prevIntervalHours =
    Number.isFinite(trustedSnap?.intervalHours)
      ? trustedSnap.intervalHours
      : Number.isFinite(opts.previousIntervalHours)
        ? opts.previousIntervalHours
        : null;
  const intervalChanged =
    Number.isFinite(prevIntervalHours) &&
    Number.isFinite(res.intervalHours) &&
    Math.abs(res.intervalHours - prevIntervalHours) > 1e-6;
  const requireReliableIntervalSource =
    typeof opts.requireReliableIntervalSource === "boolean"
      ? opts.requireReliableIntervalSource
      : true;
  const requireActiveWindow = hasRolloverPrev || isPeriodSyncOnly || isAwaitingDataOnly;
  const consistency = validatePeriodConsistency({
    tStartMs: res.tStartMs,
    tEndMs: res.tEndMs,
    intervalHours: res.intervalHours,
    exchangeNowMs: getResultExchangeNowMs(res),
    previousFundingTime: comparePrevFundingTime,
    previousIntervalHours: prevIntervalHours,
    previousTStartMs: trustedSnap?.tStartMs ?? null,
    previousTEndMs: trustedSnap?.tEndMs ?? (hasRolloverPrev ? prevFundingTime : null),
    previousIntervalSource: trustedSnap?.intervalSource ?? null,
    latestSettledTimeMs: res.latestSettledTimeMs ?? null,
    latestSettledStatus: res.latestSettledStatus ?? null,
    isSettled: Boolean(res.isSettled && Number.isFinite(res.settledFundingRate)),
    allowSameEnd: useTrustedSameEnd,
    intervalSource: res.paramSources?.intervalHours ?? null,
    fMin: res.fMin,
    fMax: res.fMax,
    interest8h: res.interest8h,
    requireReliableIntervalSource,
    requireActiveWindow,
  });
  if (!consistency.valid) {
    return {
      permanentExit: false,
      valid: false,
      periodTimeConfirmed: consistency.periodTimeConfirmed,
      periodParamsConfirmed: false,
      periodMarketDataReady: false,
      intervalChanged,
      reason: consistency.reason,
      code: consistency.code,
    };
  }
  const hasRecoverableGap = Boolean(res.awaitingPeriodData || res.recoverableDataGap);
  const marketDataReady = !hasRecoverableGap;
  return {
    permanentExit: false,
    valid: marketDataReady,
    periodTimeConfirmed: true,
    periodParamsConfirmed: true,
    periodMarketDataReady: marketDataReady,
    intervalChanged,
    reason: marketDataReady
      ? null
      : res.awaitingPeriodData
        ? "新周期已确认，但暂未收到可用溢价行情"
        : (res.twap?.pauseReason || "部分已收盘历史样本暂缺，继续退避重试"),
    code: marketDataReady
      ? "ok"
      : res.awaitingPeriodData
        ? "awaiting_period_data"
        : "partial_period_data",
  };
}

function fmtPctRange(range, digits = 4) {
  if (!Array.isArray(range) || range.length !== 2 || !Number.isFinite(range[0]) || !Number.isFinite(range[1])) {
    return null;
  }
  return `[${fmtPct(range[0], digits)}, ${fmtPct(range[1], digits)}]`;
}

function fmtRateRangeOutward(center, range, digits = 5) {
  if (!Array.isArray(range) || range.length !== 2 || !Number.isFinite(range[0]) || !Number.isFinite(range[1])) {
    return null;
  }
  let lo = Math.min(range[0], range[1]);
  let hi = Math.max(range[0], range[1]);
  if (Number.isFinite(center)) {
    if (center < lo) lo = center;
    if (center > hi) hi = center;
  }
  const loPct = roundBoundPct(lo, "low", digits);
  const hiPct = roundBoundPct(hi, "high", digits);
  const loStr = fmtPctExactNum(loPct, digits);
  const hiStr = fmtPctExactNum(hiPct, digits);
  if (loStr === hiStr) return null; // collapse identical displayed interval to single value
  return `[${loStr}, ${hiStr}]`;
}

function isNearSettlement(res, pred) {
  if (pred && Number.isFinite(pred.wRemPct) && pred.wRemPct > 0 && pred.wRemPct <= 5) return true;
  if (res && Number.isFinite(res.tEndMs)) {
    const remMs = res.tEndMs - getEffectiveNowMs(res);
    if (remMs > 0 && remMs <= 120000) return true;
  }
  return false;
}

function formatCriticalDisplay(v, side, boundOp, nearSettlement = false, forcedDigits = null) {
  if (!Number.isFinite(v)) return null;
  const digits = forcedDigits !== null ? forcedDigits : getCriticalDigits(v, nearSettlement);
  const op = boundOp || (side === "floor" ? "≤" : "≥");
  // When boundOp is explicitly set (HL capped one-sided conservative bound on unknown true threshold):
  //   ">=" (real >= v) must floor so real >= displayed; "<=" (real <= v) must ceil so real <= displayed.
  // When boundOp is null (exact critical value for user scenario entry):
  //   "cap" must ceil (displayed >= pCap), "floor" must floor (displayed <= pFloor).
  const roundSide = boundOp === ">="
    ? "floor"
    : boundOp === "<="
      ? "cap"
      : side === "floor"
        ? "floor"
        : "cap";
  const pct = roundCriticalPct(v, roundSide, digits);
  return {
    digits,
    pct,
    op,
    roundSide,
    text: `${op} ${fmtPctExactNum(pct, digits)}`,
    fullTitle: `完整精度：${op} ${fmtPct(v, 8)}（保守${roundSide === "floor" ? "向下" : "向上"}取整至 ${digits} 位小数）`,
  };
}

function formatCriticalRangeDisplay(range, nearSettlement = false, forcedDigits = null) {
  if (!Array.isArray(range) || range.length !== 2 || !Number.isFinite(range[0]) || !Number.isFinite(range[1])) {
    return null;
  }
  const lo = Math.min(range[0], range[1]);
  const hi = Math.max(range[0], range[1]);
  const digits = forcedDigits !== null
    ? forcedDigits
    : Math.max(getCriticalDigits(lo, nearSettlement), getCriticalDigits(hi, nearSettlement));
  const loPct = roundBoundPct(lo, "low", digits);
  const hiPct = roundBoundPct(hi, "high", digits);
  const loStr = fmtPctExactNum(loPct, digits);
  const hiStr = fmtPctExactNum(hiPct, digits);
  if (loStr === hiStr) return null;
  return `[${loStr}, ${hiStr}]`;
}

function resolveSharedCriticalDigits(v, range, nearSettlement = false) {
  let d = getCriticalDigits(v, nearSettlement);
  if (Array.isArray(range) && range.length === 2 && Number.isFinite(range[0]) && Number.isFinite(range[1])) {
    d = Math.max(d, getCriticalDigits(range[0], nearSettlement), getCriticalDigits(range[1], nearSettlement));
  }
  return d;
}

function isValidRolloverResult(res, prevFundingTime) {
  return evaluateRolloverReadiness(res, prevFundingTime, false).valid;
}

function nextExchangeSeq(id) {
  const next = (state.exchangeSeq.get(id) || 0) + 1;
  state.exchangeSeq.set(id, next);
  return next;
}

function getRolloverTracker(id) {
  const tr = state.rolloverTrackers.get(id);
  if (!tr || tr.symbol !== state.symbol || tr.completed) return null;
  return tr;
}

function ensureRolloverTracker(id, res, nowLocal) {
  const existing = state.rolloverTrackers.get(id);
  if (
    existing &&
    existing.symbol === state.symbol &&
    !existing.completed &&
    existing.previousFundingTime === res.tEndMs
  ) {
    return existing;
  }
  const cachedSettled = state.lastSettledByExchange.get(id) || null;
  const prevSettled =
    res.isSettled && Number.isFinite(res.settledFundingRate)
      ? {
          tEndMs: res.tEndMs,
          fundingTime: res.settledFundingTime || res.tEndMs,
          fundingRate: res.settledFundingRate,
          intervalHours: res.intervalHours,
        }
      : isAdjacentPreviousSettled(cachedSettled, res)
        ? cachedSettled
        : null;
  const tracker = {
    exchangeId: id,
    symbol: state.symbol,
    previousFundingTime: res.tEndMs,
    previousIntervalHours: res.intervalHours,
    attempts: 0,
    lastAttemptMs: 0,
    nextRetryMs: nowLocal,
    inFlight: false,
    completed: false,
    exhausted: false,
    stopAutoRetry: false,
    reason: null,
    isPeriodSyncOnly: false,
    lastSettled: prevSettled,
  };
  state.rolloverTrackers.set(id, tracker);
  return tracker;
}

function ensurePeriodSyncTracker(id, res, nowLocal, reason, trustedSnap = null) {
  const existing = state.rolloverTrackers.get(id);
  if (existing && existing.symbol === state.symbol && !existing.completed) {
    existing.reason = "period_syncing";
    existing.isAwaitingDataOnly = false;
    existing.stopAutoRetry = false;
    if (trustedSnap && !Number.isFinite(existing.previousFundingTime)) {
      existing.previousFundingTime = trustedSnap.tEndMs;
      existing.previousIntervalHours = trustedSnap.intervalHours;
      existing.isPeriodSyncOnly = false;
    }
    return existing;
  }
  const hasSnap = Boolean(trustedSnap && Number.isFinite(trustedSnap.tEndMs));
  const tracker = {
    exchangeId: id,
    symbol: state.symbol,
    previousFundingTime: hasSnap ? trustedSnap.tEndMs : null,
    previousIntervalHours: hasSnap ? trustedSnap.intervalHours : null,
    attempts: 0,
    lastAttemptMs: 0,
    nextRetryMs: nowLocal + ROLLOVER_RETRY_DELAYS_MS[1],
    inFlight: false,
    completed: false,
    exhausted: false,
    stopAutoRetry: false,
    reason: "period_syncing",
    isPeriodSyncOnly: !hasSnap,
    isAwaitingDataOnly: false,
    lastSettled: null,
  };
  state.rolloverTrackers.set(id, tracker);
  res.rolloverInvalidReason = reason;
  return tracker;
}

function ensureAwaitingDataTracker(id, res, nowLocal, reason = "awaiting_period_data") {
  const existing = state.rolloverTrackers.get(id);
  const src = String(res.paramSources?.intervalHours || "").trim();
  const hadReliableIntervalSource = isReliableIntervalSource(src);
  if (existing && existing.symbol === state.symbol && !existing.completed) {
    existing.reason = reason;
    if (hadReliableIntervalSource) existing.requireReliableIntervalSource = true;
    return existing;
  }
  const tracker = {
    exchangeId: id,
    symbol: state.symbol,
    previousFundingTime: null,
    previousIntervalHours: res.intervalHours ?? null,
    attempts: 0,
    lastAttemptMs: 0,
    nextRetryMs: nowLocal + ROLLOVER_RETRY_DELAYS_MS[1],
    inFlight: false,
    completed: false,
    exhausted: false,
    stopAutoRetry: false,
    reason,
    isPeriodSyncOnly: false,
    isAwaitingDataOnly: true,
    requireReliableIntervalSource: hadReliableIntervalSource,
    lastSettled: null,
  };
  state.rolloverTrackers.set(id, tracker);
  if (reason === "awaiting_period_data") {
    res.rolloverAwaitingData = true;
  }
  return tracker;
}

function isAdjacentPreviousSettled(lastSettled, res) {
  if (!lastSettled || !res || !Number.isFinite(lastSettled.tEndMs) || !Number.isFinite(res.tEndMs)) return false;
  if (lastSettled.tEndMs >= res.tEndMs) return false;
  if (Number.isFinite(res.tStartMs)) {
    return Math.abs(res.tStartMs - lastSettled.tEndMs) <= 60000;
  }
  return false;
}

function recordExchangeResult(id, res, sym) {
  const nowLocal = Date.now();
  const tracker = state.rolloverTrackers.get(id);
  const trustedSnap = res?.status === "ok" && res.contract
    ? getTrustedPeriod(id, sym, res.contract)
    : getTrustedPeriod(id, sym);

  // Unified period consistency validation across ALL entry points (cold start, click, submit, auto, rollover, sleep).
  const activeTracker = tracker && tracker.symbol === sym && !tracker.completed ? tracker : null;

  // Reject stale older settled responses during an active rollover before updating lastSettled or rendering "已结算".
  // Fall back to trustedSnap.tEndMs when activeTracker.previousFundingTime is null (e.g. isAwaitingDataOnly).
  const rolloverRefEndMs = Number.isFinite(activeTracker?.previousFundingTime)
    ? activeTracker.previousFundingTime
    : Number.isFinite(trustedSnap?.tEndMs)
      ? trustedSnap.tEndMs
      : null;
  const isStaleRolloverSettled =
    Boolean(
      res.status === "ok" &&
      activeTracker &&
      !activeTracker.isPeriodSyncOnly &&
      Number.isFinite(rolloverRefEndMs) &&
      Number.isFinite(res.tEndMs) &&
      res.tEndMs < rolloverRefEndMs - 60000
    );
  if (isStaleRolloverSettled) {
    res.isSettled = false;
    res.settledFundingRate = null;
    res.settledFundingTime = null;
    res.periodSyncing = true;
    res.isExpired = false;
    res.rolloverInvalidReason = "返回了早于待切换结算时刻的旧周期记录，等待同步";
    invalidateExchangeCache(id);
    activeTracker.inFlight = false;
    if (activeTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length) {
      activeTracker.exhausted = true;
    }
    res.rolloverPending = true;
    res.expiryRetryExhausted = activeTracker.exhausted;
    activeTracker.reason = "period_syncing";
    activeTracker.stopAutoRetry = false;
    if (activeTracker.lastSettled) {
      res.previousSettled = activeTracker.lastSettled;
    }
    state.results.set(id, res);
    return;
  }

  const useSameEndSnap =
    res.status === "ok" &&
    trustedSnap &&
    Number.isFinite(res.tEndMs) &&
    Math.abs(res.tEndMs - trustedSnap.tEndMs) <= 60000 &&
    (Boolean(activeTracker?.isPeriodSyncOnly) || getResultExchangeNowMs(res) < trustedSnap.tEndMs);
  const readiness = evaluateRolloverReadiness(
    res,
    activeTracker && !useSameEndSnap ? activeTracker.previousFundingTime : null,
    {
      isPeriodSyncOnly: Boolean(activeTracker?.isPeriodSyncOnly),
      isAwaitingDataOnly: Boolean(activeTracker?.isAwaitingDataOnly),
      requireReliableIntervalSource: true,
      trustedSnap,
      previousIntervalHours: activeTracker?.previousIntervalHours ?? trustedSnap?.intervalHours ?? null,
    }
  );

  const isParamConflict = res.status === "ok" && isParamConflictCode(readiness.code);

  // Only persist settled history after checking the record is not a stale/conflicting older cycle.
  const canAcceptSettledRecord =
    res.status === "ok" &&
    res.isSettled &&
    Number.isFinite(res.settledFundingRate) &&
    !isParamConflict &&
    (!activeTracker || !Number.isFinite(activeTracker.previousFundingTime) || res.tEndMs >= activeTracker.previousFundingTime - 60000) &&
    (!trustedSnap || !Number.isFinite(res.tEndMs) || res.tEndMs >= trustedSnap.tEndMs - 60000);
  if (canAcceptSettledRecord) {
    const settledInfo = {
      tEndMs: res.tEndMs,
      fundingTime: res.settledFundingTime || res.tEndMs,
      fundingRate: res.settledFundingRate,
      intervalHours: res.intervalHours,
    };
    state.lastSettledByExchange.set(id, settledInfo);
    if (activeTracker) {
      activeTracker.lastSettled = settledInfo;
    }
  }

  if (readiness.permanentExit) {
    if (activeTracker) {
      activeTracker.completed = true;
      activeTracker.inFlight = false;
      activeTracker.stopAutoRetry = true;
      state.rolloverTrackers.delete(id);
    }
    state.results.set(id, res);
    return;
  }

  const allowUnverifiedMultiPeriodDegrade =
    readiness.code === "settlement_history_unavailable" &&
    (readiness.intervalChanged || (activeTracker && activeTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length));

  if (allowUnverifiedMultiPeriodDegrade) {
    res.periodUnverified = true;
    res.periodSyncing = false;
    res.rolloverInvalidReason = readiness.reason;
    res.isExpired = false;
    const hasDataGap = Boolean(res.awaitingPeriodData || res.recoverableDataGap);
    if (hasDataGap) {
      const gapReason = res.awaitingPeriodData ? "awaiting_period_data" : "partial_period_data";
      const gapTracker = activeTracker || ensureAwaitingDataTracker(id, res, nowLocal, gapReason);
      gapTracker.inFlight = false;
      gapTracker.reason = gapReason;
      if (gapTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length) {
        gapTracker.exhausted = true;
        // Keep 60s low-freq recovery alive while period verification is still unavailable.
        gapTracker.reason = "period_unverified";
        gapTracker.stopAutoRetry = false;
        gapTracker.nextRetryMs = nowLocal + ROLLOVER_LOW_FREQ_RETRY_MS;
      }
      res.rolloverPending = true;
      res.expiryRetryExhausted = gapTracker.exhausted;
      if (res.awaitingPeriodData) res.rolloverAwaitingData = true;
    } else {
      const unvTracker = ensurePeriodSyncTracker(id, res, nowLocal, readiness.reason, trustedSnap);
      unvTracker.inFlight = false;
      unvTracker.reason = "period_unverified";
      unvTracker.exhausted = unvTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length;
      unvTracker.stopAutoRetry = false;
      unvTracker.nextRetryMs = nowLocal + ROLLOVER_LOW_FREQ_RETRY_MS;
    }
    state.results.set(id, res);
    return;
  }

  if (readiness.valid) {
    const coldHistoryUnavailable = !trustedSnap && !activeTracker?.previousFundingTime && res.latestSettledStatus === "error";
    res.periodUnverified = coldHistoryUnavailable;
    if (!coldHistoryUnavailable) {
      saveTrustedPeriod(id, sym, res);
      if (activeTracker) {
        activeTracker.completed = true;
        activeTracker.inFlight = false;
        activeTracker.exhausted = false;
        activeTracker.stopAutoRetry = false;
        if (activeTracker.lastSettled && isAdjacentPreviousSettled(activeTracker.lastSettled, res)) {
          res.previousSettled = activeTracker.lastSettled;
        }
        state.rolloverTrackers.delete(id);
      } else {
        const lastSettled = state.lastSettledByExchange.get(id);
        if (isAdjacentPreviousSettled(lastSettled, res)) {
          res.previousSettled = lastSettled;
        }
      }
    } else {
      if (!res.rolloverInvalidReason) {
        res.rolloverInvalidReason = "历史结算记录暂不可用，当前按周期参数降级显示";
      }
      // Keep finite backoff (then 60s low-freq) retry so transient cold-start 503 auto-verifies even with auto-refresh OFF.
      const coldTracker = ensurePeriodSyncTracker(id, res, nowLocal, res.rolloverInvalidReason, null);
      coldTracker.inFlight = false;
      coldTracker.reason = "period_unverified";
      coldTracker.isPeriodSyncOnly = true;
      coldTracker.stopAutoRetry = false;
      if (coldTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length) {
        coldTracker.exhausted = true;
        coldTracker.nextRetryMs = nowLocal + ROLLOVER_LOW_FREQ_RETRY_MS;
      }
      res.rolloverPending = true;
      res.expiryRetryExhausted = coldTracker.exhausted;
    }
    state.results.set(id, res);
    return;
  }

  const isMarketDataGap =
    res.status === "ok" &&
    readiness.periodTimeConfirmed &&
    readiness.periodParamsConfirmed &&
    !readiness.periodMarketDataReady;

  if (isParamConflict) {
    res.isSettled = false;
    res.settledFundingRate = null;
    res.settledFundingTime = null;
    res.periodSyncing = true;
    res.rolloverInvalidReason = readiness.reason;
    res.isExpired = false;
    invalidateExchangeCache(id);
    const syncTracker = ensurePeriodSyncTracker(id, res, nowLocal, readiness.reason, trustedSnap);
    syncTracker.inFlight = false;
    if (syncTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length) {
      syncTracker.exhausted = true;
    }
    res.rolloverPending = true;
    res.expiryRetryExhausted = syncTracker.exhausted;
    syncTracker.reason = "period_syncing";
    syncTracker.stopAutoRetry = false;
    if (syncTracker.lastSettled) {
      res.previousSettled = syncTracker.lastSettled;
    }
  } else if (isMarketDataGap) {
    if (res.latestSettledStatus !== "error") {
      saveTrustedPeriod(id, sym, res);
    } else {
      res.periodUnverified = true;
    }
    const gapReason = res.awaitingPeriodData ? "awaiting_period_data" : "partial_period_data";
    const gapTracker = activeTracker
      ? activeTracker
      : ensureAwaitingDataTracker(id, res, nowLocal, gapReason);
    gapTracker.inFlight = false;
    if (gapTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length) {
      gapTracker.exhausted = true;
    }
    res.rolloverPending = true;
    res.expiryRetryExhausted = gapTracker.exhausted;
    res.isExpired = false;
    if (res.awaitingPeriodData) {
      res.rolloverAwaitingData = true;
      res.rolloverInvalidReason = readiness.reason;
    } else {
      res.rolloverAwaitingData = false;
    }
    gapTracker.reason = gapReason;
    if (gapTracker.exhausted) {
      if (res.periodUnverified) {
        // Keep 60s low-freq verification alive even when market data is missing/partial.
        gapTracker.reason = "period_unverified";
        gapTracker.stopAutoRetry = false;
        gapTracker.nextRetryMs = nowLocal + ROLLOVER_LOW_FREQ_RETRY_MS;
      } else {
        gapTracker.stopAutoRetry = true;
      }
    }
    if (gapTracker.lastSettled && isAdjacentPreviousSettled(gapTracker.lastSettled, res)) {
      res.previousSettled = gapTracker.lastSettled;
    }
  } else if (activeTracker) {
    activeTracker.inFlight = false;
    if (activeTracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length) {
      activeTracker.exhausted = true;
    }
    res.rolloverPending = true;
    res.expiryRetryExhausted = activeTracker.exhausted;
    activeTracker.reason = readiness.code;
    activeTracker.stopAutoRetry = false;
    const effNow = nowLocal + (Number.isFinite(res.clockOffsetMs) ? res.clockOffsetMs : 0);
    if (res.status === "ok" && !res.isSettled && !isInSettlementGrace(res, effNow)) {
      res.isExpired = true;
      if (res.tEndMs > (activeTracker.previousFundingTime ?? -Infinity)) {
        res.rolloverInvalidReason = readiness.reason || "新周期返回参数不完整或无效，正在退避重试";
      }
    }
  } else if (res.status === "ok") {
    const lastSettled = state.lastSettledByExchange.get(id);
    if (isAdjacentPreviousSettled(lastSettled, res)) {
      res.previousSettled = lastSettled;
    }
  }
  state.results.set(id, res);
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
    isExpired: expiredNow && !res.periodSyncing && !res.awaitingPeriodData && !res.rolloverAwaitingData,
    periodSyncing: Boolean(res.periodSyncing),
    awaitingPeriodData: Boolean(res.awaitingPeriodData || res.rolloverAwaitingData),
    isProxy: Boolean(res.isProxy),
    isHyperliquid: Boolean(res.isHyperliquid),
    hlCapped: Boolean(res.flags?.hlCapped),
    hlDeadzone: Boolean(res.flags?.hlDeadzone),
    missingCount: twap.missingCount || 0,
    pauseReason: res.rolloverInvalidReason || res.premiumPauseReason || twap.pauseReason || null,
  });
}

function isDeterministicSummaryRow(res, pred) {
  if (!res || !pred) return false;
  if (res.isSettled || pred.statusCode === "settled") return false;
  if (res.periodSyncing || res.periodUnverified || res.isPremiumStale) return false;
  if (res.isProxy || res.isDegraded || pred.dataDegraded) return false;
  if (res.isHyperliquid) return false;
  if (
    pred.statusCode === "insufficient" ||
    pred.statusCode === "expired" ||
    pred.statusCode === "period_syncing" ||
    pred.statusCode === "awaiting_period_data"
  ) {
    return false;
  }
  return true;
}

function updateScenarioUi() {
  if (state.assumedRemaining === null) {
    el.scenarioStatus.textContent = "实时模式（各所取当前 P_now）";
    el.scenarioStatus.className = "scenario-pill";
  } else {
    el.scenarioStatus.textContent = `情景推演：假设剩余溢价 ${formatScenarioPct(state.assumedRemaining, state.assumedRemainingRaw, 2)}`;
    el.scenarioStatus.className = "scenario-pill simulated";
  }
}

function updateKpis() {
  el.kpiSymbol.textContent = state.symbol || "—";
  if (el.kpiCappedLabel) {
    el.kpiCappedLabel.textContent = state.assumedRemaining === null ? "预计满费率" : "推演满费率";
  }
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
  let settledHistoryCount = 0;
  let soonestEnd = Infinity;
  let soonestOffset = 0;

  for (const meta of EXCHANGE_ORDER) {
    const res = state.results.get(meta.id);
    if (!res) continue;
    if (res.status === "ok") {
      okCount += 1;
      const effNow = getEffectiveNowMs(res);
      if (!res.isSettled && !res.periodSyncing && Number.isFinite(res.tEndMs) && res.tEndMs > effNow && res.tEndMs < soonestEnd) {
        soonestEnd = res.tEndMs;
        soonestOffset = res.clockOffsetMs || 0;
      }
      const pred = computePredictionForRow(res);
      if (pred) {
        const limitSide = pred.limitHitSide ?? getFundingLimitStatus(pred.fPred, res.fMin, res.fMax);
        if (res.isSettled || pred.statusCode === "settled") {
          settledHistoryCount += 1;
        } else if (!isDeterministicSummaryRow(res, pred)) {
          excludedEstimateCount += 1;
        } else if (
          pred.statusCode === "cap_pos" ||
          pred.statusCode === "cap_pos_zero_rem" ||
          (pred.statusCode === "awaiting_settlement" && limitSide === "pos")
        ) {
          capPos += 1;
        } else if (
          pred.statusCode === "cap_neg" ||
          pred.statusCode === "cap_neg_zero_rem" ||
          (pred.statusCode === "awaiting_settlement" && limitSide === "neg")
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
  const subNotes = [];
  if (excludedEstimateCount > 0) subNotes.push(`不含 ${excludedEstimateCount} 所代理/不足/反推`);
  if (settledHistoryCount > 0) subNotes.push(`不含 ${settledHistoryCount} 所上期已结`);
  el.kpiCappedSub.textContent =
    subNotes.length > 0
      ? `正满 ${capPos} · 负满 ${capNeg}（${subNotes.join("，")}）`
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
    awaiting_period_data: "badge badge-approaching",
    period_syncing: "badge badge-flag-orange",
    settled: "badge badge-locked",
    insufficient: "badge badge-insufficient",
    expired: "badge badge-flag-orange",
    normal: "badge badge-normal",
  };
  const showStalePrimary =
    Boolean(res.isPremiumStale) &&
    pred.statusCode === "normal";
  stack.appendChild(
    h("span", {
      className: showStalePrimary
        ? "badge badge-flag-orange"
        : badgeClassMap[pred.statusCode] || "badge badge-normal",
      textContent: showStalePrimary ? "溢价滞后" : pred.statusLabel,
      title: pred.pauseReason || "",
    })
  );
  if (
    res.isPremiumStale &&
    pred.statusCode !== "settled" &&
    pred.statusCode !== "expired" &&
    pred.statusCode !== "period_syncing" &&
    pred.statusCode !== "awaiting_period_data"
  ) {
    if (!showStalePrimary) {
      stack.appendChild(
        h("span", {
          className: "badge badge-flag-orange",
          textContent: "溢价滞后",
          title: "当前预测使用的溢价已落后于预期已收盘时间",
        })
      );
    }
    if (res.pNowSource === "stale_last_close") {
      const lagLabel = Number.isFinite(res.premiumLagMs)
        ? `沿用上次收盘溢价 · 滞后 ${Math.round(res.premiumLagMs / 1000)}s`
        : "沿用上次收盘溢价";
      stack.appendChild(
        h("span", {
          className: "badge badge-approaching",
          textContent: lagLabel,
          title: "最新应收盘溢价缺失，已回用历史收盘溢价，已排除出确定性汇总",
        })
      );
    }
  }
  if (pred.statusCode === "awaiting_period_data") {
    const tracker = getRolloverTracker(res.id);
    if (tracker?.exhausted) {
      stack.appendChild(
        h("span", {
          className: "badge badge-flag-orange",
          textContent: "新周期行情暂不可用",
          title: "已完成有限次退避重试，仍未收到可用新周期行情；可点击手动刷新",
        })
      );
    }
  }
  if (
    res.periodUnverified &&
    pred.statusCode !== "settled" &&
    pred.statusCode !== "expired" &&
    pred.statusCode !== "period_syncing" &&
    pred.statusCode !== "awaiting_period_data"
  ) {
    stack.appendChild(
      h("span", {
        className: "badge badge-flag-orange",
        textContent: "历史核验降级",
        title: res.rolloverInvalidReason || "历史结算记录暂不可用，当前结果未计入确定性汇总",
      })
    );
  }
  if (res.isDegraded || res.isProxy) {
    stack.appendChild(
      h("span", {
        className: "badge badge-degraded",
        textContent: "已降级·代理估算",
        title: res.degradedReason || "原生溢价接口不可用，已降级为 Mark-Index 代理估算",
      })
    );
  }
  if (pred.statusCode === "settled") {
    const tracker = getRolloverTracker(res.id);
    stack.appendChild(
      h("span", {
        className: tracker?.exhausted ? "badge badge-flag-orange" : "badge badge-muted",
        textContent: tracker?.exhausted ? "下一周期数据暂不可用" : "历史已结·待换期",
        title: tracker?.exhausted
          ? "已多次自动重试仍未获取下一周期，系统继续低频恢复，可点击手动刷新"
          : "上一期实际结算仅作历史展示，不计入当前周期预计满费率汇总",
      })
    );
  }
  if (res.flags?.minuteApprox1h && pred.statusCode !== "period_syncing") {
    stack.appendChild(
      h("span", {
        className: "badge badge-approaching",
        textContent: "1m等权近似",
        title: "当前采用1m近似采样，实际结算可能因5s采样差异触及上下限。",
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
        textContent: res.rolloverInvalidReason
          ? `⚠ ${res.rolloverInvalidReason}；可手动点击「刷新行情」。`
          : res.expiryRetryExhausted
            ? "⚠ 下一周期数据暂不可用：已多次退避自动重试仍未获取新周期或结算记录；系统将继续低频恢复，您也可以手动点击「刷新行情」。"
            : "⚠ 当前结算周期已结束且暂未收到结算确认，上一周期预测已失效；系统正在按退避策略自动拉取下一周期数据。",
      })
    );
  }
  if (res.flags?.minuteApprox1h && pred.statusCode !== "settled" && pred.statusCode !== "insufficient" && pred.statusCode !== "period_syncing") {
    alerts.push(
      h("div", {
        className: "alert-banner amber",
        textContent: "⚠ 当前采用1m近似采样，实际结算可能因5s采样差异触及上下限。",
      })
    );
  }
  if (res.previousSettled && Number.isFinite(res.previousSettled.fundingRate)) {
    alerts.push(
      h("div", {
        className: "alert-banner cyan",
        textContent: `ℹ 上一期实际结算历史：${fmtPct(res.previousSettled.fundingRate, res.isHyperliquid ? 5 : 6)}（结算时间 ${fmtTimeStamp(res.previousSettled.fundingTime)}），不计入本周期预测汇总。`,
      })
    );
  }
  if (pred.statusCode === "period_syncing") {
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: `⚠ 周期参数同步中：${res.rolloverInvalidReason || pred.pauseReason || "结算窗口与周期参数尚未一致"}。已暂停预测并隐藏临界值，系统正在刷新参数缓存并退避重试。`,
      })
    );
  }
  if (res.periodUnverified && pred.statusCode !== "period_syncing") {
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: `⚠ 历史核验降级：${res.rolloverInvalidReason || "历史结算记录暂不可用，当前按周期参数降级显示"}，已排除出确定性汇总。`,
      })
    );
  }
  if (pred.statusCode === "awaiting_period_data") {
    const tracker = getRolloverTracker(res.id);
    alerts.push(
      h("div", {
        className: "alert-banner amber",
        textContent: tracker?.exhausted
          ? "⚠ 等待新周期行情超时：已完成有限次退避重试，新周期尚无可用溢价数据；请手动点击「刷新行情」。"
          : "ℹ 新周期时间与参数已确认，当前尚未收到可用溢价行情（不沿用上期溢价、不把空数组当 0），系统正在有限退避重试。",
      })
    );
  }
  if (
    res.isPremiumStale &&
    pred.statusCode !== "settled" &&
    pred.statusCode !== "expired" &&
    pred.statusCode !== "period_syncing" &&
    pred.statusCode !== "awaiting_period_data"
  ) {
    const lagSecText = Number.isFinite(res.premiumLagMs) ? `${(res.premiumLagMs / 1000).toFixed(1)}s` : "未知";
    alerts.push(
      h("div", {
        className: "alert-banner orange",
        textContent: res.pNowSource === "stale_last_close"
          ? `⚠ 溢价滞后：最新已收盘溢价距今 ${lagSecText}，当前沿用上次收盘溢价，已排除出确定性汇总。`
          : `⚠ 溢价滞后：实时溢价时间戳距今 ${lagSecText}，已排除出确定性汇总。`,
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
    const hlRateRange = fmtRateRangeOutward(pred.fPred, pred.fPredRange, 5);
    const hlCapRange = formatCriticalRangeDisplay(pred.pCapRange, isNearSettlement(res, pred));
    const hlFlrRange = formatCriticalRangeDisplay(pred.pFloorRange, isNearSettlement(res, pred));
    alerts.push(
      h("div", {
        className: "alert-banner amber",
        textContent: `ℹ Hyperliquid 死区多解：基准费率 +0.00125%/h 对应 P_bar_past ∈ [-0.04%, +0.06%]。预测费率${hlRateRange ? `范围 ${hlRateRange}` : ` ${fmtPct(pred.fPred, 5)}（显示精度内重合）`}，正满临界范围 ${hlCapRange || "—"}，负满临界范围 ${hlFlrRange || "—"}。`,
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
    const tracker = getRolloverTracker(res.id);
    alerts.push(
      h("div", {
        className: "alert-banner cyan",
        textContent: `✓ 上一期已确认结算（实际结算费率 ${fmtPct(pred.fPred, 6)}，结算时间 ${fmtTimeStamp(res.settledFundingTime || res.tEndMs)}）。该历史记录已移出当前周期预测汇总，${tracker?.exhausted ? "下一周期数据暂不可用（正在低频重试）。" : "正在自动切换至下一周期。"}`,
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
      n.includes("next_period") ||
      (res.isPremiumStale && (n.includes("溢价滞后") || n.includes("溢价数据滞后")))
    ) {
      continue;
    }
    alerts.push(h("div", { className: "alert-banner amber", textContent: `ℹ ${n}` }));
  }

  const isSyncing = pred.statusCode === "period_syncing";
  const weightLabel = isSyncing
    ? "周期参数校验"
    : res.weightMode === "equal"
      ? res.isHyperliquid
        ? "5s 等权 SMA (M=720)"
        : "1m 等权近似 SMA（官方 5s）"
      : "1m 线性时间递增加权 TWAP (w_i = i)";

  const chartCard = h("div", { className: "chart-card" }, [
    h("div", { className: "card-head" }, [
      h("h3", {
        textContent: isSyncing
          ? "周期参数同步中，暂缓绘制走势"
          : res.isHyperliquid
            ? "本小时反推均值区间 vs 实时溢价（5s 等权 SMA）"
            : `本周期溢价走势与满费率平均临界线（${res.weightMode === "equal" ? "等权" : "线性加权"}）`,
      }),
      isSyncing
        ? null
        : h("button", {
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

  const nearSettle = isNearSettlement(res, pred);
  const capDigits = resolveSharedCriticalDigits(pred.pCap, pred.pCapRange, nearSettle);
  const floorDigits = resolveSharedCriticalDigits(pred.pFloor, pred.pFloorRange, nearSettle);
  const rateDigits = res.isHyperliquid ? 5 : 4;
  const scenarioDigits = pred.isSimulated
    ? Math.max(getScenarioDisplayDigits(pred.usedRemaining, state.assumedRemainingRaw, nearSettle ? 6 : 4), capDigits, floorDigits)
    : Math.max(nearSettle ? 6 : 4, capDigits, floorDigits);

  const svgHolder = h("div");
  svgHolder.innerHTML = isSyncing
    ? `<div class="dim" style="padding:28px 12px;text-align:center;">正在校验新周期窗口与周期参数，同步完成后恢复图表与临界线。</div>`
    : renderPremiumSvg({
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
        nearSettlement: nearSettle,
        criticalDigits: Math.max(capDigits, floorDigits),
        uid: `${res.id}-${res.contract}`,
      });
  chartCard.appendChild(svgHolder);

  const sampleText = isSyncing
    ? "同步中"
    : twap.sampleCountIsEstimated
      ? `${pred.M} / ~${pred.k}（按时间估算，非真实采集）`
      : `${pred.M} / 实采 ${twap.observedCount ?? pred.k}${twap.filledCount > 0 ? ` + 填 ${twap.filledCount}` : ""}${twap.missingCount > 0 ? ` · 缺 ${twap.missingCount}` : ""}`;

  const coverageText = isSyncing
    ? "同步中"
    : twap.sampleCountIsEstimated
      ? "实时快照反推（无历史条数）"
      : Number.isFinite(twap.coverageRatio)
        ? `${(twap.coverageRatio * 100).toFixed(1)}%（预期 ${twap.expectedPastCount ?? pred.k} 根已收盘）`
        : "—";

  const capDisp = formatCriticalDisplay(pred.pCap, "cap", pred.pCapBoundOp, nearSettle, capDigits);
  const floorDisp = formatCriticalDisplay(pred.pFloor, "floor", pred.pFloorBoundOp, nearSettle, floorDigits);
  const capParamLabel = pred.pCapBoundOp === "<="
    ? "正满临界 P_cap（保守上限）"
    : pred.pCapBoundOp === ">="
      ? "正满临界 P_cap（保守下限）"
      : "正满临界 P_cap（保守向上）";
  const floorParamLabel = pred.pFloorBoundOp === ">="
    ? "负满临界 P_floor（保守下限）"
    : pred.pFloorBoundOp === "<="
      ? "负满临界 P_floor（保守上限）"
      : "负满临界 P_floor（保守向下）";
  const quoteUpdateText = Number.isFinite(res.quoteUpdatedAtMs)
    ? `${fmtTimeStamp(res.quoteUpdatedAtMs)}${Number.isFinite(res.quoteLagMs) ? `（滞后 ${(res.quoteLagMs / 1000).toFixed(1)}s）` : ""}`
    : "接口未提供";
  const pNowSourceLabels = {
    live_provisional: "当期暂定/实时溢价",
    latest_confirmed: "最新已收盘溢价",
    stale_last_close: "沿用上次收盘溢价",
    mark_index_proxy: "Mark-Index 实时代理",
    unavailable: "不可用",
  };
  const tsKindLabels = {
    response_return_time: "接口返回时间",
    sample_generated_time: "采样生成时间",
    bar_close: "K线收盘时间",
    bar_open: "K线开盘时间",
    snapshot_no_ts: "无独立采样时间",
  };
  const pNowSrcLabel = pNowSourceLabels[res.pNowSource] || "—";
  const tsKindNote = res.premiumTimestampKind ? `，${tsKindLabels[res.premiumTimestampKind] || res.premiumTimestampKind}` : "";
  const premiumUpdateText = isSyncing
    ? "同步中"
    : Number.isFinite(res.premiumUpdatedAtMs)
      ? `${fmtTimeStamp(res.premiumUpdatedAtMs)}（${pNowSrcLabel}${tsKindNote}${Number.isFinite(res.premiumLagMs) ? `，滞后 ${(res.premiumLagMs / 1000).toFixed(1)}s` : ""}）`
      : Number.isFinite(res.premiumBarStartTs)
        ? `当根开盘 ${fmtTimeStamp(res.premiumBarStartTs)}（${pNowSrcLabel}，无精确更新时间）`
        : res.pNowSource === "live_provisional" || res.pNowSource === "mark_index_proxy"
          ? `${pNowSrcLabel}（无精确更新时间）`
          : pNowSrcLabel;
  const latestClosedText = isSyncing
    ? "—"
    : Number.isFinite(res.latestClosedAtMs)
      ? `${fmtTimeStamp(res.latestClosedAtMs)}${twap.sampleTimeKind === "sample_ts" ? "（采样时刻）" : "（收盘时刻）"}`
      : fmtTimeStamp(twap.latestSampleTs);
  const drawerRateText = pred.fPred === null
    ? "—"
    : pred.fPredBoundOp
      ? formatOneSidedBoundPct(pred.fPred, pred.fPredBoundOp, rateDigits)
      : formatRateWithLimitGuard(pred.fPred, res.fMin, res.fMax, rateDigits, pred.limitHitSide);
  const paramItems = [
    ["总样本 M / 采样情况", sampleText],
    ["数据覆盖率", coverageText],
    ["W_rem / W_tot", isSyncing ? "—" : `${fmtNum(pred.wRem, 0)} / ${fmtNum(pred.wTot, 0)} (${pred.wRemPct.toFixed(1)}%)`],
    ["已过缺失权重 W_missing", isSyncing ? "—" : fmtNum(pred.wMissing || 0, 0)],
    ["累计加权和 S_past", Number.isFinite(pred.sPast) ? pred.sPast.toFixed(6) : "—"],
    [
      "已累计均值 P_bar_past",
      pred.pBarPastBoundOp
        ? formatOneSidedBoundPct(pred.pBarPast, pred.pBarPastBoundOp, nearSettle ? 6 : 4)
        : res.flags?.hlDeadzone
          ? `${fmtPct(pred.pBarPast, 4)} (区间 [-0.04%, +0.06%])`
          : fmtPct(pred.pBarPast, nearSettle ? 6 : 4),
    ],
    ["基准利率 I_8h", fmtPct(res.interest8h, 4)],
    ["钳位带宽 d", fmtPct(CLAMP_BAND, 4, false)],
    ["正满均值线 P_bar_upper*", fmtPct(pred.pBarUpper, 4)],
    ["负满均值线 P_bar_lower*", fmtPct(pred.pBarLower, 4)],
    [capParamLabel, capDisp ? capDisp.text : "—"],
    [floorParamLabel, floorDisp ? floorDisp.text : "—"],
    [pred.isSimulated ? "推演假设剩余溢价" : "实时剩余假设 P_now", pred.isSimulated ? formatScenarioPct(pred.usedRemaining, state.assumedRemainingRaw, scenarioDigits) : fmtPct(pred.usedRemaining, nearSettle ? 6 : 4)],
    ["距当前溢价 (正/负)", `${fmtPct(pred.deltaToCap, scenarioDigits)} / ${fmtPct(pred.deltaToFloor, scenarioDigits)}`],
    ...(pred.isSimulated
      ? [["距假设溢价 (正/负)", `${fmtPct(pred.deltaToCapFromAssumed, scenarioDigits)} / ${fmtPct(pred.deltaToFloorFromAssumed, scenarioDigits)}`]]
      : []),
    ["预测结算均值 P_bar_pred", fmtPct(pred.pBarPred, scenarioDigits)],
    [pred.isSettled ? "实际结算费率" : pred.isSimulated ? "推演结算费率" : "预测结算费率", drawerRateText],
    ["当前使用上限 / 下限", `${fmtPct(res.fMax, 3)} / ${fmtPct(res.fMin, 3)}`],
    ["报价更新时间 / 滞后", quoteUpdateText],
    ["溢价更新时间 / 来源 / 滞后", premiumUpdateText],
    ["最新已收盘时间", latestClosedText],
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
      h("span", { className: "dim mono", textContent: isSyncing ? "N=同步中" : `N=${res.intervalHours}h` }),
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

function buildThreshLine({ side, label, value, boundOp, range, deltaLive, deltaAssumed, isSimulated, scenarioDigits = 4, nearSettlement, role }) {
  const colorClass = side === "cap" ? "pos" : "neg";
  if (!Number.isFinite(value)) {
    return h("div", { className: "thresh-line dim" }, [`${label} —`]);
  }
  const classes = ["thresh-line"];
  if (role === "primary") classes.push("is-primary", side === "cap" ? "cap-side" : "floor-side", colorClass);
  else if (role === "secondary") classes.push("is-secondary");
  else classes.push(colorClass);

  const sharedDigits = resolveSharedCriticalDigits(value, range, nearSettlement);
  const disp = formatCriticalDisplay(value, side, boundOp, nearSettlement, sharedDigits);
  const diffDigits = isSimulated
    ? Math.max(sharedDigits, scenarioDigits, nearSettlement ? 6 : 4)
    : Math.max(sharedDigits, nearSettlement ? 6 : 4);
  const children = [];
  if (role === "primary") {
    children.push(h("span", { className: "thresh-near-tag", textContent: "近" }));
  }
  children.push(h("span", { className: "thresh-val", textContent: `${label} ${disp.text}` }));

  const rangeText = formatCriticalRangeDisplay(range, nearSettlement, sharedDigits);
  let titleText = disp.fullTitle;
  if (rangeText) {
    children.push(h("span", { className: "thresh-diff", textContent: `区间 ${rangeText}` }));
  } else if (isSimulated && Number.isFinite(deltaAssumed)) {
    const liveNote = Number.isFinite(deltaLive) ? ` · 距今差 ${fmtPct(deltaLive, diffDigits)}` : "";
    children.push(h("span", { className: "thresh-diff", textContent: `(距假设差 ${fmtPct(deltaAssumed, diffDigits)})` }));
    titleText += ` | 距假设差 ${fmtPct(deltaAssumed, Math.max(6, diffDigits))}${liveNote}`;
  } else if (Number.isFinite(deltaLive)) {
    children.push(h("span", { className: "thresh-diff", textContent: `(差 ${fmtPct(deltaLive, diffDigits)})` }));
    titleText += ` | 距当前差 ${fmtPct(deltaLive, Math.max(6, diffDigits))}`;
  }
  return h("div", { className: classes.join(" "), title: titleText }, children);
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

function buildFetchOptions(id, sym, tracker = null, explicitPrevFt = null) {
  const trustedSnap = getTrustedPeriod(id, sym);
  const currentRes = state.results.get(id);
  const offsetMs = Number.isFinite(currentRes?.clockOffsetMs)
    ? currentRes.clockOffsetMs
    : Number.isFinite(trustedSnap?.clockOffsetMs)
      ? trustedSnap.clockOffsetMs
      : 0;
  const effNow = Date.now() + offsetMs;
  const prevFt = Number.isFinite(explicitPrevFt)
    ? explicitPrevFt
    : tracker && Number.isFinite(tracker.previousFundingTime)
      ? tracker.previousFundingTime
      : trustedSnap && effNow >= trustedSnap.tEndMs
        ? trustedSnap.tEndMs
        : null;
  const needsInvalidation = Boolean(
    (tracker && !tracker.stopAutoRetry) ||
    (trustedSnap && effNow >= trustedSnap.tEndMs)
  );
  const fetchOptions = {
    verifyColdStart: !trustedSnap || Boolean(tracker?.isPeriodSyncOnly) || Boolean(tracker?.reason === "period_unverified"),
  };
  if (Number.isFinite(prevFt)) {
    fetchOptions.previousFundingTime = prevFt;
  }
  return { fetchOptions, needsInvalidation };
}

async function retryExchange(id, { invalidateCache = false, isRollover = false, previousFundingTime = null } = {}) {
  if (!state.symbol || state.retrying.has(id) || state.inFlightExchanges.has(id)) return;
  const sym = state.symbol;
  const seq = state.requestSeq;
  const exSeq = nextExchangeSeq(id);
  const tracker = isRollover ? state.rolloverTrackers.get(id) : getRolloverTracker(id);
  const { fetchOptions, needsInvalidation } = buildFetchOptions(id, sym, tracker, previousFundingTime);
  if (invalidateCache || needsInvalidation) invalidateExchangeCache(id);
  state.retrying.add(id);
  state.inFlightExchanges.add(id);
  if (tracker && tracker.symbol === sym && !tracker.completed) {
    tracker.inFlight = true;
  }
  replaceExchangeRow(id);
  try {
    const res = await fetchExchange(id, sym, fetchOptions);
    if (seq !== state.requestSeq || sym !== state.symbol || state.exchangeSeq.get(id) !== exSeq) {
      return;
    }
    recordExchangeResult(id, res, sym);
    state.lastUpdatedAt = Date.now();
  } catch (err) {
    if (seq !== state.requestSeq || sym !== state.symbol || state.exchangeSeq.get(id) !== exSeq) {
      return;
    }
    const meta = EXCHANGE_ORDER.find((m) => m.id === id);
    const errRes = {
      id,
      name: meta?.name || id,
      tier: meta?.tier || 3,
      tierLabel: meta?.tierLabel || "",
      status: "error",
      error: err?.message ? String(err.message) : "请求失败",
    };
    recordExchangeResult(id, errRes, sym);
    state.lastUpdatedAt = Date.now();
  } finally {
    if (seq === state.requestSeq && sym === state.symbol && state.exchangeSeq.get(id) === exSeq) {
      state.retrying.delete(id);
      state.inFlightExchanges.delete(id);
      const activeTracker = state.rolloverTrackers.get(id);
      if (activeTracker && activeTracker.symbol === sym) {
        activeTracker.inFlight = false;
      }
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
    const isRetrying = state.retrying.has(meta.id) || state.inFlightExchanges.has(meta.id);
    const tracker = getRolloverTracker(meta.id);
    const errChildren = [
      h("div", { className: "err-msg", textContent: res.error || "接口异常" }),
    ];
    if (tracker) {
      const retryContextLabel = tracker.isPeriodSyncOnly
        ? "周期参数校验重试中（按退避策略自动恢复，也可手动重试）"
        : tracker.reason === "partial_period_data"
          ? "部分新周期行情暂缺重试中（按退避策略自动恢复，也可手动重试）"
          : tracker.isAwaitingDataOnly
            ? "等待新周期行情重试中（按退避策略自动恢复，也可手动重试）"
            : "跨周期切换重试中（按退避策略自动恢复，也可手动重试）";
      errChildren.push(
        h("div", {
          className: "err-hint",
          textContent: tracker.exhausted
            ? "下一周期数据暂不可用（已多次重试，正低频自动恢复，可手动点击重试）"
            : retryContextLabel,
        })
      );
      if (tracker.lastSettled && Number.isFinite(tracker.lastSettled.fundingRate)) {
        errChildren.push(
          h("div", {
            className: "err-hint",
            textContent: `上期实际结算历史：${fmtPct(tracker.lastSettled.fundingRate, 6)}（结算时间 ${fmtTimeStamp(tracker.lastSettled.fundingTime)}，不计入本期汇总）`,
          })
        );
      }
    }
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
            h("span", { className: "venue-contract", textContent: tracker?.exhausted ? "下一周期数据暂不可用" : "拉取异常（不阻塞其余平台）" }),
          ]),
        ]),
        h("td", { colSpan: 4 }, errChildren),
        h("td", {}, [
          h("span", {
            className: tracker?.exhausted ? "badge badge-flag-orange" : "badge badge-err",
            textContent: tracker?.exhausted ? "下一周期数据暂不可用" : "请求失败",
          }),
        ]),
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
              retryExchange(meta.id, { invalidateCache: Boolean(tracker), isRollover: Boolean(tracker) });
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
  const distCapRef = pred.isSimulated ? pred.deltaToCapFromAssumed : pred.deltaToCap;
  const distFloorRef = pred.isSimulated ? pred.deltaToFloorFromAssumed : pred.deltaToFloor;
  if (!pred.isLocked && pred.statusCode !== "insufficient" && pred.statusCode !== "expired" && pred.statusCode !== "period_syncing" && pred.statusCode !== "awaiting_period_data") {
    const hasCapDist = Number.isFinite(distCapRef);
    const hasFloorDist = Number.isFinite(distFloorRef);
    if (hasCapDist && hasFloorDist) {
      const distCap = Math.abs(distCapRef);
      const distFloor = Math.abs(distFloorRef);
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

  const nearSettle = isNearSettlement(res, pred);
  const scenarioDigits = pred.isSimulated
    ? getScenarioDisplayDigits(pred.usedRemaining, state.assumedRemainingRaw, nearSettle ? 6 : 2)
    : nearSettle ? 6 : 4;
  const hideThresholds =
    pred.statusCode === "expired" ||
    pred.statusCode === "insufficient" ||
    pred.statusCode === "period_syncing" ||
    pred.statusCode === "awaiting_period_data";
  const capLine =
    pred.isSettled
      ? h("div", { className: "thresh-line dim", textContent: "正满: 已结算" })
      : pred.statusCode === "awaiting_settlement"
        ? h("div", { className: "thresh-line dim", textContent: "正满: 待结算" })
        : hideThresholds
          ? h("div", { className: "thresh-line dim", textContent: "正满: —" })
          : buildThreshLine({
              side: "cap",
              label: "正",
              value: pred.pCap,
              boundOp: pred.pCapBoundOp,
              range: pred.pCapRange,
              deltaLive: pred.deltaToCap,
              deltaAssumed: pred.deltaToCapFromAssumed,
              isSimulated: pred.isSimulated,
              scenarioDigits,
              nearSettlement: nearSettle,
              role: capRole,
            });
  const floorLine =
    pred.isSettled
      ? h("div", { className: "thresh-line dim", textContent: "负满: 已结算" })
      : pred.statusCode === "awaiting_settlement"
        ? h("div", { className: "thresh-line dim", textContent: "负满: 待结算" })
        : hideThresholds
          ? h("div", { className: "thresh-line dim", textContent: "负满: —" })
          : buildThreshLine({
              side: "floor",
              label: "负",
              value: pred.pFloor,
              boundOp: pred.pFloorBoundOp,
              range: pred.pFloorRange,
              deltaLive: pred.deltaToFloor,
              deltaAssumed: pred.deltaToFloorFromAssumed,
              isSimulated: pred.isSimulated,
              scenarioDigits,
              nearSettlement: nearSettle,
              role: floorRole,
            });

  const rateDigits = res.isHyperliquid ? 5 : 4;
  const predPrefix = pred.isSettled
    ? "实结 "
    : pred.statusCode === "expired"
      ? "过期 "
      : pred.statusCode === "period_syncing"
        ? "同步中 "
        : pred.statusCode === "awaiting_period_data"
          ? "待行情 "
          : res.flags?.okxNextPeriod
            ? (pred.isSimulated ? "下下节点推演 " : "下下节点 ")
            : (pred.isSimulated ? "推演 " : "预测 ");

  const predDisplay =
    pred.fPred === null
      ? `${predPrefix}—`
      : pred.fPredBoundOp
        ? `${predPrefix}${formatOneSidedBoundPct(pred.fPred, pred.fPredBoundOp, rateDigits)}`
        : `${predPrefix}${formatRateWithLimitGuard(pred.fPred, res.fMin, res.fMax, rateDigits, pred.limitHitSide)}`;

  const rateColChildren = [
    h("div", {
      className: `cell-primary ${rateClass(pred.fPred)}`,
      textContent: predDisplay,
    }),
  ];
  const predRangeText = res.isHyperliquid
    ? fmtRateRangeOutward(pred.fPred, pred.fPredRange, rateDigits)
    : fmtPctRange(pred.fPredRange, rateDigits);
  if (predRangeText) {
    rateColChildren.push(
      h("div", {
        className: "cell-note",
        textContent: `范围 ${predRangeText}`,
      })
    );
  }
  if (res.flags?.okxNextPeriod && res.lockedPeriod) {
    rateColChildren.push(
      h("div", {
        className: "cell-sub",
        textContent: `已锁定节点 ${fmtPct(res.lockedPeriod.fundingRate, rateDigits)}`,
        title: res.lockedPeriod.note,
      })
    );
  } else {
    rateColChildren.push(
      h("div", {
        className: "cell-sub",
        textContent: `盘中 ${fmtPct(res.displayFundingRate, rateDigits)}`,
        title: res.displayFundingNote || "",
      })
    );
  }
  if (res.previousSettled && Number.isFinite(res.previousSettled.fundingRate) && !pred.isSettled) {
    rateColChildren.push(
      h("div", {
        className: "cell-sub",
        textContent: `上期实结 ${fmtPct(res.previousSettled.fundingRate, rateDigits)}`,
        title: "上一周期实际结算历史，不计入本期预测汇总",
      })
    );
  }
  if (pred.isSimulated && pred.statusCode !== "period_syncing" && pred.statusCode !== "awaiting_period_data") {
    rateColChildren.push(
      h("div", {
        className: "cell-note",
        textContent: `按假设 ${formatScenarioPct(pred.usedRemaining, state.assumedRemainingRaw, nearSettle ? 6 : 2)}`,
      })
    );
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
          pred.statusCode === "period_syncing"
            ? "同步中 · —"
            : `${res.intervalHours}h · `,
          pred.statusCode === "period_syncing"
            ? null
            : h("span", {
                className: "countdown-cell",
                dataset: {
                  exchangeId: meta.id,
                  endMs: String(res.tEndMs),
                  offsetMs: String(res.clockOffsetMs || 0),
                },
                textContent: fmtCountdown(res.tEndMs, getEffectiveNowMs(res)),
              }),
        ]),
        pred.statusCode === "period_syncing"
          ? h("div", { className: "cell-sub dim", textContent: "周期参数校验中，暂缓显示采样进度" })
          : buildDualProgress(res, pred),
      ]),
      h("td", { className: "num" }, [
        h("div", { className: "cell-primary pos", textContent: fmtPct(res.fMax, 3) }),
        h("div", { className: "cell-sub neg", textContent: fmtPct(res.fMin, 3) }),
      ]),
      h("td", { className: "num" }, [
        h("div", {
          className: `cell-primary ${pred.statusCode === "period_syncing" || pred.statusCode === "awaiting_period_data" ? "dim" : rateClass(res.pNow)}`,
          textContent: pred.statusCode === "period_syncing" || pred.statusCode === "awaiting_period_data"
            ? "今 —"
            : `今 ${fmtPct(res.pNow, 4)}`,
          title: res.isPremiumStale && res.pNowSource === "stale_last_close"
            ? `沿用上次收盘溢价${Number.isFinite(res.premiumLagMs) ? `（滞后 ${(res.premiumLagMs / 1000).toFixed(1)}s）` : ""}`
            : "",
        }),
        h("div", {
          className: `cell-sub ${pred.statusCode === "period_syncing" || pred.statusCode === "awaiting_period_data" ? "dim" : rateClass(pred.pBarPast)}`,
          textContent: pred.statusCode === "period_syncing" || pred.statusCode === "awaiting_period_data"
            ? "均 —"
            : pred.pBarPastBoundOp
              ? `均 ${formatOneSidedBoundPct(pred.pBarPast, pred.pBarPastBoundOp, nearSettle ? 6 : 4)}`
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
  state.inFlightExchanges.clear();
  if (changed) {
    state.expanded.clear();
    state.rolloverTrackers.clear();
    state.lastSettledByExchange.clear();
  }
  if (invalidateCaches) {
    invalidateExchangeCache();
  }
  if (!silent) {
    state.results.clear();
    renderTable();
  }
  setLoadingUi(true);
  updateKpis();

  const jobs = EXCHANGE_ORDER.map((meta) => {
    const exSeq = nextExchangeSeq(meta.id);
    // Keep rolloverTracker.inFlight synced with runSearch so tickCountdowns never fires a competing retry.
    const activeTracker = getRolloverTracker(meta.id);
    const { fetchOptions, needsInvalidation } = buildFetchOptions(meta.id, base, activeTracker);
    if (activeTracker && !activeTracker.stopAutoRetry) {
      activeTracker.inFlight = true;
    }
    if (!invalidateCaches && needsInvalidation) {
      invalidateExchangeCache(meta.id);
    }
    state.inFlightExchanges.add(meta.id);
    if (silent && activeTracker && !activeTracker.stopAutoRetry) {
      replaceExchangeRow(meta.id);
    }
    return fetchExchange(meta.id, base, fetchOptions)
      .then((res) => {
        if (seq !== state.requestSeq || base !== state.symbol || state.exchangeSeq.get(meta.id) !== exSeq) return;
        state.inFlightExchanges.delete(meta.id);
        const tr = state.rolloverTrackers.get(meta.id);
        if (tr && tr.symbol === base) {
          tr.inFlight = false;
        }
        recordExchangeResult(meta.id, res, base);
        state.lastUpdatedAt = Date.now();
        renderTable();
      })
      .finally(() => {
        if (seq === state.requestSeq && base === state.symbol && state.exchangeSeq.get(meta.id) === exSeq) {
          const wasInFlight = state.inFlightExchanges.delete(meta.id);
          const tr = state.rolloverTrackers.get(meta.id);
          if (tr && tr.symbol === base) {
            tr.inFlight = false;
          }
          if (wasInFlight) {
            replaceExchangeRow(meta.id);
            updateKpis();
          }
        }
      });
  });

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
  const rolloverIds = [];
  for (const meta of EXCHANGE_ORDER) {
    const res = state.results.get(meta.id);
    let tracker = getRolloverTracker(meta.id);
    let needsRender = false;

    if (res && res.status === "ok" && !res.periodSyncing && !isPermanentExitResult(res) && Number.isFinite(res.tEndMs)) {
      const effNow = nowLocal + (Number.isFinite(res.clockOffsetMs) ? res.clockOffsetMs : 0);
      if (effNow >= res.tEndMs) {
        const inSettlementGrace = isInSettlementGrace(res, effNow);
        if (!res.isSettled && !inSettlementGrace && !res.isExpired) {
          res.isExpired = true;
          needsRender = true;
        }
        // Track rollover independently even when previous period is settled or auto-refresh is OFF.
        if (state.symbol) {
          tracker = ensureRolloverTracker(meta.id, res, nowLocal);
        }
      }
    }

    if (
      tracker &&
      !tracker.stopAutoRetry &&
      state.symbol &&
      !state.retrying.has(meta.id) &&
      !state.inFlightExchanges.has(meta.id) &&
      !tracker.inFlight
    ) {
      if (nowLocal >= tracker.nextRetryMs) {
        const attemptIdx = tracker.attempts;
        tracker.lastAttemptMs = nowLocal;
        tracker.attempts += 1;
        if (tracker.attempts >= ROLLOVER_RETRY_DELAYS_MS.length) {
          // Defer setting tracker.exhausted until this attempt resolves without rolling over.
          tracker.nextRetryMs = nowLocal + ROLLOVER_LOW_FREQ_RETRY_MS;
        } else {
          const nextDelay = ROLLOVER_RETRY_DELAYS_MS[attemptIdx + 1] ?? ROLLOVER_LOW_FREQ_RETRY_MS;
          tracker.nextRetryMs = nowLocal + nextDelay;
          if (res) res.expiryRetryExhausted = false;
        }
        rolloverIds.push({ id: meta.id, previousFundingTime: tracker.previousFundingTime });
      }
    }

    if (needsRender) {
      replaceExchangeRow(meta.id);
      updateKpis();
    }
  }

  // Auto-invalidate cache and fetch next cycle even when 30s auto-refresh is OFF.
  for (const item of rolloverIds) {
    retryExchange(item.id, {
      invalidateCache: true,
      isRollover: true,
      previousFundingTime: item.previousFundingTime,
    });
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
    const raw = String(pct);
    el.scenarioInput.value = raw;
    state.assumedRemaining = pct / 100;
    state.assumedRemainingRaw = raw;
    updateScenarioUi();
    renderTable();
  });

  el.scenarioInput.addEventListener("input", () => {
    const raw = el.scenarioInput.value.trim();
    if (raw === "") {
      state.assumedRemaining = null;
      state.assumedRemainingRaw = null;
      el.scenarioSlider.value = "0";
    } else {
      const pct = Number(raw);
      if (Number.isFinite(pct)) {
        state.assumedRemaining = pct / 100;
        state.assumedRemainingRaw = raw;
        el.scenarioSlider.value = String(Math.max(-10, Math.min(10, pct)));
      }
    }
    updateScenarioUi();
    renderTable();
  });

  el.scenarioReset.addEventListener("click", () => {
    state.assumedRemaining = null;
    state.assumedRemainingRaw = null;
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
