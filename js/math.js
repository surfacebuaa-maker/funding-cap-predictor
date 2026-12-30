// Pure ES module: funding-cap math core (zero DOM/network dependencies).
// Tested directly against Python reference via JavaScriptCore (jsc -m) / Node.

export const CLAMP_BAND = 0.0005;
export const DEFAULT_INTEREST_8H = 0.0001;

export const HL_INTERVAL_HOURS = 1;
export const HL_CAP = 0.005;
export const HL_FLOOR = -0.005;
export const HL_INTEREST_8H = 0.0001;
export const HL_BASE_1H = 0.0000125;
export const HL_SAMPLES = 720;
export const HL_SAMPLE_SEC = 5;
export const HL_DEADZONE_EPS = 1e-9;
export const HL_CAP_TOL = 1e-12;
export const HL_CAP_EPS = HL_CAP - HL_CAP_TOL;
export const HL_CAP_PBAR = 0.0405;
export const HL_DEADZONE_PBAR_LOW = HL_INTEREST_8H - CLAMP_BAND; // -0.0004 (-0.04%)
export const HL_DEADZONE_PBAR_HIGH = HL_INTEREST_8H + CLAMP_BAND; // +0.0006 (+0.06%)

export const DEFAULT_MAX_INTERIOR_GAP = 5;
export const DEFAULT_MAX_FILL_RATIO = 0.1;
export const DEFAULT_MIN_COVERAGE_RATIO = 0.8;
export const DEFAULT_MAX_TRAILING_MISSING = 2;
export const DEFAULT_CLOSE_GRACE_MS = 5000;
export const PERIOD_ALIGN_TOLERANCE_MS = 60000;
export const DEFAULT_SETTLEMENT_GRACE_MS = 60000;
export const MAX_VALID_EPOCH_MS = 4102444800000; // 2100-01-01T00:00:00Z
export const PREMIUM_STALE_MS = 65000;
export const SEVERE_PREMIUM_STALE_MS = 180000;

export const STATUS_LABELS = {
  normal: "正常",
  approaching_pos: "逼近正满",
  approaching_neg: "逼近负满",
  cap_pos_pred: "按当前溢价预计正满",
  cap_neg_pred: "按当前溢价预计负满",
  cap_pos_pred_sim: "按假设溢价预计正满",
  cap_neg_pred_sim: "按假设溢价预计负满",
  cap_pos_zero_rem: "剩余溢价归零仍正满",
  cap_neg_zero_rem: "剩余溢价归零仍负满",
  awaiting_settlement: "采样完成，等待结算",
  awaiting_period_data: "等待新周期行情",
  period_syncing: "周期参数同步中",
  settled: "已结算",
  insufficient: "数据不足",
  expired: "已过期",
};

export function clamp(x, lo, hi) {
  if (x < lo) return lo;
  if (x > hi) return hi;
  return x;
}

/**
 * Strictly parse a numeric value without coercing null, undefined, "", or booleans to 0.
 */
export function parseStrictFinite(v) {
  if (v === null || v === undefined || typeof v === "boolean") return NaN;
  if (typeof v === "string" && v.trim() === "") return NaN;
  const n = Number(v);
  return Number.isFinite(n) ? n : NaN;
}

export function isStrictFinite(v) {
  return typeof v === "number" && Number.isFinite(v);
}

export function isValidEpochMs(ms) {
  return isStrictFinite(ms) && ms > 1e12 && ms < MAX_VALID_EPOCH_MS;
}

export function isReliableIntervalSource(src) {
  const s = String(src || "").trim();
  return Boolean(s) && !s.startsWith("fallback_") && s !== "missing" && s !== "unknown";
}

/**
 * Per-exchange weighting policy.
 * Binance & Aster: 1h = equal-weight SMA, >1h = linear time-weighted (w_i = i).
 * Hyperliquid: always 1h 5s equal-weight SMA.
 * Bybit, OKX, Gate, Bitget: linear time-weighted (w_i = i) for all intervals.
 */
export function getWeightMode(exchangeId, intervalHours) {
  const id = String(exchangeId || "").toLowerCase();
  if (id === "hyperliquid") return "equal";
  if ((id === "binance" || id === "aster") && isStrictFinite(intervalHours) && intervalHours <= 1 + 1e-9) {
    return "equal";
  }
  return "linear";
}

export function computeWeightTotals(M, weightMode = "linear") {
  const count = Math.max(1, Math.round(M));
  if (weightMode === "equal") {
    return count;
  }
  return (count * (count + 1)) / 2;
}

export function weightOfSlot(index1Based, weightMode = "linear") {
  return weightMode === "equal" ? 1 : index1Based;
}

/**
 * Compute funding rate from period-average premium P_bar.
 * F(P_bar) = clamp((P_bar + clamp(I_8h - P_bar, -d, +d)) * (N / 8), F_min, F_max)
 */
export function computeFundingFromPbar(
  pBar,
  intervalHours,
  interest8h = DEFAULT_INTEREST_8H,
  fMin = -0.02,
  fMax = 0.02,
  band = CLAMP_BAND
) {
  if (
    !isStrictFinite(pBar) ||
    !isStrictFinite(intervalHours) ||
    intervalHours <= 0 ||
    !isStrictFinite(interest8h) ||
    !isStrictFinite(fMin) ||
    !isStrictFinite(fMax) ||
    fMin > fMax ||
    !isStrictFinite(band) ||
    band < 0
  ) {
    return null;
  }
  const scale = intervalHours / 8;
  const diff = interest8h - pBar;
  // Inside the deadzone band, return exact I_8h * (N / 8) to avoid pBar + (I - pBar) FP drift.
  const eff = Math.abs(diff) <= band ? interest8h : pBar + clamp(diff, -band, band);
  const raw = eff * scale;
  return clamp(raw, fMin, fMax);
}

/**
 * Determine adaptive display decimals for critical premium percentages.
 * Default 4dp, 6dp when near settlement (unless magnitude is huge), fewer for >=100%/1000%.
 */
export function getCriticalDigits(value, nearSettlement = false) {
  if (!isStrictFinite(value)) return 4;
  const absPct = Math.abs(value * 100);
  if (absPct >= 1000) return 1;
  if (absPct >= 100) return 2;
  if (nearSettlement) return 6;
  return 4;
}

/**
 * Round a decimal premium ratio into percentage points conservatively:
 * - side="cap": ceil (rounded/100 >= value) so entering the displayed value always triggers cap
 * - side="floor": floor (rounded/100 <= value) so entering the displayed value always triggers floor
 * Eliminates -0 while avoiding spurious bumps on exact IEEE-754 multiples.
 */
export function roundCriticalPct(value, side = "cap", digits = 4) {
  if (!isStrictFinite(value)) return null;
  const d = Math.max(0, Math.round(digits));
  const factor = 10 ** d;
  const scaled = value * 100 * factor;
  const eps = 1e-12 * Math.max(1, Math.abs(scaled));
  let roundedScaled = side === "floor"
    ? Math.floor(scaled + eps)
    : Math.ceil(scaled - eps);
  if (side === "floor" && roundedScaled / factor / 100 > value) {
    roundedScaled -= 1;
  } else if (side !== "floor" && roundedScaled / factor / 100 < value) {
    roundedScaled += 1;
  }
  const pct = roundedScaled / factor;
  return Object.is(pct, -0) || pct === 0 ? 0 : pct;
}

/**
 * Round a decimal rate outward into percentage points so displayed intervals always contain the center value.
 */
export function roundBoundPct(value, side = "low", digits = 5) {
  if (!isStrictFinite(value)) return null;
  const d = Math.max(0, Math.round(digits));
  const factor = 10 ** d;
  const scaled = value * 100 * factor;
  const eps = 1e-12 * Math.max(1, Math.abs(scaled));
  let roundedScaled = side === "high"
    ? Math.ceil(scaled - eps)
    : Math.floor(scaled + eps);
  if (side === "high" && roundedScaled / factor / 100 < value) {
    roundedScaled += 1;
  } else if (side !== "high" && roundedScaled / factor / 100 > value) {
    roundedScaled -= 1;
  }
  const pct = roundedScaled / factor;
  return Object.is(pct, -0) || pct === 0 ? 0 : pct;
}

/**
 * Format an already-scaled percentage number without re-multiplying or emitting "-0".
 */
export function formatExactPctNumber(pctNum, digits = 4, signed = true) {
  if (!isStrictFinite(pctNum)) return "—";
  const d = Math.max(0, Math.round(digits));
  const normalized = Object.is(pctNum, -0) || pctNum === 0 ? 0 : pctNum;
  const sign = signed && normalized > 0 ? "+" : "";
  return `${sign}${normalized.toFixed(d)}%`;
}

/**
 * Format a one-sided conservative rate bound outward so the displayed inequality always holds:
 * - ">=": round toward -Infinity (displayed <= real)
 * - "<=": round toward +Infinity (displayed >= real)
 */
export function formatOneSidedBoundPct(value, boundOp = null, digits = 5) {
  if (!isStrictFinite(value)) return "—";
  const d = Math.max(0, Math.round(digits));
  if (boundOp === ">=") {
    const pct = roundBoundPct(value, "low", d);
    return `>= ${formatExactPctNumber(pct, d, true)}`;
  }
  if (boundOp === "<=") {
    const pct = roundBoundPct(value, "high", d);
    return `<= ${formatExactPctNumber(pct, d, true)}`;
  }
  const pct = value * 100;
  const rounded = Number(pct.toFixed(d));
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : pct;
  return formatExactPctNumber(normalized, d, true);
}

/**
 * Unified exact funding-limit detector using only IEEE-754 machine-epsilon tolerance.
 * Never applies a fixed business tolerance like 1e-9.
 * Returns "pos", "neg", or null.
 */
export function getFundingLimitStatus(fPred, fMin, fMax) {
  if (!isStrictFinite(fPred) || !isStrictFinite(fMin) || !isStrictFinite(fMax) || fMin > fMax) {
    return null;
  }
  const posTol = 8 * Number.EPSILON * Math.max(Math.abs(fMax), 0);
  const negTol = 8 * Number.EPSILON * Math.max(Math.abs(fMin), 0);
  if (fPred >= fMax - posTol) return "pos";
  if (fPred <= fMin + negTol) return "neg";
  return null;
}

/**
 * Validate settlement-period window and parameter consistency across rollovers and multi-period sleep.
 */
export function validatePeriodConsistency({
  tStartMs,
  tEndMs,
  intervalHours,
  exchangeNowMs,
  previousFundingTime = null,
  previousIntervalHours = null,
  previousTStartMs = null,
  previousTEndMs = null,
  previousIntervalSource = null,
  latestSettledTimeMs = null,
  latestSettledStatus = null,
  isSettled = false,
  allowSameEnd = false,
  intervalSource = null,
  fMin = null,
  fMax = null,
  interest8h = null,
  requireReliableIntervalSource = false,
  requireActiveWindow = false,
  alignmentToleranceMs = PERIOD_ALIGN_TOLERANCE_MS,
  settlementGraceMs = DEFAULT_SETTLEMENT_GRACE_MS,
} = {}) {
  const tol = isStrictFinite(alignmentToleranceMs) && alignmentToleranceMs >= 0
    ? alignmentToleranceMs
    : PERIOD_ALIGN_TOLERANCE_MS;
  const grace = isStrictFinite(settlementGraceMs) && settlementGraceMs >= 0
    ? settlementGraceMs
    : DEFAULT_SETTLEMENT_GRACE_MS;

  const hasPrev = isStrictFinite(previousFundingTime);
  const periodTimeConfirmed =
    isStrictFinite(tEndMs) && (!hasPrev || (allowSameEnd ? tEndMs >= previousFundingTime - tol : tEndMs > previousFundingTime));

  if (!isStrictFinite(tStartMs) || !isStrictFinite(tEndMs) || !isStrictFinite(intervalHours) || intervalHours <= 0) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "invalid_period_params",
      reason: "周期起止时间或周期长度无效",
    };
  }
  if (!isStrictFinite(exchangeNowMs)) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "invalid_clock",
      reason: "交易所参考时间无效",
    };
  }
  if (fMin !== null && (!isStrictFinite(fMin) || (fMax !== null && (!isStrictFinite(fMax) || fMin > fMax)))) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "invalid_limits",
      reason: "费率上下限参数无效",
    };
  }
  if (fMax !== null && !isStrictFinite(fMax)) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "invalid_limits",
      reason: "费率上限参数无效",
    };
  }
  if (interest8h !== null && !isStrictFinite(interest8h)) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "invalid_interest",
      reason: "基准利率参数无效",
    };
  }

  const spanMs = tEndMs - tStartMs;
  const expectedSpanMs = intervalHours * 3600000;
  if (spanMs <= 0 || Math.abs(spanMs - expectedSpanMs) > tol) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "period_span_mismatch",
      reason: `周期窗口 (${(spanMs / 3600000).toFixed(2)}h) 与周期参数 (${intervalHours}h) 不一致`,
    };
  }

  const src = String(intervalSource || "").trim();
  const sourceUnreliable = !isReliableIntervalSource(src);
  const prevSourceWasReliable =
    previousIntervalSource !== null && isReliableIntervalSource(previousIntervalSource);
  if ((requireReliableIntervalSource || prevSourceWasReliable) && sourceUnreliable) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "unreliable_interval_source",
      reason: prevSourceWasReliable
        ? `结算周期参数来源由 ${previousIntervalSource} 退化为默认回落 (${src || "unknown"})，等待可靠参数同步`
        : `结算周期参数缺失或回落默认值 (${src || "unknown"})，等待可靠参数同步`,
    };
  }

  if (exchangeNowMs < tStartMs - tol) {
    return {
      valid: false,
      periodTimeConfirmed,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "window_in_future",
      reason: "新周期起点晚于当前交易所时间，周期参数可能尚未同步",
    };
  }
  const hasLatestSettled = isStrictFinite(latestSettledTimeMs);
  const settledIsOwnEnd =
    Boolean(isSettled) &&
    hasLatestSettled &&
    exchangeNowMs >= tEndMs &&
    Math.abs(latestSettledTimeMs - tEndMs) <= tol;
  const refPrevEnd = isStrictFinite(previousTEndMs) ? previousTEndMs : hasPrev ? previousFundingTime : null;

  // Reject stale older-period regression against an already-confirmed newer snapshot
  // before window_already_ended can mask it (e.g. isAwaitingDataOnly retries past tEndMs).
  if (refPrevEnd !== null && allowSameEnd && tEndMs < refPrevEnd - tol) {
    return {
      valid: false,
      periodTimeConfirmed: false,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "stale_period_regression",
      reason: "返回了早于已确认周期的旧结算窗口，等待同步",
    };
  }

  // Same-cycle parameter consistency check before window_already_ended can mask it.
  if (refPrevEnd !== null && allowSameEnd && Math.abs(tEndMs - refPrevEnd) <= tol) {
    const ivChanged =
      isStrictFinite(previousIntervalHours) &&
      Math.abs(intervalHours - previousIntervalHours) > 1e-6;
    const startChanged =
      isStrictFinite(previousTStartMs) &&
      Math.abs(tStartMs - previousTStartMs) > tol;
    if (ivChanged || startChanged) {
      return {
        valid: false,
        periodTimeConfirmed: false,
        periodParamsConfirmed: false,
        multiPeriodRecovered: false,
        code: "period_param_changed_same_end",
        reason: "结算时刻未变但周期参数或起点已变化，疑似新周期参数提前到达，等待换期确认",
      };
    }
  }

  if (requireActiveWindow && exchangeNowMs >= tEndMs) {
    return {
      valid: false,
      periodTimeConfirmed: false,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "window_already_ended",
      reason: "返回的新周期已经结束，正在重新定位当前活跃周期",
    };
  }

  // Same-cycle settlement check when settlement timestamp has not advanced.
  if (refPrevEnd !== null && allowSameEnd && Math.abs(tEndMs - refPrevEnd) <= tol) {
    if (hasLatestSettled && !settledIsOwnEnd) {
      const settledAfterStart = latestSettledTimeMs > tStartMs + tol;
      const staleSettledAfterGrace =
        exchangeNowMs - tStartMs > grace &&
        Math.abs(tStartMs - latestSettledTimeMs) > tol;
      if (settledAfterStart || staleSettledAfterGrace) {
        return {
          valid: false,
          periodTimeConfirmed: true,
          periodParamsConfirmed: false,
          multiPeriodRecovered: false,
          code: "latest_settlement_mismatch",
          reason: "最新结算记录与当前周期起点不一致，疑似周期参数滞后",
        };
      }
    }
    return {
      valid: true,
      periodTimeConfirmed: true,
      periodParamsConfirmed: true,
      multiPeriodRecovered: false,
      code: "ok",
      reason: null,
    };
  }

  if (!hasPrev) {
    if (hasLatestSettled && !settledIsOwnEnd) {
      const settledAfterStart = latestSettledTimeMs > tStartMs + tol;
      const staleSettledAfterGrace =
        exchangeNowMs - tStartMs > grace &&
        Math.abs(tStartMs - latestSettledTimeMs) > tol;
      if (settledAfterStart || staleSettledAfterGrace) {
        return {
          valid: false,
          periodTimeConfirmed: true,
          periodParamsConfirmed: false,
          multiPeriodRecovered: false,
          code: "latest_settlement_mismatch",
          reason: "首次校验发现最新结算记录与推导周期起点不一致，疑似周期参数滞后",
        };
      }
    }
    return {
      valid: true,
      periodTimeConfirmed: true,
      periodParamsConfirmed: true,
      multiPeriodRecovered: false,
      code: "ok",
      reason: null,
    };
  }

  if (tEndMs <= previousFundingTime) {
    return {
      valid: false,
      periodTimeConfirmed: false,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "time_not_advanced",
      reason: "新结算时间尚未推进",
    };
  }

  const startDelta = tStartMs - previousFundingTime;

  if (startDelta < -tol) {
    return {
      valid: false,
      periodTimeConfirmed: true,
      periodParamsConfirmed: false,
      multiPeriodRecovered: false,
      code: "period_overlap_conflict",
      reason: `新周期起点早于上期结算时刻 ${Math.round(Math.abs(startDelta) / 60000)} 分钟，疑似周期参数滞后`,
    };
  }

  if (Math.abs(startDelta) <= tol) {
    if (
      hasLatestSettled &&
      latestSettledTimeMs > previousFundingTime + tol &&
      Math.abs(tStartMs - latestSettledTimeMs) > tol
    ) {
      return {
        valid: false,
        periodTimeConfirmed: true,
        periodParamsConfirmed: false,
        multiPeriodRecovered: false,
        code: "latest_settlement_mismatch",
        reason: "最新结算记录晚于当前推导起点，疑似跨周期后周期参数滞后",
      };
    }
    return {
      valid: true,
      periodTimeConfirmed: true,
      periodParamsConfirmed: true,
      multiPeriodRecovered: false,
      code: "ok",
      reason: null,
    };
  }

  // Non-adjacent jump (e.g. browser sleep, background suspension, or outage across multiple periods).
  if (hasLatestSettled) {
    const settledNewerThanStart = latestSettledTimeMs > tStartMs + tol;
    const settledBetweenAndMismatch =
      latestSettledTimeMs > previousFundingTime + tol &&
      Math.abs(tStartMs - latestSettledTimeMs) > tol;
    const staleSettledAfterGrace =
      exchangeNowMs - tStartMs > grace &&
      Math.abs(tStartMs - latestSettledTimeMs) > tol;
    if (settledNewerThanStart || settledBetweenAndMismatch || staleSettledAfterGrace) {
      return {
        valid: false,
        periodTimeConfirmed: true,
        periodParamsConfirmed: false,
        multiPeriodRecovered: false,
        code: "latest_settlement_mismatch",
        reason: "跨周期恢复时推导起点与最新结算记录不一致，等待参数同步",
      };
    }
  } else {
    // Without a settlement record, verify the jump aligns with an integer multiple of intervalHours.
    const rem = startDelta % expectedSpanMs;
    const gridAligned = rem <= tol || expectedSpanMs - rem <= tol;
    if (!gridAligned) {
      return {
        valid: false,
        periodTimeConfirmed: true,
        periodParamsConfirmed: false,
        multiPeriodRecovered: false,
        code: "multi_period_grid_mismatch",
        reason: `跨周期恢复时起点偏移 (${(startDelta / 3600000).toFixed(2)}h) 与周期参数 (${intervalHours}h) 网格不对齐，且缺少结算记录核验`,
      };
    }
    if (latestSettledStatus === "error") {
      return {
        valid: false,
        periodTimeConfirmed: true,
        periodParamsConfirmed: false,
        multiPeriodRecovered: false,
        code: "settlement_history_unavailable",
        reason: "跨周期恢复时历史结算接口失败，无法完成起点核验，等待重试",
      };
    }
  }

  return {
    valid: true,
    periodTimeConfirmed: true,
    periodParamsConfirmed: true,
    multiPeriodRecovered: true,
    code: "ok_multi_period",
    reason: null,
  };
}

/**
 * Compute critical period-average premiums for positive cap and negative floor.
 * Regular case (F_max > I_8h*(N/8) > F_min):
 *   P_bar_upper* = F_max * (8 / N) + d
 *   P_bar_lower* = F_min * (8 / N) - d
 * Handles exact plateau equality and degenerate boundary cases without division by zero.
 */
export function computeCriticalPbars(
  intervalHours,
  interest8h = DEFAULT_INTEREST_8H,
  fMin = -0.02,
  fMax = 0.02,
  band = CLAMP_BAND
) {
  if (
    !isStrictFinite(intervalHours) ||
    intervalHours <= 0 ||
    !isStrictFinite(interest8h) ||
    !isStrictFinite(fMin) ||
    !isStrictFinite(fMax) ||
    fMin > fMax ||
    !isStrictFinite(band) ||
    band < 0
  ) {
    return {
      pBarUpper: null,
      pBarLower: null,
      upperDegenerate: true,
      lowerDegenerate: true,
    };
  }
  const invScale = 8 / intervalHours;
  const baseScaled = interest8h * (intervalHours / 8);
  const eps = 1e-15;

  let pBarUpper;
  let upperDegenerate = false;
  if (fMax > baseScaled + eps) {
    pBarUpper = fMax * invScale + band;
  } else if (Math.abs(fMax - baseScaled) <= eps) {
    upperDegenerate = true;
    pBarUpper = interest8h - band;
  } else {
    upperDegenerate = true;
    pBarUpper = fMax * invScale - band;
  }

  let pBarLower;
  let lowerDegenerate = false;
  if (fMin < baseScaled - eps) {
    pBarLower = fMin * invScale - band;
  } else if (Math.abs(fMin - baseScaled) <= eps) {
    lowerDegenerate = true;
    pBarLower = interest8h + band;
  } else {
    lowerDegenerate = true;
    pBarLower = fMin * invScale + band;
  }

  return { pBarUpper, pBarLower, upperDegenerate, lowerDegenerate };
}

/**
 * Solve required remaining-period weighted average premium to hit target P_bar.
 * Returns null if W_rem <= 0 or inputs are invalid.
 */
export function solveRequiredRemainingPremium(wTot, sPast, wRem, pBarTarget) {
  if (
    !isStrictFinite(wTot) ||
    wTot <= 0 ||
    !isStrictFinite(sPast) ||
    !isStrictFinite(wRem) ||
    wRem <= 0 ||
    !isStrictFinite(pBarTarget)
  ) {
    return null;
  }
  return (wTot * pBarTarget - sPast) / wRem;
}

function emptyPeriodState({ M, wTot, weightMode, tStartMs, tEndMs, expectedPastCount, slotDurationMs, sampleTimeKind = "bar_open" }) {
  const missingPastCount = Math.max(0, Math.min(M, expectedPastCount));
  let wMissing = 0;
  for (let i = 1; i <= missingPastCount; i++) {
    wMissing += weightOfSlot(i, weightMode);
  }
  const wRem = Math.max(0, wTot - wMissing);
  const slots = [];
  if (isStrictFinite(tStartMs)) {
    for (let i = 1; i <= M; i++) {
      slots.push({
        i,
        ts: tStartMs + (i - 1) * slotDurationMs,
        p: null,
        status: i <= missingPastCount ? "missing" : "future",
        filled: false,
      });
    }
  }
  return {
    weightMode,
    M,
    k: 0,
    wTot,
    wPast: 0,
    wMissing,
    wRem,
    sPast: 0,
    pBarPast: null,
    series: [],
    slots,
    observedCount: 0,
    filledCount: 0,
    missingCount: missingPastCount,
    leadingMissingCount: missingPastCount,
    trailingMissingCount: 0,
    interiorMissingCount: 0,
    maxConsecutiveGap: missingPastCount,
    duplicateCount: 0,
    invalidTimestampCount: 0,
    invalidCloseTimeCount: 0,
    provisionalCount: 0,
    expectedPastCount: missingPastCount,
    coverageRatio: missingPastCount === 0 ? 1 : 0,
    latestSampleTs: null,
    latestClosedTs: null,
    latestClosedOpenTs: null,
    latestClosedAtMs: null,
    sampleTimeKind,
    provisionalPremium: null,
    provisionalTs: null,
    isSamplingComplete: false,
    dataSufficient: missingPastCount === 0,
    dataDegraded: false,
    sampleCountIsEstimated: false,
    pauseReason: missingPastCount > 0 ? "本周期无有效已完成采样" : null,
    tStartMs: isStrictFinite(tStartMs) ? tStartMs : null,
    tEndMs: isStrictFinite(tEndMs) ? tEndMs : null,
  };
}

function resolveBarCloseTimeMs({ ts, hasExplicitClose, rawCloseTimeMs, slotCloseTs, windowMode }) {
  const fallback = windowMode === "end_inclusive" ? ts : slotCloseTs;
  if (!hasExplicitClose) {
    return { closeTimeMs: fallback, invalid: false };
  }
  const ct = parseStrictFinite(rawCloseTimeMs);
  // Valid 1m close boundary: epoch ms, >= sample timestamp, and aligned to [slotCloseTs - 1, slotCloseTs].
  if (
    isValidEpochMs(ct) &&
    ct >= ts &&
    ct >= slotCloseTs - 1 &&
    ct <= slotCloseTs
  ) {
    return { closeTimeMs: ct, invalid: false };
  }
  return { closeTimeMs: fallback, invalid: true };
}

/**
 * Build a slot-aware weighted premium state supporting both "linear" (w_i = i)
 * and "equal" (w_i = 1) weighting models.
 *
 * Strictly separates:
 * - observed: closed historical sample present in slot
 * - filled: small interior gap forward-filled strictly between two observed slots
 * - missing: elapsed past slot with no valid closed sample (never backfilled, never treated as future)
 * - provisional: currently forming bar (never counted in sPast/wPast; usable only as pNow)
 * - future: slot whose close time has not yet passed (unstarted bars excluded entirely)
 */
export function computeWeightedPremiumState(samples, intervalHours, options = {}) {
  const {
    tStartMs = null,
    weightMode = "linear",
    nowMs = null,
    slotDurationMs = 60000,
    windowMode = "start_inclusive", // "start_inclusive" ([start, end)) | "end_inclusive" ((start, end])
    sampleTimeKind = null, // "bar_open" | "bar_close" | "sample_ts"
    allowInteriorFill = true,
    maxInteriorGap = DEFAULT_MAX_INTERIOR_GAP,
    maxFillRatio = DEFAULT_MAX_FILL_RATIO,
    minCoverageRatio = DEFAULT_MIN_COVERAGE_RATIO,
    maxTrailingMissing = DEFAULT_MAX_TRAILING_MISSING,
    closeGraceMs = DEFAULT_CLOSE_GRACE_MS,
    provisionalSamples = null,
  } = options || {};

  const resolvedTimeKind =
    sampleTimeKind === "bar_open" || sampleTimeKind === "bar_close" || sampleTimeKind === "sample_ts"
      ? sampleTimeKind
      : windowMode === "end_inclusive"
        ? "bar_close"
        : "bar_open";

  if (
    !isStrictFinite(intervalHours) ||
    intervalHours <= 0 ||
    !isStrictFinite(slotDurationMs) ||
    slotDurationMs <= 0 ||
    (tStartMs !== null && !isValidEpochMs(tStartMs))
  ) {
    return {
      weightMode,
      M: 0,
      k: 0,
      wTot: 0,
      wPast: 0,
      wMissing: 0,
      wRem: 0,
      sPast: 0,
      pBarPast: null,
      series: [],
      slots: [],
      observedCount: 0,
      filledCount: 0,
      missingCount: 0,
      leadingMissingCount: 0,
      trailingMissingCount: 0,
      interiorMissingCount: 0,
      maxConsecutiveGap: 0,
      duplicateCount: 0,
      invalidTimestampCount: 0,
      invalidCloseTimeCount: 0,
      provisionalCount: 0,
      expectedPastCount: 0,
      coverageRatio: 0,
      latestSampleTs: null,
      latestClosedTs: null,
      latestClosedOpenTs: null,
      latestClosedAtMs: null,
      sampleTimeKind: resolvedTimeKind,
      provisionalPremium: null,
      provisionalTs: null,
      isSamplingComplete: false,
      dataSufficient: false,
      dataDegraded: false,
      sampleCountIsEstimated: false,
      pauseReason: tStartMs !== null && !isValidEpochMs(tStartMs) ? "周期起点时间戳无效" : "结算周期参数无效",
      tStartMs: null,
      tEndMs: null,
    };
  }

  const mode = weightMode === "equal" ? "equal" : "linear";
  const periodMs = Math.round(intervalHours * 3600000);
  const M = Math.max(1, Math.round(periodMs / slotDurationMs));
  const wTot = computeWeightTotals(M, mode);

  const normalizedInput = Array.isArray(samples) ? samples : [];
  const validRaw = [];
  let invalidTimestampCount = 0;
  let invalidCloseTimeCount = 0;
  for (const s of normalizedInput) {
    if (!s || typeof s !== "object") continue;
    const ts = parseStrictFinite(s.ts);
    const p = parseStrictFinite(s.p);
    if (!Number.isFinite(ts)) {
      if (s.ts !== undefined && s.ts !== null && s.ts !== "") invalidTimestampCount += 1;
      continue;
    }
    if (!isValidEpochMs(ts)) {
      invalidTimestampCount += 1;
      continue;
    }
    if (!Number.isFinite(p)) continue;
    const hasExplicitClose =
      Object.prototype.hasOwnProperty.call(s, "closeTimeMs") &&
      s.closeTimeMs !== undefined;
    validRaw.push({
      ts,
      p,
      hasExplicitClose,
      rawCloseTimeMs: hasExplicitClose ? s.closeTimeMs : undefined,
      confirmed: s.confirmed === undefined || s.confirmed === null ? null : Boolean(s.confirmed),
    });
  }
  validRaw.sort((a, b) => a.ts - b.ts);

  const baseTs = isValidEpochMs(tStartMs)
    ? tStartMs
    : validRaw.length > 0
      ? validRaw[0].ts
      : null;
  const endTs = baseTs !== null ? baseTs + M * slotDurationMs : null;

  // Track explicitly supplied provisional samples as well (never accept invalid or future unstarted timestamps).
  let provisionalPremium = null;
  let provisionalTs = null;
  let provisionalCount = 0;
  if (Array.isArray(provisionalSamples)) {
    for (const s of provisionalSamples) {
      if (!s || typeof s !== "object") continue;
      const ts = parseStrictFinite(s.ts);
      const p = parseStrictFinite(s.p);
      if (!isValidEpochMs(ts) || !Number.isFinite(p)) continue;
      if (isStrictFinite(nowMs) && ts > nowMs) continue;
      if (baseTs !== null) {
        if (windowMode === "end_inclusive" ? (ts <= baseTs || ts > endTs) : (ts < baseTs || ts >= endTs)) continue;
      }
      provisionalCount += 1;
      if (provisionalTs === null || ts >= provisionalTs) {
        provisionalTs = ts;
        provisionalPremium = p;
      }
    }
  }

  // Determine how many slots have elapsed and closed according to nowMs (if provided).
  let expectedPastCount = 0;
  if (baseTs !== null && isStrictFinite(nowMs)) {
    const elapsedMs = nowMs - baseTs;
    if (elapsedMs < 0) {
      expectedPastCount = 0;
    } else if (elapsedMs >= M * slotDurationMs) {
      expectedPastCount = M;
    } else {
      // Slot i closes at baseTs + i * slotDurationMs.
      // Only treat a slot as expected-closed after closeGraceMs past its close boundary.
      expectedPastCount = Math.min(
        M,
        Math.max(0, Math.floor((elapsedMs - closeGraceMs) / slotDurationMs))
      );
    }
  }

  if (validRaw.length === 0) {
    // If caller did not pass nowMs, treat empty input as 0/M missing when caller expects data.
    const exp = isStrictFinite(nowMs) ? expectedPastCount : M;
    const st = emptyPeriodState({
      M,
      wTot,
      weightMode: mode,
      tStartMs: baseTs,
      tEndMs: endTs,
      expectedPastCount: exp,
      slotDurationMs,
      sampleTimeKind: resolvedTimeKind,
    });
    st.invalidTimestampCount = invalidTimestampCount;
    st.invalidCloseTimeCount = invalidCloseTimeCount;
    st.provisionalCount = provisionalCount;
    st.provisionalPremium = provisionalPremium;
    st.provisionalTs = provisionalTs;
    return st;
  }

  // Deduplicate into minute/slot buckets keeping the latest raw timestamp inside each slot.
  const bySlot = new Map();
  let duplicateCount = 0;
  const inWindowProvisional = [];

  for (const s of validRaw) {
    // Determine canonical slot index (1..M) based on windowMode.
    const flooredOffset = Math.floor((s.ts - baseTs) / slotDurationMs);
    let idx;
    if (windowMode === "end_inclusive") {
      // Gate: start < ts <= end, slot i corresponds to ts in (start + (i-1)*dt, start + i*dt]
      const rel = s.ts - baseTs;
      if (rel <= 0 || rel > M * slotDurationMs) continue;
      idx = Math.ceil(rel / slotDurationMs);
    } else {
      // Standard: start <= ts < end, slot i corresponds to ts in [start + (i-1)*dt, start + i*dt)
      if (s.ts < baseTs || s.ts >= endTs) continue;
      idx = flooredOffset + 1;
    }
    if (idx < 1 || idx > M) continue;

    const slotStartTs = baseTs + (idx - 1) * slotDurationMs;
    const slotOpenTs = baseTs + (windowMode === "end_inclusive" ? idx * slotDurationMs : (idx - 1) * slotDurationMs);
    const slotCloseTs = baseTs + idx * slotDurationMs;

    // Exclude future unstarted bars/samples completely (never provisional, never closed).
    if (isStrictFinite(nowMs)) {
      if (windowMode === "end_inclusive") {
        if (slotStartTs > nowMs) continue;
      } else if (s.ts > nowMs) {
        continue;
      }
    }

    const { closeTimeMs: effectiveCloseTimeMs, invalid: badClose } = resolveBarCloseTimeMs({
      ts: s.ts,
      hasExplicitClose: s.hasExplicitClose,
      rawCloseTimeMs: s.rawCloseTimeMs,
      slotCloseTs,
      windowMode,
    });
    if (badClose) invalidCloseTimeCount += 1;

    // Decide whether this sample is strictly closed or still provisional/unclosed.
    let isClosed = true;
    if (s.confirmed === false) {
      isClosed = false;
    } else if (isStrictFinite(nowMs)) {
      isClosed = effectiveCloseTimeMs <= nowMs;
    }

    if (!isClosed) {
      inWindowProvisional.push({ idx, ts: s.ts, slotTs: slotOpenTs, p: s.p });
      continue;
    }

    const obsCloseTimeMs =
      resolvedTimeKind === "sample_ts" || resolvedTimeKind === "bar_close"
        ? s.ts
        : effectiveCloseTimeMs;

    const prev = bySlot.get(idx);
    if (prev) {
      duplicateCount += 1;
      if (s.ts >= prev.rawTs) {
        bySlot.set(idx, { ts: slotOpenTs, rawTs: s.ts, closeTimeMs: obsCloseTimeMs, p: s.p, filled: false });
      }
    } else {
      bySlot.set(idx, { ts: slotOpenTs, rawTs: s.ts, closeTimeMs: obsCloseTimeMs, p: s.p, filled: false });
    }
  }

  for (const ps of inWindowProvisional) {
    provisionalCount += 1;
    if (provisionalTs === null || ps.ts >= provisionalTs) {
      provisionalTs = ps.ts;
      provisionalPremium = ps.p;
    }
  }

  const closedKeys = Array.from(bySlot.keys()).sort((a, b) => a - b);
  if (closedKeys.length === 0) {
    const exp = isStrictFinite(nowMs) ? expectedPastCount : M;
    const st = emptyPeriodState({
      M,
      wTot,
      weightMode: mode,
      tStartMs: baseTs,
      tEndMs: endTs,
      expectedPastCount: exp,
      slotDurationMs,
      sampleTimeKind: resolvedTimeKind,
    });
    st.duplicateCount = duplicateCount;
    st.invalidTimestampCount = invalidTimestampCount;
    st.invalidCloseTimeCount = invalidCloseTimeCount;
    st.provisionalCount = provisionalCount;
    st.provisionalPremium = provisionalPremium;
    st.provisionalTs = provisionalTs;
    st.latestSampleTs = provisionalTs;
    if (exp === 0) {
      st.pauseReason = null;
      st.dataSufficient = true;
    }
    return st;
  }

  const firstObsIdx = closedKeys[0];
  const lastObsIdx = closedKeys[closedKeys.length - 1];
  const pastHorizon = isStrictFinite(nowMs) ? Math.max(expectedPastCount, lastObsIdx) : lastObsIdx;
  const clampedHorizon = Math.min(M, pastHorizon);

  // Measure leading, trailing, and interior gaps up to clampedHorizon.
  const leadingMissingCount = Math.max(0, firstObsIdx - 1);
  const trailingMissingCount = Math.max(0, clampedHorizon - lastObsIdx);

  // Identify interior missing runs strictly between firstObsIdx and lastObsIdx.
  const fillableIndices = new Set();
  const unfilledInteriorIndices = new Set();
  let interiorMissingRaw = 0;
  let maxConsecutiveGap = leadingMissingCount;
  if (trailingMissingCount > maxConsecutiveGap) maxConsecutiveGap = trailingMissingCount;

  let runStart = null;
  for (let i = firstObsIdx; i <= lastObsIdx; i++) {
    if (!bySlot.has(i)) {
      if (runStart === null) runStart = i;
    } else if (runStart !== null) {
      const runLen = i - runStart;
      interiorMissingRaw += runLen;
      if (runLen > maxConsecutiveGap) maxConsecutiveGap = runLen;
      if (allowInteriorFill && runLen <= maxInteriorGap) {
        for (let g = runStart; g < i; g++) fillableIndices.add(g);
      } else {
        for (let g = runStart; g < i; g++) unfilledInteriorIndices.add(g);
      }
      runStart = null;
    }
  }

  const maxAllowedFill = Math.max(1, Math.floor(clampedHorizon * maxFillRatio));
  if (fillableIndices.size > maxAllowedFill) {
    for (const idx of fillableIndices) unfilledInteriorIndices.add(idx);
    fillableIndices.clear();
  }

  let wPast = 0;
  let wMissing = 0;
  let wRem = 0;
  let sPast = 0;
  let filledCount = 0;
  let missingCount = 0;
  let lastKnownP = null;
  let latestClosedTs = null;
  let latestClosedOpenTs = null;
  let latestClosedAtMs = null;
  const series = [];
  const slots = [];

  for (let i = 1; i <= M; i++) {
    const slotTs = baseTs + (windowMode === "end_inclusive" ? i * slotDurationMs : (i - 1) * slotDurationMs);
    const w = weightOfSlot(i, mode);
    const obs = bySlot.get(i);

    if (obs) {
      lastKnownP = obs.p;
      latestClosedTs = obs.rawTs;
      latestClosedOpenTs = resolvedTimeKind === "bar_open" ? obs.ts : null;
      latestClosedAtMs = isStrictFinite(obs.closeTimeMs) ? obs.closeTimeMs : null;
      wPast += w;
      sPast += w * obs.p;
      const point = { i, ts: obs.ts, rawTs: obs.rawTs, p: obs.p, filled: false, status: "observed" };
      series.push(point);
      slots.push(point);
    } else if (fillableIndices.has(i) && lastKnownP !== null) {
      filledCount += 1;
      wPast += w;
      sPast += w * lastKnownP;
      const point = { i, ts: slotTs, rawTs: null, p: lastKnownP, filled: true, status: "filled" };
      series.push(point);
      slots.push(point);
    } else if (i <= clampedHorizon) {
      missingCount += 1;
      wMissing += w;
      slots.push({ i, ts: slotTs, rawTs: null, p: null, filled: false, status: "missing" });
    } else {
      const hasProv = inWindowProvisional.some((ps) => ps.idx === i);
      wRem += w;
      slots.push({
        i,
        ts: slotTs,
        rawTs: null,
        p: null,
        filled: false,
        status: hasProv ? "provisional" : "future",
      });
    }
  }

  const observedCount = closedKeys.length;
  const coverageRatio = clampedHorizon > 0 ? observedCount / clampedHorizon : 1;
  const interiorMissingCount = unfilledInteriorIndices.size;
  const pBarPast = wPast > 0 ? sPast / wPast : null;
  const isSamplingComplete =
    wRem === 0 &&
    missingCount === 0 &&
    clampedHorizon === M &&
    (!isStrictFinite(nowMs) || nowMs >= endTs - closeGraceMs);

  let dataSufficient = true;
  let dataDegraded = false;
  let pauseReason = null;

  if (missingCount > 0) {
    dataDegraded = true;
    const largeInteriorGap = interiorMissingCount > 0;
    const tooLowCoverage = coverageRatio < minCoverageRatio;
    const hasLeadingMissing = leadingMissingCount > 0;
    const tooManyTrailing = trailingMissingCount > maxTrailingMissing;
    if (tooLowCoverage || largeInteriorGap || hasLeadingMissing || tooManyTrailing) {
      dataSufficient = false;
      const reasons = [];
      if (tooLowCoverage) {
        reasons.push(`覆盖率仅 ${(coverageRatio * 100).toFixed(1)}% (< ${(minCoverageRatio * 100).toFixed(0)}%)`);
      }
      if (hasLeadingMissing) reasons.push(`周期开头缺失 ${leadingMissingCount} 分钟（禁止向前回填）`);
      if (largeInteriorGap) reasons.push(`内部连续/累计缺口过大（${interiorMissingCount} 分钟未填充）`);
      if (tooManyTrailing) reasons.push(`末尾已过时段缺失 ${trailingMissingCount} 分钟`);
      pauseReason = reasons.join("；");
    } else {
      pauseReason = `末尾暂缺 ${trailingMissingCount} 分钟已收盘数据（不计入未来权重）`;
    }
  } else if (filledCount > 0) {
    dataDegraded = true;
  }

  const latestSampleTs =
    provisionalTs !== null && (latestClosedTs === null || provisionalTs > latestClosedTs)
      ? provisionalTs
      : latestClosedTs;

  return {
    weightMode: mode,
    M,
    k: observedCount + filledCount,
    wTot,
    wPast,
    wMissing,
    wRem,
    sPast,
    pBarPast,
    series,
    slots,
    observedCount,
    filledCount,
    missingCount,
    leadingMissingCount,
    trailingMissingCount,
    interiorMissingCount,
    maxConsecutiveGap,
    duplicateCount,
    invalidTimestampCount,
    invalidCloseTimeCount,
    provisionalCount,
    expectedPastCount: clampedHorizon,
    coverageRatio,
    latestSampleTs,
    latestClosedTs,
    latestClosedOpenTs,
    latestClosedAtMs,
    sampleTimeKind: resolvedTimeKind,
    provisionalPremium,
    provisionalTs,
    isSamplingComplete,
    dataSufficient,
    dataDegraded,
    sampleCountIsEstimated: false,
    pauseReason,
    tStartMs: baseTs,
    tEndMs: endTs,
  };
}

/**
 * Backward-compatible wrapper for linear time-weighted TWAP state (w_i = i).
 */
export function computeLinearTwapState(samples, intervalHours, tStartMs = null, options = {}) {
  return computeWeightedPremiumState(samples, intervalHours, {
    ...options,
    tStartMs,
    weightMode: "linear",
  });
}

/**
 * Equal-weight SMA state (w_i = 1).
 */
export function computeEqualWeightState(samples, intervalHours, tStartMs = null, options = {}) {
  return computeWeightedPremiumState(samples, intervalHours, {
    ...options,
    tStartMs,
    weightMode: "equal",
  });
}

/**
 * Hyperliquid equal-weight SMA reverse-solve state (N=1h, M=720, 5s sampling, cap ±0.5%/h).
 * Explicitly reports uncertainty interval in deadzone and one-sided conservative bounds when capped.
 */
export function computeHyperliquidState(liveFunding, livePremium, nowMs) {
  const f = parseStrictFinite(liveFunding);
  const prem = parseStrictFinite(livePremium);
  const safeNow = parseStrictFinite(nowMs);
  if (!Number.isFinite(safeNow)) {
    return {
      weightMode: "equal",
      intervalHours: HL_INTERVAL_HOURS,
      interest8h: HL_INTEREST_8H,
      fMin: HL_FLOOR,
      fMax: HL_CAP,
      tStartMs: null,
      tEndMs: null,
      elapsedSec: 0,
      M: HL_SAMPLES,
      k: 0,
      estimatedSamples: 0,
      observedCount: null,
      filledCount: 0,
      missingCount: 0,
      wTot: HL_SAMPLES,
      wPast: 0,
      wMissing: 0,
      wRem: HL_SAMPLES,
      sPast: 0,
      pBarPast: null,
      pBarPastLow: null,
      pBarPastHigh: null,
      pBarPastBoundOp: null,
      pNow: NaN,
      isCapped: false,
      isDeadzone: false,
      dataSufficient: false,
      sampleCountIsEstimated: true,
      pauseReason: "时间戳无效",
      series: [],
    };
  }

  const tStartMs = Math.floor(safeNow / 3600000) * 3600000;
  const tEndMs = tStartMs + 3600000;
  const elapsedSec = clamp((safeNow - tStartMs) / 1000, 0, 3600);
  const M = HL_SAMPLES;
  const k = Math.min(M, Math.max(0, Math.floor(elapsedSec / HL_SAMPLE_SEC)));
  const wTot = M;
  const wPast = k;
  const wRem = Math.max(0, M - k);

  if (!Number.isFinite(f)) {
    return {
      weightMode: "equal",
      intervalHours: HL_INTERVAL_HOURS,
      interest8h: HL_INTEREST_8H,
      fMin: HL_FLOOR,
      fMax: HL_CAP,
      tStartMs,
      tEndMs,
      elapsedSec,
      M,
      k,
      estimatedSamples: k,
      observedCount: null,
      filledCount: 0,
      missingCount: 0,
      wTot,
      wPast,
      wMissing: 0,
      wRem,
      sPast: 0,
      pBarPast: null,
      pBarPastLow: null,
      pBarPastHigh: null,
      pBarPastBoundOp: null,
      pNow: prem,
      isCapped: false,
      isDeadzone: false,
      dataSufficient: false,
      sampleCountIsEstimated: true,
      pauseReason: "Hyperliquid funding 字段缺失或无效",
      series: [],
    };
  }

  let isCapped = false;
  let isDeadzone = false;
  let pBarPast = null;
  let pBarPastLow = null;
  let pBarPastHigh = null;
  let pBarPastBoundOp = null; // ">=" when pos-capped, "<=" when neg-capped

  if (Math.abs(f) >= HL_CAP - HL_CAP_TOL) {
    isCapped = true;
    if (f > 0) {
      pBarPast = HL_CAP_PBAR;
      pBarPastLow = HL_CAP_PBAR;
      pBarPastHigh = Infinity;
      pBarPastBoundOp = ">=";
    } else {
      pBarPast = -HL_CAP_PBAR;
      pBarPastLow = -Infinity;
      pBarPastHigh = -HL_CAP_PBAR;
      pBarPastBoundOp = "<=";
    }
  } else if (Math.abs(f - HL_BASE_1H) <= HL_DEADZONE_EPS) {
    isDeadzone = true;
    pBarPast = HL_INTEREST_8H;
    pBarPastLow = HL_DEADZONE_PBAR_LOW;
    pBarPastHigh = HL_DEADZONE_PBAR_HIGH;
  } else if (f > HL_BASE_1H) {
    pBarPast = 8 * f + CLAMP_BAND;
    pBarPastLow = pBarPast;
    pBarPastHigh = pBarPast;
  } else {
    pBarPast = 8 * f - CLAMP_BAND;
    pBarPastLow = pBarPast;
    pBarPastHigh = pBarPast;
  }

  const sPast = k > 0 ? k * pBarPast : 0;
  const sPastLow = k > 0 && Number.isFinite(pBarPastLow) ? k * pBarPastLow : null;
  const sPastHigh = k > 0 && Number.isFinite(pBarPastHigh) ? k * pBarPastHigh : null;

  const series = [];
  if (k > 0 && Number.isFinite(pBarPast)) {
    series.push({ i: 1, ts: tStartMs, p: pBarPast, filled: false, status: "estimated" });
  }
  if (Number.isFinite(prem)) {
    series.push({ i: Math.max(1, k), ts: Math.min(tEndMs, safeNow), p: prem, filled: false, status: "provisional" });
  }

  return {
    weightMode: "equal",
    intervalHours: HL_INTERVAL_HOURS,
    interest8h: HL_INTEREST_8H,
    fMin: HL_FLOOR,
    fMax: HL_CAP,
    tStartMs,
    tEndMs,
    elapsedSec,
    M,
    k,
    estimatedSamples: k,
    observedCount: null, // Never misreport estimated slots as real collected sample count
    filledCount: 0,
    missingCount: 0,
    wTot,
    wPast,
    wMissing: 0,
    wRem,
    sPast,
    sPastLow,
    sPastHigh,
    pBarPast: k > 0 ? pBarPast : null,
    pBarPastLow: k > 0 ? pBarPastLow : null,
    pBarPastHigh: k > 0 ? pBarPastHigh : null,
    pBarPastBoundOp: k > 0 ? pBarPastBoundOp : null,
    pBarEstimate: pBarPast,
    pNow: prem,
    isCapped,
    isDeadzone,
    dataSufficient: Number.isFinite(f) && (wRem === 0 || Number.isFinite(prem)),
    dataDegraded: isDeadzone || isCapped,
    isSamplingComplete: false, // HL ctx.funding alone cannot confirm official settlement completion
    sampleCountIsEstimated: true,
    latestSampleTs: safeNow,
    coverageRatio: null,
    pauseReason: !Number.isFinite(prem) && wRem > 0 ? "Hyperliquid premium 字段缺失或无效" : null,
    series,
  };
}

/**
 * Evaluate predicted funding rate, mathematically grounded status badge,
 * critical remaining premiums, uncertainty intervals (HL), and actionable hints.
 */
export function evaluateMarketPrediction(input) {
  const {
    weightMode = "linear",
    intervalHours,
    interest8h = DEFAULT_INTEREST_8H,
    fMin,
    fMax,
    wTot,
    wPast,
    wMissing = 0,
    wRem,
    sPast,
    sPastLow = null,
    sPastHigh = null,
    pBarPastLow = null,
    pBarPastHigh = null,
    pBarPastBoundOp = null,
    k,
    M,
    pBarPast,
    pNow,
    assumedRemainingPremium = null,
    band = CLAMP_BAND,
    dataSufficient = true,
    dataDegraded = false,
    isSamplingComplete = false,
    isSettled = false,
    settledFundingRate = null,
    isExpired = false,
    periodSyncing = false,
    awaitingPeriodData = false,
    isProxy = false,
    isHyperliquid = false,
    hlCapped = false,
    hlDeadzone = false,
    missingCount = 0,
    pauseReason = null,
  } = input || {};

  const isSimulated = assumedRemainingPremium !== null && isStrictFinite(assumedRemainingPremium);
  const parsedPNow = parseStrictFinite(pNow);
  const usedRemaining = isSimulated ? assumedRemainingPremium : parsedPNow;
  const effectiveWTot = isStrictFinite(wTot) && wTot > 0 ? wTot : 0;
  const effectiveWRem = isStrictFinite(wRem) && wRem >= 0 ? wRem : 0;
  const effectiveWPast = isStrictFinite(wPast) && wPast >= 0 ? wPast : 0;
  const effectiveWMissing = isStrictFinite(wMissing) && wMissing >= 0 ? wMissing : 0;
  const wRemPct = effectiveWTot > 0 ? (effectiveWRem / effectiveWTot) * 100 : 0;

  const validParams =
    isStrictFinite(intervalHours) &&
    intervalHours > 0 &&
    isStrictFinite(interest8h) &&
    isStrictFinite(fMin) &&
    isStrictFinite(fMax) &&
    fMin <= fMax &&
    isStrictFinite(band) &&
    band >= 0 &&
    effectiveWTot > 0;

  const { pBarUpper, pBarLower, upperDegenerate, lowerDegenerate } = validParams
    ? computeCriticalPbars(intervalHours, interest8h, fMin, fMax, band)
    : { pBarUpper: null, pBarLower: null, upperDegenerate: true, lowerDegenerate: true };

  // Handle confirmed settled record directly (never alter settled rate with scenario slider).
  if (isSettled && !periodSyncing && isStrictFinite(parseStrictFinite(settledFundingRate))) {
    const actual = parseStrictFinite(settledFundingRate);
    const settledLimitSide = validParams ? getFundingLimitStatus(actual, fMin, fMax) : null;
    return {
      weightMode,
      M,
      k,
      wTot: effectiveWTot,
      wPast: effectiveWPast,
      wMissing: effectiveWMissing,
      wRem: 0,
      wRemPct: 0,
      sPast: isStrictFinite(sPast) ? sPast : null,
      pBarPast: isStrictFinite(pBarPast) ? pBarPast : null,
      pNow: parsedPNow,
      usedRemaining: null,
      isSimulated: false,
      isLocked: true,
      isSamplingComplete: true,
      isSettled: true,
      isExpired: false,
      canConfirmLock: !isProxy && !dataDegraded,
      dataSufficient: true,
      limitHitSide: settledLimitSide,
      pBarPred: null,
      fPred: actual,
      fPredRange: null,
      fPredBoundOp: null,
      pBarUpper,
      pBarLower,
      upperDegenerate,
      lowerDegenerate,
      pCap: null,
      pFloor: null,
      pCapRange: null,
      pFloorRange: null,
      pCapBoundOp: null,
      pFloorBoundOp: null,
      deltaToCap: null,
      deltaToFloor: null,
      deltaToCapFromAssumed: null,
      deltaToFloorFromAssumed: null,
      statusCode: "settled",
      statusLabel: STATUS_LABELS.settled,
      pCapLockHint: false,
      pFloorLockHint: false,
      capHintText: null,
      floorHintText: null,
      lockLikelyText: null,
      pauseReason: null,
      utilizationPct:
        actual >= 0 && fMax > 0
          ? (actual / fMax) * 100
          : actual < 0 && fMin < 0
            ? (actual / fMin) * 100
            : 0,
    };
  }

  // Period parameter mismatch / syncing: pause prediction completely and hide thresholds.
  if (periodSyncing) {
    return {
      weightMode,
      M,
      k,
      wTot: effectiveWTot,
      wPast: effectiveWPast,
      wMissing: effectiveWMissing,
      wRem: effectiveWRem,
      wRemPct,
      sPast: null,
      pBarPast: null,
      pNow: NaN,
      usedRemaining: null,
      isSimulated,
      isLocked: false,
      isSamplingComplete: false,
      isSettled: false,
      isExpired: false,
      periodSyncing: true,
      canConfirmLock: false,
      dataSufficient: false,
      dataDegraded: true,
      limitHitSide: null,
      pBarPred: null,
      fPred: null,
      fPredRange: null,
      fPredBoundOp: null,
      pBarUpper: null,
      pBarLower: null,
      upperDegenerate: true,
      lowerDegenerate: true,
      pCap: null,
      pFloor: null,
      pCapRange: null,
      pFloorRange: null,
      pCapBoundOp: null,
      pFloorBoundOp: null,
      deltaToCap: null,
      deltaToFloor: null,
      deltaToCapFromAssumed: null,
      deltaToFloorFromAssumed: null,
      statusCode: "period_syncing",
      statusLabel: STATUS_LABELS.period_syncing,
      pCapLockHint: false,
      pFloorLockHint: false,
      capHintText: null,
      floorHintText: null,
      lockLikelyText: null,
      pauseReason: pauseReason || "新周期参数与结算窗口尚未同步一致，已暂停预测",
      utilizationPct: 0,
    };
  }

  // Invalid parameters, missing history, or empty period without valid data.
  const missingInputsForPred =
    !validParams ||
    !dataSufficient ||
    !isStrictFinite(sPast) ||
    (effectiveWRem > 0 && !isStrictFinite(usedRemaining)) ||
    (effectiveWPast === 0 && effectiveWRem === 0);

  // If expired and not yet confirmed settled, flag expired explicitly.
  if (isExpired) {
    return {
      weightMode,
      M,
      k,
      wTot: effectiveWTot,
      wPast: effectiveWPast,
      wMissing: effectiveWMissing,
      wRem: effectiveWRem,
      wRemPct,
      sPast: isStrictFinite(sPast) ? sPast : null,
      pBarPast: isStrictFinite(pBarPast) ? pBarPast : null,
      pNow: parsedPNow,
      usedRemaining: isStrictFinite(usedRemaining) ? usedRemaining : null,
      isSimulated,
      isLocked: false,
      isSamplingComplete: Boolean(isSamplingComplete),
      isSettled: false,
      isExpired: true,
      canConfirmLock: false,
      dataSufficient: false,
      limitHitSide: null,
      pBarPred: null,
      fPred: null,
      fPredRange: null,
      fPredBoundOp: null,
      pBarUpper,
      pBarLower,
      upperDegenerate,
      lowerDegenerate,
      pCap: null,
      pFloor: null,
      pCapRange: null,
      pFloorRange: null,
      pCapBoundOp: null,
      pFloorBoundOp: null,
      deltaToCap: null,
      deltaToFloor: null,
      deltaToCapFromAssumed: null,
      deltaToFloorFromAssumed: null,
      statusCode: "expired",
      statusLabel: STATUS_LABELS.expired,
      pCapLockHint: false,
      pFloorLockHint: false,
      capHintText: null,
      floorHintText: null,
      lockLikelyText: null,
      pauseReason: pauseReason || "当前周期已结束，正在等待或拉取下一周期数据",
      utilizationPct: 0,
    };
  }

  if (missingInputsForPred || awaitingPeriodData) {
    // Wait-for-new-period-data state never treats [] as 0 and hides thresholds while awaiting valid samples.
    if (awaitingPeriodData) {
      return {
        weightMode,
        M,
        k,
        wTot: effectiveWTot,
        wPast: effectiveWPast,
        wMissing: effectiveWMissing,
        wRem: effectiveWRem,
        wRemPct,
        sPast: null,
        pBarPast: null,
        pNow: NaN,
        usedRemaining: null,
        isSimulated,
        isLocked: false,
        isSamplingComplete: false,
        isSettled: false,
        isExpired: false,
        awaitingPeriodData: true,
        canConfirmLock: false,
        dataSufficient: false,
        dataDegraded: true,
        limitHitSide: null,
        pBarPred: null,
        fPred: null,
        fPredRange: null,
        fPredBoundOp: null,
        pBarUpper,
        pBarLower,
        upperDegenerate,
        lowerDegenerate,
        pCap: null,
        pFloor: null,
        pCapRange: null,
        pFloorRange: null,
        pCapBoundOp: null,
        pFloorBoundOp: null,
        deltaToCap: null,
        deltaToFloor: null,
        deltaToCapFromAssumed: null,
        deltaToFloorFromAssumed: null,
        statusCode: "awaiting_period_data",
        statusLabel: STATUS_LABELS.awaiting_period_data,
        pCapLockHint: false,
        pFloorLockHint: false,
        capHintText: null,
        floorHintText: null,
        lockLikelyText: null,
        pauseReason: pauseReason || "新周期已确认，正在等待可用溢价行情",
        utilizationPct: 0,
      };
    }
    // Still expose pCap/pFloor ONLY if sPast, validParams, dataSufficient, and wRem > 0 are valid
    // (e.g. live pNow is temporarily null while historical candles are complete).
    const canExposeThresholds =
      validParams && dataSufficient && isStrictFinite(sPast) && effectiveWRem > 0 && effectiveWMissing === 0;
    const pCap = canExposeThresholds ? solveRequiredRemainingPremium(effectiveWTot, sPast, effectiveWRem, pBarUpper) : null;
    const pFloor = canExposeThresholds ? solveRequiredRemainingPremium(effectiveWTot, sPast, effectiveWRem, pBarLower) : null;
    const reason =
      pauseReason ||
      (!validParams
        ? "合约费率参数无效"
        : !dataSufficient
          ? "有效历史样本不足"
          : effectiveWRem > 0 && !isStrictFinite(usedRemaining)
            ? "当前实时溢价缺失，无法按维持现值预测"
            : "数据不足");
    return {
      weightMode,
      M,
      k,
      wTot: effectiveWTot,
      wPast: effectiveWPast,
      wMissing: effectiveWMissing,
      wRem: effectiveWRem,
      wRemPct,
      sPast: isStrictFinite(sPast) ? sPast : null,
      pBarPast: isStrictFinite(pBarPast) ? pBarPast : null,
      pNow: parsedPNow,
      usedRemaining: null,
      isSimulated,
      isLocked: false,
      isSamplingComplete: false,
      isSettled: false,
      isExpired: false,
      canConfirmLock: false,
      dataSufficient: false,
      limitHitSide: null,
      pBarPred: null,
      fPred: null,
      fPredRange: null,
      fPredBoundOp: null,
      pBarUpper,
      pBarLower,
      upperDegenerate,
      lowerDegenerate,
      pCap,
      pFloor,
      pCapRange: null,
      pFloorRange: null,
      pCapBoundOp: null,
      pFloorBoundOp: null,
      deltaToCap: null,
      deltaToFloor: null,
      deltaToCapFromAssumed: null,
      deltaToFloorFromAssumed: null,
      statusCode: "insufficient",
      statusLabel: STATUS_LABELS.insufficient,
      pCapLockHint: false,
      pFloorLockHint: false,
      capHintText: null,
      floorHintText: null,
      lockLikelyText: null,
      pauseReason: reason,
      utilizationPct: 0,
    };
  }

  // If 1..maxTrailingMissing small trailing bars are absent, NEVER fold wMissing into wRem.
  // Normalize only over observed+filled + remaining future weight and flag as degraded.
  const hasSmallMissing = effectiveWMissing > 0 || missingCount > 0;
  const denomWeight = hasSmallMissing ? effectiveWPast + effectiveWRem : effectiveWTot;
  const remVal = effectiveWRem > 0 ? usedRemaining : 0;
  const pBarPred = denomWeight > 0 ? (sPast + effectiveWRem * remVal) / denomWeight : null;
  const fPred =
    pBarPred !== null
      ? computeFundingFromPbar(pBarPred, intervalHours, interest8h, fMin, fMax, band)
      : null;

  // Thresholds are solved strictly on the full period weight when missing weight is 0.
  const canSolveStrictThresholds = !hasSmallMissing && effectiveWRem > 0;
  const pCap = canSolveStrictThresholds
    ? solveRequiredRemainingPremium(effectiveWTot, sPast, effectiveWRem, pBarUpper)
    : null;
  const pFloor = canSolveStrictThresholds
    ? solveRequiredRemainingPremium(effectiveWTot, sPast, effectiveWRem, pBarLower)
    : null;

  // Compute remaining=0 funding rate strictly to check whether 0 remaining premium still hits cap/floor.
  const fIfRemZero =
    !hasSmallMissing && effectiveWTot > 0
      ? computeFundingFromPbar(sPast / effectiveWTot, intervalHours, interest8h, fMin, fMax, band)
      : null;

  // Hyperliquid uncertainty intervals & one-sided conservative bounds.
  let fPredRange = null;
  let fPredBoundOp = null;
  let pCapRange = null;
  let pFloorRange = null;
  let pCapBoundOp = null;
  let pFloorBoundOp = null;

  if (isHyperliquid && hlDeadzone && isStrictFinite(sPastLow) && isStrictFinite(sPastHigh)) {
    const pBarLowPred = effectiveWTot > 0 ? (sPastLow + effectiveWRem * remVal) / effectiveWTot : null;
    const pBarHighPred = effectiveWTot > 0 ? (sPastHigh + effectiveWRem * remVal) / effectiveWTot : null;
    const fLow = pBarLowPred !== null ? computeFundingFromPbar(pBarLowPred, intervalHours, interest8h, fMin, fMax, band) : null;
    const fHigh = pBarHighPred !== null ? computeFundingFromPbar(pBarHighPred, intervalHours, interest8h, fMin, fMax, band) : null;
    if (fLow !== null && fHigh !== null) {
      let lo = Math.min(fLow, fHigh);
      let hi = Math.max(fLow, fHigh);
      if (fPred !== null) {
        if (fPred < lo) lo = fPred;
        if (fPred > hi) hi = fPred;
      }
      fPredRange = [lo, hi];
    }
    if (canSolveStrictThresholds) {
      const capAtHighPast = solveRequiredRemainingPremium(effectiveWTot, sPastHigh, effectiveWRem, pBarUpper);
      const capAtLowPast = solveRequiredRemainingPremium(effectiveWTot, sPastLow, effectiveWRem, pBarUpper);
      const flrAtHighPast = solveRequiredRemainingPremium(effectiveWTot, sPastHigh, effectiveWRem, pBarLower);
      const flrAtLowPast = solveRequiredRemainingPremium(effectiveWTot, sPastLow, effectiveWRem, pBarLower);
      if (capAtHighPast !== null && capAtLowPast !== null) {
        pCapRange = [Math.min(capAtHighPast, capAtLowPast), Math.max(capAtHighPast, capAtLowPast)];
      }
      if (flrAtHighPast !== null && flrAtLowPast !== null) {
        pFloorRange = [Math.min(flrAtHighPast, flrAtLowPast), Math.max(flrAtHighPast, flrAtLowPast)];
      }
    }
  } else if (isHyperliquid && hlCapped && pBarPastBoundOp && effectiveWPast > 0) {
    if (pBarPastBoundOp === ">=") {
      // Real P_bar_past >= +4.05% -> real F_pred >= fPred, real p_cap <= pCap, real p_floor <= pFloor
      fPredBoundOp = ">=";
      if (pCap !== null) pCapBoundOp = "<=";
      if (pFloor !== null) pFloorBoundOp = "<=";
    } else if (pBarPastBoundOp === "<=") {
      // Real P_bar_past <= -4.05% -> real F_pred <= fPred, real p_cap >= pCap, real p_floor >= pFloor
      fPredBoundOp = "<=";
      if (pCap !== null) pCapBoundOp = ">=";
      if (pFloor !== null) pFloorBoundOp = ">=";
    }
  }

  const samplingDone =
    Boolean(isSamplingComplete) &&
    effectiveWRem <= 0 &&
    !hasSmallMissing;
  const canConfirmLock = samplingDone && !isProxy && !dataDegraded && !isHyperliquid;
  const limitHitSide = fPred !== null ? getFundingLimitStatus(fPred, fMin, fMax) : null;
  const zeroRemLimitSide =
    !hlDeadzone && !hlCapped && fIfRemZero !== null
      ? getFundingLimitStatus(fIfRemZero, fMin, fMax)
      : null;

  let statusCode = "normal";
  let statusLabel = STATUS_LABELS.normal;

  if (samplingDone && !isProxy && !dataDegraded && !isHyperliquid) {
    statusCode = "awaiting_settlement";
    statusLabel = STATUS_LABELS.awaiting_settlement;
  } else if (fPred !== null) {
    const zeroStillPosCap = zeroRemLimitSide === "pos";
    const zeroStillNegCap = zeroRemLimitSide === "neg";

    if (limitHitSide === "pos") {
      if (zeroStillPosCap && effectiveWRem > 0 && !isProxy && !hasSmallMissing && !hlCapped && !hlDeadzone) {
        statusCode = "cap_pos_zero_rem";
        statusLabel = STATUS_LABELS.cap_pos_zero_rem;
      } else {
        statusCode = "cap_pos";
        statusLabel = isSimulated ? STATUS_LABELS.cap_pos_pred_sim : STATUS_LABELS.cap_pos_pred;
      }
    } else if (limitHitSide === "neg") {
      if (zeroStillNegCap && effectiveWRem > 0 && !isProxy && !hasSmallMissing && !hlCapped && !hlDeadzone) {
        statusCode = "cap_neg_zero_rem";
        statusLabel = STATUS_LABELS.cap_neg_zero_rem;
      } else {
        statusCode = "cap_neg";
        statusLabel = isSimulated ? STATUS_LABELS.cap_neg_pred_sim : STATUS_LABELS.cap_neg_pred;
      }
    } else if (fPred >= 0 && fMax > 0 && fPred / fMax >= 0.8) {
      statusCode = "approaching_pos";
      statusLabel = STATUS_LABELS.approaching_pos;
    } else if (fPred < 0 && fMin < 0 && fPred / fMin >= 0.8) {
      statusCode = "approaching_neg";
      statusLabel = STATUS_LABELS.approaching_neg;
    } else {
      statusCode = "normal";
      statusLabel = STATUS_LABELS.normal;
    }
  }

  // Strictly mathematical conditional hints (no subjective probability labels).
  const pCapZeroHint = !isSimulated && !hlDeadzone && !hlCapped && pCap !== null && pCap < 0;
  const pFloorZeroHint = !isSimulated && !hlDeadzone && !hlCapped && pFloor !== null && pFloor > 0;
  const capHintActive = pCap !== null && pCap < 0 && !hlDeadzone;
  const floorHintActive = pFloor !== null && pFloor > 0 && !hlDeadzone;

  const hintNearSettlement = wRemPct > 0 && wRemPct <= 5;
  const fmtCritHint = (x, side, boundOp = null) => {
    const d = getCriticalDigits(x, hintNearSettlement);
    const roundSide = boundOp === ">=" ? "floor" : boundOp === "<=" ? "cap" : side;
    const pct = roundCriticalPct(x, roundSide, d);
    return `${pct > 0 ? "+" : ""}${pct.toFixed(d)}%`;
  };
  const capHintText = capHintActive
    ? pCapBoundOp
      ? `保守界限：正满所需剩余平均溢价 ${pCapBoundOp} ${fmtCritHint(pCap, "cap", pCapBoundOp)}（不低于 ${fmtCritHint(pCap, "cap", pCapBoundOp)} 仍可正满）。`
      : `剩余平均溢价只要不低于 ${fmtCritHint(pCap, "cap")}，仍可正满。`
    : null;
  const floorHintText = floorHintActive
    ? pFloorBoundOp
      ? `保守界限：负满所需剩余平均溢价 ${pFloorBoundOp} ${fmtCritHint(pFloor, "floor", pFloorBoundOp)}（不高于 ${fmtCritHint(pFloor, "floor", pFloorBoundOp)} 仍可负满）。`
      : `剩余平均溢价只要不高于 ${fmtCritHint(pFloor, "floor")}，仍可负满。`
    : null;

  const deltaToCap = pCap !== null && isStrictFinite(parsedPNow) ? pCap - parsedPNow : null;
  const deltaToFloor = pFloor !== null && isStrictFinite(parsedPNow) ? pFloor - parsedPNow : null;
  const deltaToCapFromAssumed = isSimulated && pCap !== null ? pCap - usedRemaining : null;
  const deltaToFloorFromAssumed = isSimulated && pFloor !== null ? pFloor - usedRemaining : null;

  return {
    weightMode,
    M,
    k,
    wTot: effectiveWTot,
    wPast: effectiveWPast,
    wMissing: effectiveWMissing,
    wRem: effectiveWRem,
    wRemPct,
    sPast,
    pBarPast: isStrictFinite(pBarPast) ? pBarPast : null,
    pBarPastLow: isStrictFinite(pBarPastLow) ? pBarPastLow : null,
    pBarPastHigh: isStrictFinite(pBarPastHigh) ? pBarPastHigh : null,
    pBarPastBoundOp: k > 0 ? pBarPastBoundOp : null,
    pNow: parsedPNow,
    usedRemaining,
    isSimulated,
    isLocked: canConfirmLock, // strictly true only when sampling complete on deterministic native data
    isSamplingComplete: samplingDone,
    isSettled: false,
    isExpired: false,
    canConfirmLock,
    dataSufficient: true,
    dataDegraded: Boolean(dataDegraded || hasSmallMissing || isProxy),
    limitHitSide,
    pBarPred,
    fPred,
    fPredRange,
    fPredBoundOp,
    fIfRemZero,
    pBarUpper,
    pBarLower,
    upperDegenerate,
    lowerDegenerate,
    pCap,
    pFloor,
    pCapRange,
    pFloorRange,
    pCapBoundOp,
    pFloorBoundOp,
    deltaToCap,
    deltaToFloor,
    deltaToCapFromAssumed,
    deltaToFloorFromAssumed,
    statusCode,
    statusLabel,
    pCapLockHint: capHintActive,
    pFloorLockHint: floorHintActive,
    pCapZeroHint,
    pFloorZeroHint,
    capHintText,
    floorHintText,
    lockLikelyText: null, // Deprecated probability wording intentionally removed
    pauseReason,
    utilizationPct:
      fPred === null
        ? 0
        : fPred >= 0 && fMax > 0
          ? (fPred / fMax) * 100
          : fPred < 0 && fMin < 0
            ? (fPred / fMin) * 100
            : 0,
  };
}
