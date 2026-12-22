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
export const HL_CAP_EPS = 0.004999;
export const HL_CAP_PBAR = 0.0405;

export function clamp(x, lo, hi) {
  if (x < lo) return lo;
  if (x > hi) return hi;
  return x;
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
  if (!Number.isFinite(pBar) || !Number.isFinite(intervalHours) || intervalHours <= 0) {
    return null;
  }
  const scale = intervalHours / 8;
  const raw = (pBar + clamp(interest8h - pBar, -band, band)) * scale;
  return clamp(raw, fMin, fMax);
}

/**
 * Compute critical period-average premiums for positive cap and negative floor.
 * Regular case (F_max > I_8h*(N/8) > F_min):
 *   P_bar_upper* = F_max * (8 / N) + d
 *   P_bar_lower* = F_min * (8 / N) - d
 * Degenerate boundary cases handled safely without division by zero.
 */
export function computeCriticalPbars(
  intervalHours,
  interest8h = DEFAULT_INTEREST_8H,
  fMin = -0.02,
  fMax = 0.02,
  band = CLAMP_BAND
) {
  if (!Number.isFinite(intervalHours) || intervalHours <= 0) {
    return {
      pBarUpper: null,
      pBarLower: null,
      upperDegenerate: true,
      lowerDegenerate: true,
    };
  }
  const invScale = 8 / intervalHours;
  const baseScaled = interest8h * (intervalHours / 8);

  let pBarUpper;
  let upperDegenerate = false;
  if (fMax > baseScaled) {
    // Wait: if fMax*invScale falls strictly inside [I_8h, I_8h + band], exact clamp plateau starts at I_8h - band.
    // Standard exchange caps always satisfy fMax*invScale >= I_8h + band or normal formula F_max*(8/N)+d.
    pBarUpper = fMax * invScale + band;
  } else {
    upperDegenerate = true;
    // F(I_8h) >= F_max; keeping below cap requires P_bar < F_max*(8/N) - d (when below deadzone).
    pBarUpper = fMax * invScale - band;
  }

  let pBarLower;
  let lowerDegenerate = false;
  if (fMin < baseScaled) {
    pBarLower = fMin * invScale - band;
  } else {
    lowerDegenerate = true;
    pBarLower = fMin * invScale + band;
  }

  return { pBarUpper, pBarLower, upperDegenerate, lowerDegenerate };
}

/**
 * Solve required remaining-period average premium to hit target P_bar.
 * Returns null if W_rem <= 0 (locked).
 */
export function solveRequiredRemainingPremium(wTot, sPast, wRem, pBarTarget) {
  if (!Number.isFinite(wRem) || wRem <= 0 || !Number.isFinite(pBarTarget)) {
    return null;
  }
  return (wTot * pBarTarget - sPast) / wRem;
}

/**
 * Build linear time-weighted TWAP state from minute samples ordered ascending.
 * samples: array of { ts, p } aligned inside [tStartMs, tStartMs + intervalHours * 3600_000).
 * If gaps exist between first observed minute and k, missing slots are forward-filled
 * so i = 1..k stays contiguous (recording filledCount for transparency).
 */
export function computeLinearTwapState(samples, intervalHours, tStartMs = null) {
  const M = Math.max(1, Math.round(intervalHours * 60));
  const wTot = (M * (M + 1)) / 2;

  if (!Array.isArray(samples) || samples.length === 0) {
    return {
      M,
      k: 0,
      wTot,
      wPast: 0,
      wRem: wTot,
      sPast: 0,
      pBarPast: null,
      series: [],
      observedCount: 0,
      filledCount: 0,
    };
  }

  const ordered = samples
    .filter((s) => s && Number.isFinite(s.p) && Number.isFinite(s.ts))
    .slice()
    .sort((a, b) => a.ts - b.ts);

  if (ordered.length === 0) {
    return {
      M,
      k: 0,
      wTot,
      wPast: 0,
      wRem: wTot,
      sPast: 0,
      pBarPast: null,
      series: [],
      observedCount: 0,
      filledCount: 0,
    };
  }

  const baseTs = Number.isFinite(tStartMs) ? tStartMs : ordered[0].ts;
  const byMinute = new Map();
  for (const s of ordered) {
    const idx = Math.round((s.ts - baseTs) / 60000) + 1;
    if (idx >= 1 && idx <= M) {
      byMinute.set(idx, { ts: baseTs + (idx - 1) * 60000, p: s.p, filled: false });
    }
  }

  const keys = Array.from(byMinute.keys()).sort((a, b) => a - b);
  if (keys.length === 0) {
    // Fallback if caller passed synthetic candles without aligned tStartMs
    const limited = ordered.slice(-M);
    const k = limited.length;
    let sPast = 0;
    const series = [];
    for (let i = 0; i < k; i++) {
      const w = i + 1;
      sPast += w * limited[i].p;
      series.push({ i: w, ts: limited[i].ts, p: limited[i].p, filled: false });
    }
    const wPast = (k * (k + 1)) / 2;
    return {
      M,
      k,
      wTot,
      wPast,
      wRem: Math.max(0, wTot - wPast),
      sPast,
      pBarPast: wPast > 0 ? sPast / wPast : null,
      series,
      observedCount: k,
      filledCount: 0,
    };
  }

  const maxIdx = Math.min(M, keys[keys.length - 1]);
  const firstKnownP = byMinute.get(keys[0]).p;
  let lastP = firstKnownP;
  let sPast = 0;
  let filledCount = 0;
  const series = [];

  for (let i = 1; i <= maxIdx; i++) {
    const entry = byMinute.get(i);
    if (entry) {
      lastP = entry.p;
      series.push({ i, ts: entry.ts, p: lastP, filled: false });
    } else {
      filledCount += 1;
      series.push({ i, ts: baseTs + (i - 1) * 60000, p: lastP, filled: true });
    }
    sPast += i * lastP;
  }

  const k = maxIdx;
  const wPast = (k * (k + 1)) / 2;
  const wRem = Math.max(0, wTot - wPast);
  const pBarPast = wPast > 0 ? sPast / wPast : null;

  return {
    M,
    k,
    wTot,
    wPast,
    wRem,
    sPast,
    pBarPast,
    series,
    observedCount: keys.length,
    filledCount,
  };
}

/**
 * Hyperliquid equal-weight SMA reverse-solve state (N=1h, M=720, 5s sampling, cap ±0.5%/h).
 */
export function computeHyperliquidState(liveFunding, livePremium, nowMs) {
  const tStartMs = Math.floor(nowMs / 3600000) * 3600000;
  const tEndMs = tStartMs + 3600000;
  const elapsedSec = clamp((nowMs - tStartMs) / 1000, 0, 3600);
  const M = HL_SAMPLES;
  const k = Math.min(M, Math.max(0, Math.floor(elapsedSec / HL_SAMPLE_SEC)));
  const wTot = M;
  const wPast = k;
  const wRem = Math.max(0, M - k);

  let isCapped = false;
  let isDeadzone = false;
  let pBarPast = null;

  if (Math.abs(liveFunding) >= HL_CAP_EPS) {
    isCapped = true;
    pBarPast = liveFunding > 0 ? HL_CAP_PBAR : -HL_CAP_PBAR;
  } else if (Math.abs(liveFunding - HL_BASE_1H) <= HL_DEADZONE_EPS) {
    isDeadzone = true;
    pBarPast = HL_INTEREST_8H;
  } else if (liveFunding > HL_BASE_1H) {
    pBarPast = 8 * liveFunding + CLAMP_BAND;
  } else {
    pBarPast = 8 * liveFunding - CLAMP_BAND;
  }

  const sPast = k > 0 ? k * pBarPast : 0;

  return {
    intervalHours: HL_INTERVAL_HOURS,
    interest8h: HL_INTEREST_8H,
    fMin: HL_FLOOR,
    fMax: HL_CAP,
    tStartMs,
    tEndMs,
    elapsedSec,
    M,
    k,
    wTot,
    wPast,
    wRem,
    sPast,
    pBarPast: k > 0 ? pBarPast : null,
    pBarEstimate: pBarPast,
    pNow: livePremium,
    isCapped,
    isDeadzone,
    series: [
      { i: 1, ts: tStartMs, p: pBarPast, filled: false },
      { i: Math.max(1, k), ts: Math.min(tEndMs, nowMs), p: livePremium, filled: false },
    ],
  };
}

/**
 * Evaluate predicted funding rate, status badge, critical remaining premiums, and hints.
 */
export function evaluateMarketPrediction(input) {
  const {
    intervalHours,
    interest8h = DEFAULT_INTEREST_8H,
    fMin,
    fMax,
    wTot,
    wPast,
    wRem,
    sPast,
    k,
    M,
    pBarPast,
    pNow,
    assumedRemainingPremium = null,
    band = CLAMP_BAND,
  } = input;

  const isSimulated = assumedRemainingPremium !== null && Number.isFinite(assumedRemainingPremium);
  const usedRemaining = isSimulated ? assumedRemainingPremium : pNow;
  const isLocked = wRem <= 0;

  const pBarPred =
    wTot > 0 ? (sPast + wRem * (Number.isFinite(usedRemaining) ? usedRemaining : 0)) / wTot : pNow;
  const fPred = computeFundingFromPbar(pBarPred, intervalHours, interest8h, fMin, fMax, band);

  const { pBarUpper, pBarLower, upperDegenerate, lowerDegenerate } = computeCriticalPbars(
    intervalHours,
    interest8h,
    fMin,
    fMax,
    band
  );

  const pCap = solveRequiredRemainingPremium(wTot, sPast, wRem, pBarUpper);
  const pFloor = solveRequiredRemainingPremium(wTot, sPast, wRem, pBarLower);

  const eps = 1e-9;
  let statusCode = "normal";
  let statusLabel = "正常";
  if (fPred !== null) {
    if (fPred >= fMax - eps) {
      statusCode = "cap_pos";
      statusLabel = isLocked ? "已锁定·正满" : "预计正满";
    } else if (fPred <= fMin + eps) {
      statusCode = "cap_neg";
      statusLabel = isLocked ? "已锁定·负满" : "预计负满";
    } else if ((fMax > 0 && fPred / fMax >= 0.8) || (fMin < 0 && fPred / fMin >= 0.8)) {
      statusCode = "approaching";
      statusLabel = isLocked ? "已锁定·逼近满" : "逼近满 ≥80%";
    } else if (isLocked) {
      statusCode = "locked";
      statusLabel = "已锁定";
    }
  } else if (isLocked) {
    statusCode = "locked";
    statusLabel = "已锁定";
  }

  const wRemPct = wTot > 0 ? (wRem / wTot) * 100 : 0;
  const pCapLockHint = pCap !== null && pCap < 0;
  const pFloorLockHint = pFloor !== null && pFloor > 0;
  const lockLikelyText =
    pCapLockHint || pFloorLockHint ? "已大概率锁定，除非反向极端溢价才可拉回" : null;

  const deltaToCap = pCap !== null && Number.isFinite(pNow) ? pCap - pNow : null;
  const deltaToFloor = pFloor !== null && Number.isFinite(pNow) ? pFloor - pNow : null;

  return {
    M,
    k,
    wTot,
    wPast,
    wRem,
    wRemPct,
    sPast,
    pBarPast,
    pNow,
    usedRemaining,
    isSimulated,
    isLocked,
    pBarPred,
    fPred,
    pBarUpper,
    pBarLower,
    upperDegenerate,
    lowerDegenerate,
    pCap,
    pFloor,
    deltaToCap,
    deltaToFloor,
    statusCode,
    statusLabel,
    pCapLockHint,
    pFloorLockHint,
    lockLikelyText,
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
