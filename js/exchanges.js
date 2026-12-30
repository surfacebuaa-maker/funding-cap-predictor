// 7-exchange public API adapters, session caches, server-time offset,
// native premium index sources with non-silent fallback, and symbol mapping.

import {
  DEFAULT_INTEREST_8H,
  computeHyperliquidState,
  computeWeightedPremiumState,
  getWeightMode,
  parseStrictFinite,
} from "./math.js?v=20261230-4";

const CATALOG_TTL_MS = 10 * 60 * 1000;
const HL_TTL_MS = 3 * 1000;
const CLOCK_TTL_MS = 60 * 1000;
const CLOCK_TIMEOUT_MS = 5000;
const MAX_CLOCK_RTT_MS = 10000;
const MAX_VALID_EPOCH_MS = 4102444800000; // 2100-01-01T00:00:00Z
const REQUEST_TIMEOUT_MS = 12000;
const MULTIPLIERS = ["", "1000", "10000", "100000", "1000000"];

export const EXCHANGE_ORDER = [
  { id: "binance", name: "Binance", tier: 1, tierLabel: "Tier 1 原生溢价(1m)" },
  { id: "bybit", name: "Bybit", tier: 1, tierLabel: "Tier 1 原生溢价(1m)" },
  { id: "aster", name: "Aster", tier: 1, tierLabel: "Tier 1 原生溢价(1m)" },
  { id: "okx", name: "OKX", tier: 2, tierLabel: "Tier 2 原生溢价" },
  { id: "gate", name: "Gate", tier: 2, tierLabel: "Tier 2 原生溢价(1m)" },
  { id: "bitget", name: "Bitget", tier: 2, tierLabel: "Tier 2 原生溢价(1m)" },
  { id: "hyperliquid", name: "Hyperliquid", tier: 3, tierLabel: "Tier 3 实时反推" },
];

const cache = {
  binance: { ts: 0, gen: 0, promise: null, data: null },
  bybit: { ts: 0, gen: 0, promise: null, data: null },
  aster: { ts: 0, gen: 0, promise: null, data: null },
  okx: { ts: 0, gen: 0, promise: null, data: null },
  gate: { ts: 0, gen: 0, promise: null, data: null },
  bitget: { ts: 0, gen: 0, promise: null, data: null },
  hl: { ts: 0, gen: 0, promise: null, data: null },
};

const clockCache = {
  binance: { ts: 0, gen: 0, offsetMs: 0, timeSource: "local", rttMs: null },
  aster: { ts: 0, gen: 0, offsetMs: 0, timeSource: "local", rttMs: null },
  okx: { ts: 0, gen: 0, offsetMs: 0, timeSource: "local", rttMs: null },
};

/**
 * Explicitly invalidate cached contract metadata (e.g. on settlement rollover).
 * Increments slot.gen so any in-flight promise cannot overwrite fresh state.
 */
export function invalidateExchangeCache(id = null) {
  if (!id) {
    for (const k of Object.keys(cache)) {
      cache[k].gen += 1;
      cache[k].ts = 0;
      cache[k].data = null;
      cache[k].promise = null;
    }
    for (const k of Object.keys(clockCache)) {
      clockCache[k].gen += 1;
      clockCache[k].ts = 0;
      clockCache[k].offsetMs = 0;
      clockCache[k].timeSource = "local";
      clockCache[k].rttMs = null;
    }
    return;
  }
  const key = id === "hyperliquid" ? "hl" : id;
  if (cache[key]) {
    cache[key].gen += 1;
    cache[key].ts = 0;
    cache[key].data = null;
    cache[key].promise = null;
  }
  if (clockCache[id]) {
    clockCache[id].gen += 1;
    clockCache[id].ts = 0;
    clockCache[id].offsetMs = 0;
    clockCache[id].timeSource = "local";
    clockCache[id].rttMs = null;
  }
}

function toNum(v, fallback = NaN) {
  const n = parseStrictFinite(v);
  return Number.isFinite(n) ? n : fallback;
}

function floorToMinuteMs(ms) {
  return Math.floor(ms / 60000) * 60000;
}

function roundToMinuteMs(ms) {
  return Math.round(ms / 60000) * 60000;
}

function isValidEpochMs(ms) {
  return Number.isFinite(ms) && ms > 1e12 && ms < MAX_VALID_EPOCH_MS;
}

function resolveClockInfo(bodyServerTimeMs, httpDateHeader, localNowMs = Date.now(), timeLabel = "exchange") {
  const srv = parseStrictFinite(bodyServerTimeMs);
  if (isValidEpochMs(srv)) {
    return {
      exchangeNowMs: srv,
      clockOffsetMs: srv - localNowMs,
      timeSource: timeLabel,
      clockRttMs: null,
    };
  }
  if (httpDateHeader) {
    const parsed = Date.parse(httpDateHeader);
    if (isValidEpochMs(parsed)) {
      return {
        exchangeNowMs: parsed,
        clockOffsetMs: parsed - localNowMs,
        timeSource: "http-date",
        clockRttMs: null,
      };
    }
  }
  return {
    exchangeNowMs: localNowMs,
    clockOffsetMs: 0,
    timeSource: "local",
    clockRttMs: null,
  };
}

function computeQuoteLagMs(quoteTsRaw, exchangeNowMs) {
  const qts = parseStrictFinite(quoteTsRaw);
  if (!isValidEpochMs(qts) || !isValidEpochMs(exchangeNowMs)) return { quoteUpdatedAtMs: null, quoteLagMs: null };
  // Align strictly with resolvePremiumFreshness: reject future quote timestamps instead of clamping to 0ms.
  if (qts > exchangeNowMs) return { quoteUpdatedAtMs: qts, quoteLagMs: null };
  return {
    quoteUpdatedAtMs: qts,
    quoteLagMs: Math.max(0, Math.round(exchangeNowMs - qts)),
  };
}

async function fetchVenueClock(venueKey, url, extractServerTimeMs, fallbackHttpDate = null, fallbackMidMs = null) {
  const slot = clockCache[venueKey];
  const nowCheck = Date.now();
  if (slot && slot.ts > 0 && nowCheck - slot.ts < CLOCK_TTL_MS && slot.timeSource === "exchange-time") {
    return {
      exchangeNowMs: nowCheck + slot.offsetMs,
      clockOffsetMs: slot.offsetMs,
      timeSource: slot.timeSource,
      clockRttMs: slot.rttMs,
    };
  }
  const myGen = slot ? slot.gen : 0;
  let timeHttpDate = null;
  let timeReqMidMs = null;
  let rttMs = null;
  try {
    const t0 = Date.now();
    const resWrap = await fetchJsonWithMeta(url, { stage: "public-time" }, CLOCK_TIMEOUT_MS);
    const t1 = Date.now();
    timeHttpDate = resWrap.httpDate;
    timeReqMidMs = resWrap.reqMidMs;
    rttMs = Math.max(0, t1 - t0);
    const serverTimeMs = parseStrictFinite(extractServerTimeMs(resWrap.data));
    if (isValidEpochMs(serverTimeMs) && rttMs <= MAX_CLOCK_RTT_MS) {
      const midMs = (t0 + t1) / 2;
      const offsetMs = serverTimeMs - midMs;
      if (slot && slot.gen === myGen) {
        slot.ts = Date.now();
        slot.offsetMs = offsetMs;
        slot.timeSource = "exchange-time";
        slot.rttMs = rttMs;
      }
      return {
        exchangeNowMs: Date.now() + offsetMs,
        clockOffsetMs: offsetMs,
        timeSource: "exchange-time",
        clockRttMs: rttMs,
      };
    }
  } catch {
    // Fall through to HTTP Date or local time without caching failure.
  }
  const fbMid = timeHttpDate && Number.isFinite(timeReqMidMs)
    ? timeReqMidMs
    : Number.isFinite(fallbackMidMs)
      ? fallbackMidMs
      : Date.now();
  const fbClock = resolveClockInfo(NaN, timeHttpDate || fallbackHttpDate, fbMid);
  return {
    ...fbClock,
    clockRttMs: rttMs,
  };
}

async function fetchJsonWithMeta(url, options = {}, timeoutMs = REQUEST_TIMEOUT_MS) {
  const { stage = "", ...fetchOptions } = options || {};
  const prefix = stage ? `[${stage}] ` : "";
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const reqStartMs = Date.now();
  try {
    const resp = await fetch(url, {
      ...fetchOptions,
      signal: controller.signal,
    });
    if (!resp.ok) {
      const err = new Error(`${prefix}HTTP ${resp.status}`);
      err.httpStatus = resp.status;
      err.stage = stage;
      throw err;
    }
    const httpDate = resp.headers?.get?.("date") || resp.headers?.get?.("Date") || null;
    const data = await resp.json();
    const reqEndMs = Date.now();
    return {
      data,
      httpDate,
      reqStartMs,
      reqEndMs,
      reqMidMs: (reqStartMs + reqEndMs) / 2,
      rttMs: Math.max(0, reqEndMs - reqStartMs),
    };
  } catch (err) {
    if (err && err.stage === stage && err.httpStatus) {
      throw err;
    }
    if (err && err.name === "AbortError") {
      const timeoutErr = new Error(`${prefix}请求超时 (${Math.round(timeoutMs / 1000)}s)`);
      timeoutErr.stage = stage;
      timeoutErr.isTimeout = true;
      throw timeoutErr;
    }
    const rawMsg = err?.message ? String(err.message) : "网络请求失败";
    const wrapped = new Error(prefix && !rawMsg.startsWith("[") ? `${prefix}${rawMsg}` : rawMsg);
    wrapped.stage = stage;
    wrapped.cause = err;
    throw wrapped;
  } finally {
    clearTimeout(timer);
  }
}

async function fetchJson(url, options = {}, timeoutMs = REQUEST_TIMEOUT_MS) {
  const { data } = await fetchJsonWithMeta(url, options, timeoutMs);
  return data;
}

async function getCached(key, ttlMs, loader) {
  const slot = cache[key];
  const now = Date.now();
  if (slot.data && now - slot.ts < ttlMs) {
    return slot.data;
  }
  if (slot.promise && slot.promiseGen === slot.gen) {
    return slot.promise;
  }
  const myGen = slot.gen;
  const p = loader()
    .then((data) => {
      if (slot.gen === myGen) {
        slot.data = data;
        slot.ts = Date.now();
      }
      return data;
    })
    .finally(() => {
      if (slot.promise === p) {
        slot.promise = null;
      }
    });
  slot.promise = p;
  slot.promiseGen = myGen;
  return p;
}

/**
 * Normalize user input into a canonical base asset ticker.
 * Preserves symbols starting with uppercase 'K' (e.g. KAT, KAS, KAVA) while
 * cleanly unwrapping Hyperliquid's lowercase 'k' prefix (e.g. kPEPE -> PEPE)
 * and numeric prefixes (e.g. 1000PEPEUSDT -> PEPE).
 */
export function normalizeBaseSymbol(raw) {
  let s = String(raw || "").trim();
  if (!s) return "";

  s = s
    .replace(/-USDT-SWAP$/i, "")
    .replace(/_USDT$/i, "")
    .replace(/USDT$/i, "")
    .replace(/PERP$/i, "")
    .replace(/-USD$/i, "")
    .replace(/USD$/i, "");

  const hlK = s.match(/^k([A-Z0-9]{2,})$/);
  if (hlK) {
    return hlK[1].toUpperCase();
  }

  s = s.toUpperCase().replace(/[^A-Z0-9]/g, "");

  const numMult = s.match(/^(1000000|100000|10000|1000)([A-Z][A-Z0-9]*)$/);
  if (numMult) {
    return numMult[2];
  }
  return s;
}

function buildLinearCandidates(base, suffix = "USDT") {
  return MULTIPLIERS.map((m) => ({
    symbol: `${m}${base}${suffix}`,
    multiplier: m || "1",
  }));
}

function pickFromMap(map, candidates) {
  for (const cand of candidates) {
    if (map.has(cand.symbol)) {
      return { symbol: cand.symbol, multiplier: cand.multiplier, meta: map.get(cand.symbol) };
    }
  }
  return null;
}

function alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs, windowMode = "start_inclusive", slotDurationMs = 60000) {
  const samples = [];
  const timestamps = Array.from(markMap.keys())
    .filter((ts) => {
      if (!indexMap.has(ts)) return false;
      return windowMode === "end_inclusive"
        ? ts > tStartMs && ts <= tEndMs
        : ts >= tStartMs && ts < tEndMs;
    })
    .sort((a, b) => a - b);

  for (const ts of timestamps) {
    const mEntry = markMap.get(ts);
    const iEntry = indexMap.get(ts);
    const m = typeof mEntry === "object" ? mEntry.p : mEntry;
    const ix = typeof iEntry === "object" ? iEntry.p : iEntry;
    if (Number.isFinite(m) && Number.isFinite(ix) && ix > 0) {
      const mConfirmed = typeof mEntry === "object" ? mEntry.confirmed : null;
      const iConfirmed = typeof iEntry === "object" ? iEntry.confirmed : null;
      const confirmed =
        mConfirmed === false || iConfirmed === false
          ? false
          : mConfirmed === true && iConfirmed === true
            ? true
            : null;
      const closeTimeMs = windowMode === "start_inclusive" ? ts + slotDurationMs : ts;
      samples.push({ ts, closeTimeMs, p: (m - ix) / ix, confirmed });
    }
  }
  return samples;
}

function baseResult(meta, extra) {
  return {
    id: meta.id,
    name: meta.name,
    tier: meta.tier,
    tierLabel: meta.tierLabel,
    status: "ok",
    fetchedAt: Date.now(),
    isDegraded: false,
    isProxy: false,
    degradedReason: null,
    precisionLevel: meta.tier === 1 ? "high" : meta.tier === 2 ? "medium" : "estimated",
    dataSource: "native",
    weightMode: "linear",
    timeSource: "local",
    clockOffsetMs: 0,
    clockRttMs: null,
    exchangeNowMs: Date.now(),
    quoteUpdatedAtMs: null,
    quoteLagMs: null,
    premiumUpdatedAtMs: null,
    premiumLagMs: null,
    latestClosedAtMs: null,
    premiumBarStartTs: null,
    pNowSource: "unavailable",
    isPremiumStale: false,
    awaitingPeriodData: false,
    latestSettledTimeMs: null,
    isSettled: false,
    settledFundingRate: null,
    settledFundingTime: null,
    isExpired: false,
    paramSources: {},
    lockedPeriod: null,
    ...extra,
  };
}

function computeIsExpired(tEndMs, exchangeNowMs, settled, twap, isProxy = false) {
  if (!Number.isFinite(tEndMs) || settled) return false;
  if (exchangeNowMs < tEndMs) return false;
  // Brief 60s grace window when all M native, non-degraded bars are closed while waiting for settlement record.
  if (twap?.isSamplingComplete && !twap?.dataDegraded && !isProxy && exchangeNowMs < tEndMs + 60000) return false;
  return true;
}

function pickLatestNumeric(samples) {
  let latestTs = -Infinity;
  let latestP = NaN;
  for (const s of samples) {
    if (Number.isFinite(s.ts) && Number.isFinite(s.p) && s.ts >= latestTs) {
      latestTs = s.ts;
      latestP = s.p;
    }
  }
  return Number.isFinite(latestP) ? latestP : NaN;
}

function resolvePremiumFreshness({
  twap,
  pNow,
  usedSource,
  liveQuoteTsMs = null,
  exchangeNowMs,
  isProxyFallback = false,
}) {
  const latestClosedAtMs =
    isValidEpochMs(twap?.latestClosedAtMs) ? twap.latestClosedAtMs : null;
  if (!Number.isFinite(pNow)) {
    return {
      pNowSource: "unavailable",
      premiumUpdatedAtMs: null,
      premiumLagMs: null,
      latestClosedAtMs,
      premiumBarStartTs: null,
      isPremiumStale: false,
    };
  }
  if (isProxyFallback) {
    return {
      pNowSource: "mark_index_proxy",
      premiumUpdatedAtMs: null,
      premiumLagMs: null,
      latestClosedAtMs,
      premiumBarStartTs: null,
      isPremiumStale: false,
    };
  }
  if (usedSource === "okx_fr_premium") {
    const validTs =
      isValidEpochMs(liveQuoteTsMs) &&
      isValidEpochMs(exchangeNowMs) &&
      liveQuoteTsMs <= exchangeNowMs;
    const premiumUpdatedAtMs = validTs ? liveQuoteTsMs : null;
    const premiumLagMs = validTs ? Math.max(0, Math.round(exchangeNowMs - liveQuoteTsMs)) : null;
    return {
      pNowSource: "live_provisional",
      premiumUpdatedAtMs,
      premiumLagMs,
      latestClosedAtMs,
      premiumBarStartTs: null,
      isPremiumStale: Number.isFinite(premiumLagMs) && premiumLagMs >= 65000,
    };
  }
  if (usedSource === "hl_ctx_premium") {
    return {
      pNowSource: "live_provisional",
      premiumUpdatedAtMs: null,
      premiumLagMs: null,
      latestClosedAtMs: null,
      premiumBarStartTs: null,
      isPremiumStale: false,
    };
  }
  if (usedSource === "twap_provisional") {
    const provTs = isValidEpochMs(twap?.provisionalTs) ? twap.provisionalTs : null;
    if (
      twap?.sampleTimeKind === "sample_ts" &&
      provTs !== null &&
      isValidEpochMs(exchangeNowMs) &&
      provTs <= exchangeNowMs
    ) {
      return {
        pNowSource: "live_provisional",
        premiumUpdatedAtMs: provTs,
        premiumLagMs: Math.max(0, Math.round(exchangeNowMs - provTs)),
        latestClosedAtMs,
        premiumBarStartTs: null,
        isPremiumStale: false,
      };
    }
    // Kline provisional bars have future close times and open times that do not represent last tick time.
    return {
      pNowSource: "live_provisional",
      premiumUpdatedAtMs: null,
      premiumLagMs: null,
      latestClosedAtMs,
      premiumBarStartTs: provTs,
      isPremiumStale: false,
    };
  }
  if (usedSource === "twap_series") {
    const closedValid =
      latestClosedAtMs !== null &&
      isValidEpochMs(exchangeNowMs) &&
      latestClosedAtMs <= exchangeNowMs;
    const premiumUpdatedAtMs = closedValid ? latestClosedAtMs : null;
    const premiumLagMs = closedValid
      ? Math.max(0, Math.round(exchangeNowMs - latestClosedAtMs))
      : null;
    const isStale = (twap?.trailingMissingCount || 0) > 0;
    return {
      pNowSource: isStale ? "stale_last_close" : "latest_confirmed",
      premiumUpdatedAtMs,
      premiumLagMs,
      latestClosedAtMs,
      premiumBarStartTs: null,
      isPremiumStale: isStale,
    };
  }
  return {
    pNowSource: "unavailable",
    premiumUpdatedAtMs: null,
    premiumLagMs: null,
    latestClosedAtMs,
    premiumBarStartTs: null,
    isPremiumStale: false,
  };
}

function computeAwaitingPeriodData(venueId, twap, pNow, isProxy, isSettled, isExpired) {
  if (isSettled || isExpired) return false;
  if (venueId === "hyperliquid") return !Number.isFinite(pNow) || twap?.dataSufficient === false;
  if (!twap) return true;
  if ((twap.observedCount || 0) > 0) return false;
  if (Number.isFinite(twap.provisionalPremium)) return false;
  // OKX native current-period fr.premium allows prediction at k=0 before first sample closes.
  if (venueId === "okx" && !isProxy && Number.isFinite(pNow) && (twap.expectedPastCount || 0) === 0) {
    return false;
  }
  return true;
}

function shouldQueryLatestSettled(options, tStartMs, tEndMs, exchangeNowMs) {
  const prevFundingTime = parseStrictFinite(options?.previousFundingTime);
  if (!Number.isFinite(prevFundingTime)) return false;
  // Only query latest settlement history when rolling into a newer period across a multi-period gap
  // or when >1h has elapsed since the previous settlement. Stale/overlapping cycles fail fast locally.
  if (Number.isFinite(tEndMs) && tEndMs <= prevFundingTime) return false;
  if (tStartMs < prevFundingTime - 60000) return false;
  return (
    tStartMs > prevFundingTime + 60000 ||
    exchangeNowMs - prevFundingTime > 3600000
  );
}

function buildStalePremiumNote(venueName, freshness) {
  if (!freshness?.isPremiumStale) return null;
  const lagText = Number.isFinite(freshness.premiumLagMs)
    ? ` ${Math.round(freshness.premiumLagMs / 1000)}s`
    : "";
  if (freshness.pNowSource === "stale_last_close") {
    return `${venueName} 溢价滞后${lagText}：当前沿用上次收盘溢价，已排除出确定性汇总`;
  }
  return `${venueName} 溢价数据滞后${lagText}，请留意时效性`;
}

// 1. Binance (Tier 1 native premiumIndexKlines; 1h=equal, >1h=linear)
async function getBinanceCatalog() {
  return getCached("binance", CATALOG_TTL_MS, async () => {
    const [ei, fi] = await Promise.all([
      fetchJson("https://fapi.binance.com/fapi/v1/exchangeInfo", { stage: "exchangeInfo" }),
      fetchJson("https://fapi.binance.com/fapi/v1/fundingInfo", { stage: "fundingInfo" }),
    ]);
    const fiMap = new Map();
    if (Array.isArray(fi)) {
      for (const item of fi) {
        fiMap.set(item.symbol, item);
      }
    }
    const trading = new Map();
    for (const s of ei.symbols || []) {
      if (s.status === "TRADING" && s.contractType === "PERPETUAL" && s.quoteAsset === "USDT") {
        trading.set(s.symbol, {
          symbol: s.symbol,
          baseAsset: s.baseAsset,
          fundingInfo: fiMap.get(s.symbol) || null,
        });
      }
    }
    return trading;
  });
}

async function fetchBinanceStyleKlinesPaginated(baseUrl, symbol, tStartMs, tEndMs, stage) {
  const rows = [];
  let cursorStart = tStartMs;
  for (let page = 0; page < 4; page++) {
    const url =
      `${baseUrl}?symbol=${encodeURIComponent(symbol)}&interval=1m` +
      `&startTime=${Math.floor(cursorStart)}&endTime=${Math.floor(tEndMs - 1)}&limit=1000`;
    const batch = await fetchJson(url, { stage });
    if (!Array.isArray(batch) || batch.length === 0) break;
    rows.push(...batch);
    if (batch.length < 1000) break;
    const lastOpen = parseStrictFinite(batch[batch.length - 1]?.[0]);
    if (!Number.isFinite(lastOpen) || lastOpen < cursorStart) break;
    cursorStart = lastOpen + 60000;
    if (cursorStart >= tEndMs) break;
  }
  return rows;
}

async function tryFetchBinanceStyleSettled(baseUrl, symbol, tStartMs, tEndMs) {
  try {
    const rows = await fetchJson(
      `${baseUrl}?symbol=${encodeURIComponent(symbol)}&startTime=${Math.floor(tStartMs)}&endTime=${Math.floor(tEndMs + 60000)}&limit=5`,
      { stage: "fundingRate" }
    );
    if (!Array.isArray(rows)) return null;
    for (const r of rows) {
      const ft = parseStrictFinite(r.fundingTime);
      const fr = parseStrictFinite(r.fundingRate);
      if (Number.isFinite(ft) && Number.isFinite(fr) && Math.abs(ft - tEndMs) <= 60000) {
        return { fundingTime: ft, fundingRate: fr };
      }
    }
    return null;
  } catch {
    return null;
  }
}

async function tryFetchBinanceStyleLatestSettledTime(baseUrl, symbol, maxTimeMs) {
  try {
    const rows = await fetchJson(
      `${baseUrl}?symbol=${encodeURIComponent(symbol)}&limit=5`,
      { stage: "fundingRate" }
    );
    if (!Array.isArray(rows)) return null;
    let latestFt = -Infinity;
    for (const r of rows) {
      const ft = parseStrictFinite(r?.fundingTime);
      if (Number.isFinite(ft) && ft <= maxTimeMs + 60000 && ft > latestFt) {
        latestFt = ft;
      }
    }
    return Number.isFinite(latestFt) ? latestFt : null;
  } catch {
    return null;
  }
}

async function fetchBinance(base, options = {}) {
  const meta = EXCHANGE_ORDER[0];
  const catalog = await getBinanceCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: symInfo } = match;
  const fi = symInfo.fundingInfo;
  const rawIv = fi ? parseStrictFinite(fi.fundingIntervalHours) : NaN;
  const hasValidIv = Number.isFinite(rawIv) && rawIv > 0;
  const rawMax = fi ? parseStrictFinite(fi.adjustedFundingRateCap) : NaN;
  const rawMin = fi ? parseStrictFinite(fi.adjustedFundingRateFloor) : NaN;
  const intervalHours = hasValidIv ? rawIv : 8;
  const fMax = Number.isFinite(rawMax) ? rawMax : 0.02;
  const fMin = Number.isFinite(rawMin) ? rawMin : -0.02;

  const [piWrap, bnClock] = await Promise.all([
    fetchJsonWithMeta(
      `https://fapi.binance.com/fapi/v1/premiumIndex?symbol=${encodeURIComponent(symbol)}`,
      { stage: "premiumIndex" }
    ),
    fetchVenueClock("binance", "https://fapi.binance.com/fapi/v1/time", (d) => d?.serverTime),
  ]);
  const { data: pi, httpDate, reqMidMs } = piWrap;
  const clock = bnClock.timeSource === "exchange-time" || bnClock.timeSource === "http-date"
    ? bnClock
    : resolveClockInfo(NaN, httpDate, reqMidMs);
  const { quoteUpdatedAtMs, quoteLagMs } = computeQuoteLagMs(pi?.time, clock.exchangeNowMs);
  const nextFundingTime = parseStrictFinite(pi?.nextFundingTime);
  if (!Number.isFinite(nextFundingTime)) {
    throw new Error("[premiumIndex] nextFundingTime 无效");
  }
  const rawInterest = parseStrictFinite(pi?.interestRate);
  const interest8h = Number.isFinite(rawInterest) ? rawInterest : DEFAULT_INTEREST_8H;
  const displayFundingRate = parseStrictFinite(pi?.lastFundingRate);
  const tEndMs = roundToMinuteMs(nextFundingTime);
  const tStartMs = tEndMs - intervalHours * 3600000;
  const weightMode = getWeightMode("binance", intervalHours);

  const kl = await fetchBinanceStyleKlinesPaginated(
    "https://fapi.binance.com/fapi/v1/premiumIndexKlines",
    symbol,
    tStartMs,
    tEndMs,
    "premiumIndexKlines"
  );

  const samples = (Array.isArray(kl) ? kl : [])
    .map((row) => ({
      ts: parseStrictFinite(row?.[0]),
      closeTimeMs: parseStrictFinite(row?.[6]),
      p: parseStrictFinite(row?.[4]),
    }))
    .filter((s) => Number.isFinite(s.ts) && Number.isFinite(s.p));

  const twap = computeWeightedPremiumState(samples, intervalHours, {
    tStartMs,
    weightMode,
    nowMs: clock.exchangeNowMs,
    windowMode: "start_inclusive",
    sampleTimeKind: "bar_open",
  });

  const seriesLatest = pickLatestNumeric(twap.series);
  const pNowSourceKey = Number.isFinite(twap.provisionalPremium)
    ? "twap_provisional"
    : Number.isFinite(seriesLatest)
      ? "twap_series"
      : "none";
  const pNow = pNowSourceKey === "twap_provisional"
    ? twap.provisionalPremium
    : pNowSourceKey === "twap_series"
      ? seriesLatest
      : NaN;
  const freshness = resolvePremiumFreshness({
    twap,
    pNow,
    usedSource: pNowSourceKey,
    exchangeNowMs: clock.exchangeNowMs,
  });

  let settled = null;
  let latestSettledTimeMs = null;
  if (Number.isFinite(tEndMs) && clock.exchangeNowMs >= tEndMs) {
    settled = await tryFetchBinanceStyleSettled(
      "https://fapi.binance.com/fapi/v1/fundingRate",
      symbol,
      tStartMs,
      tEndMs
    );
    if (settled && Number.isFinite(settled.fundingTime)) {
      latestSettledTimeMs = settled.fundingTime;
    }
  } else if (shouldQueryLatestSettled(options, tStartMs, tEndMs, clock.exchangeNowMs)) {
    latestSettledTimeMs = await tryFetchBinanceStyleLatestSettledTime(
      "https://fapi.binance.com/fapi/v1/fundingRate",
      symbol,
      clock.exchangeNowMs
    );
  }
  const isExpired = computeIsExpired(tEndMs, clock.exchangeNowMs, settled, twap, false);
  const awaitingPeriodData = computeAwaitingPeriodData(meta.id, twap, pNow, false, Boolean(settled), isExpired);

  const notes = [];
  if (!hasValidIv || !Number.isFinite(rawMax) || !Number.isFinite(rawMin)) {
    notes.push("未见于 fundingInfo 或字段缺失，按本地默认 8h / ±2% 处理");
  }
  if (weightMode === "equal") {
    notes.push("Binance 1h 官方按 5s 等权采样（M=720）；当前采用1m近似采样，实际结算可能因5s采样差异触及上下限。");
  }
  if (Number.isFinite(quoteLagMs) && quoteLagMs >= 15000) {
    notes.push(`Binance 行情更新滞后 ${Math.round(quoteLagMs / 1000)}s（未影响服务器倒计时）`);
  }
  const staleNote = buildStalePremiumNote(meta.name, freshness);
  if (staleNote) notes.push(staleNote);
  if (twap.filledCount > 0) {
    notes.push(`历史内部缺口已有限前向填充 ${twap.filledCount} 分钟`);
  }
  if (twap.pauseReason) {
    notes.push(twap.pauseReason);
  }

  return baseResult(meta, {
    contract: symbol,
    multiplier,
    intervalHours,
    weightMode,
    dataSource: "binance_premium_klines_1m",
    tStartMs,
    tEndMs,
    fMin,
    fMax,
    interest8h,
    displayFundingRate,
    displayFundingNote: "滚动N小时参考",
    pNow,
    twap,
    isHyperliquid: false,
    timeSource: clock.timeSource,
    clockOffsetMs: clock.clockOffsetMs,
    clockRttMs: clock.clockRttMs ?? null,
    exchangeNowMs: clock.exchangeNowMs,
    quoteUpdatedAtMs,
    quoteLagMs,
    ...freshness,
    awaitingPeriodData,
    latestSettledTimeMs,
    isSettled: Boolean(settled),
    settledFundingRate: settled ? settled.fundingRate : null,
    settledFundingTime: settled ? settled.fundingTime : null,
    isExpired,
    paramSources: {
      intervalHours: hasValidIv ? "fundingInfo" : "fallback_default",
      limits: Number.isFinite(rawMax) && Number.isFinite(rawMin) ? "fundingInfo" : "fallback_default",
      interest8h: Number.isFinite(rawInterest) ? "premiumIndex" : "fallback_default",
    },
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !Number.isFinite(rawMax) || !Number.isFinite(rawMin),
      minuteApprox1h: weightMode === "equal",
      delisted: false,
    },
  });
}

// 2. Bybit (Tier 1 native premium-index-price-kline, DESC order, LINEAR even for 1h!)
async function getBybitCatalog() {
  return getCached("bybit", CATALOG_TTL_MS, async () => {
    const map = new Map();
    let cursor = "";
    for (let page = 0; page < 4; page++) {
      const url =
        `https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000` +
        (cursor ? `&cursor=${encodeURIComponent(cursor)}` : "");
      const res = await fetchJson(url, { stage: "instruments-info" });
      if (res.retCode !== 0) {
        throw new Error(`[instruments-info] ${res.retMsg || "Bybit instruments-info error"}`);
      }
      const list = res.result?.list || [];
      for (const item of list) {
        if (item.status === "Trading" && item.contractType === "LinearPerpetual" && item.quoteCoin === "USDT") {
          map.set(item.symbol, item);
        }
      }
      cursor = res.result?.nextPageCursor || "";
      if (!cursor) break;
    }
    return map;
  });
}

async function fetchBybitKlinesPaginated(symbol, tStartMs, tEndMs) {
  const rows = [];
  let cursorEnd = tEndMs - 1;
  for (let page = 0; page < 4; page++) {
    const url =
      `https://api.bybit.com/v5/market/premium-index-price-kline?category=linear&symbol=${encodeURIComponent(symbol)}` +
      `&interval=1&start=${Math.floor(tStartMs)}&end=${Math.floor(cursorEnd)}&limit=1000`;
    const klRes = await fetchJson(url, { stage: "premium-index-price-kline" });
    if (klRes.retCode !== 0) {
      throw new Error(`[premium-index-price-kline] ${klRes.retMsg || "Bybit kline error"}`);
    }
    const batch = klRes.result?.list || [];
    if (batch.length === 0) break;
    rows.push(...batch);
    if (batch.length < 1000) break;
    const oldest = Math.min(...batch.map((r) => parseStrictFinite(r?.[0])).filter(Number.isFinite));
    if (!Number.isFinite(oldest) || oldest <= tStartMs) break;
    cursorEnd = oldest - 1;
  }
  return rows;
}

async function tryFetchBybitHistory(symbol, tEndMs, maxTimeMs) {
  try {
    const res = await fetchJson(
      `https://api.bybit.com/v5/market/funding/history?category=linear&symbol=${encodeURIComponent(symbol)}&limit=3`,
      { stage: "funding-history" }
    );
    if (res.retCode !== 0) return { settled: null, latestSettledTimeMs: null };
    let settled = null;
    let latestFt = -Infinity;
    for (const r of res.result?.list || []) {
      const ft = parseStrictFinite(r.fundingRateTimestamp);
      const fr = parseStrictFinite(r.fundingRate);
      if (Number.isFinite(ft) && ft <= maxTimeMs + 60000 && ft > latestFt) {
        latestFt = ft;
      }
      if (!settled && Number.isFinite(ft) && Number.isFinite(fr) && Math.abs(ft - tEndMs) <= 60000) {
        settled = { fundingTime: ft, fundingRate: fr };
      }
    }
    return { settled, latestSettledTimeMs: Number.isFinite(latestFt) ? latestFt : null };
  } catch {
    return { settled: null, latestSettledTimeMs: null };
  }
}

async function fetchBybit(base, options = {}) {
  const meta = EXCHANGE_ORDER[1];
  const catalog = await getBybitCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: inst } = match;
  const rawIvMin = parseStrictFinite(inst.fundingInterval);
  const hasValidIvMin = Number.isFinite(rawIvMin) && rawIvMin > 0;
  const rawMax = parseStrictFinite(inst.upperFundingRate);
  const rawMin = parseStrictFinite(inst.lowerFundingRate);
  const intervalHours = hasValidIvMin ? rawIvMin / 60 : 8;
  const fMax = Number.isFinite(rawMax) ? rawMax : 0.02;
  const fMin = Number.isFinite(rawMin) ? rawMin : -0.02;

  const { data: tkRes, httpDate, reqMidMs } = await fetchJsonWithMeta(
    `https://api.bybit.com/v5/market/tickers?category=linear&symbol=${encodeURIComponent(symbol)}`,
    { stage: "tickers" }
  );
  if (tkRes.retCode !== 0 || !tkRes.result?.list?.length) {
    throw new Error(`[tickers] ${tkRes.retMsg || "Bybit ticker empty"}`);
  }
  const clock = resolveClockInfo(tkRes?.time, httpDate, reqMidMs);
  const tk = tkRes.result.list[0];
  const displayFundingRate = parseStrictFinite(tk.fundingRate);
  const rawNextFunding = parseStrictFinite(tk.nextFundingTime);
  if (!Number.isFinite(rawNextFunding)) {
    throw new Error("[tickers] nextFundingTime 无效");
  }
  const tEndMs = roundToMinuteMs(rawNextFunding);
  const tStartMs = tEndMs - intervalHours * 3600000;
  const weightMode = getWeightMode("bybit", intervalHours); // always linear

  const rows = await fetchBybitKlinesPaginated(symbol, tStartMs, tEndMs);
  // Critical: Bybit returns descending order; sort ascending by timestamp.
  const samples = rows
    .map((row) => ({ ts: parseStrictFinite(row?.[0]), p: parseStrictFinite(row?.[4]) }))
    .filter((s) => Number.isFinite(s.ts) && Number.isFinite(s.p))
    .sort((a, b) => a.ts - b.ts);

  const twap = computeWeightedPremiumState(samples, intervalHours, {
    tStartMs,
    weightMode,
    nowMs: clock.exchangeNowMs,
    windowMode: "start_inclusive",
    sampleTimeKind: "bar_open",
  });
  const seriesLatest = pickLatestNumeric(twap.series);
  const pNowSourceKey = Number.isFinite(twap.provisionalPremium)
    ? "twap_provisional"
    : Number.isFinite(seriesLatest)
      ? "twap_series"
      : "none";
  const pNow = pNowSourceKey === "twap_provisional"
    ? twap.provisionalPremium
    : pNowSourceKey === "twap_series"
      ? seriesLatest
      : NaN;
  const freshness = resolvePremiumFreshness({
    twap,
    pNow,
    usedSource: pNowSourceKey,
    exchangeNowMs: clock.exchangeNowMs,
  });

  let settled = null;
  let latestSettledTimeMs = null;
  if (
    (Number.isFinite(tEndMs) && clock.exchangeNowMs >= tEndMs) ||
    shouldQueryLatestSettled(options, tStartMs, tEndMs, clock.exchangeNowMs)
  ) {
    const hist = await tryFetchBybitHistory(symbol, tEndMs, clock.exchangeNowMs);
    settled = clock.exchangeNowMs >= tEndMs ? hist.settled : null;
    latestSettledTimeMs = hist.latestSettledTimeMs;
  }
  const isExpired = computeIsExpired(tEndMs, clock.exchangeNowMs, settled, twap, false);
  const awaitingPeriodData = computeAwaitingPeriodData(meta.id, twap, pNow, false, Boolean(settled), isExpired);

  const notes = [
    "Bybit 公开 API 不返回单合约基准利率，默认按 0.01%/8h 计算；零利率例外合约请以官方帮助中心为准",
  ];
  const staleNote = buildStalePremiumNote(meta.name, freshness);
  if (staleNote) notes.push(staleNote);
  if (twap.filledCount > 0) {
    notes.push(`历史内部缺口已有限前向填充 ${twap.filledCount} 分钟`);
  }
  if (twap.pauseReason) {
    notes.push(twap.pauseReason);
  }

  return baseResult(meta, {
    contract: symbol,
    multiplier,
    intervalHours,
    weightMode,
    dataSource: "bybit_premium_kline_1m",
    tStartMs,
    tEndMs,
    fMin,
    fMax,
    interest8h: DEFAULT_INTEREST_8H,
    displayFundingRate,
    displayFundingNote: "平台实时预测",
    pNow,
    twap,
    isHyperliquid: false,
    timeSource: clock.timeSource,
    clockOffsetMs: clock.clockOffsetMs,
    exchangeNowMs: clock.exchangeNowMs,
    ...freshness,
    awaitingPeriodData,
    latestSettledTimeMs,
    isSettled: Boolean(settled),
    settledFundingRate: settled ? settled.fundingRate : null,
    settledFundingTime: settled ? settled.fundingTime : null,
    isExpired,
    paramSources: {
      intervalHours: hasValidIvMin ? "instruments-info" : "fallback_default",
      limits: Number.isFinite(rawMax) && Number.isFinite(rawMin) ? "instruments-info" : "fallback_default",
      interest8h: "fallback_default_0.01pct",
    },
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !Number.isFinite(rawMax) || !Number.isFinite(rawMin),
      delisted: false,
    },
  });
}

// 3. Aster (Tier 1 native premiumIndexKlines, Binance-isomorphic; 1h=equal, >1h=linear)
async function getAsterCatalog() {
  return getCached("aster", CATALOG_TTL_MS, async () => {
    const [fi, ei] = await Promise.all([
      fetchJson("https://fapi.asterdex.com/fapi/v1/fundingInfo", { stage: "fundingInfo" }),
      fetchJson("https://fapi.asterdex.com/fapi/v1/exchangeInfo", { stage: "exchangeInfo" }).catch(() => ({ symbols: [] })),
    ]);
    const map = new Map();
    const tradingSet = new Set();
    for (const s of ei.symbols || []) {
      if (s.status === "TRADING" && s.contractType === "PERPETUAL" && s.quoteAsset === "USDT") {
        tradingSet.add(s.symbol);
      }
    }
    if (Array.isArray(fi)) {
      for (const item of fi) {
        if (tradingSet.size === 0 || tradingSet.has(item.symbol)) {
          map.set(item.symbol, item);
        }
      }
    }
    for (const sym of tradingSet) {
      if (!map.has(sym)) {
        map.set(sym, null);
      }
    }
    return map;
  });
}

async function fetchAster(base, options = {}) {
  const meta = EXCHANGE_ORDER[2];
  const catalog = await getAsterCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: fi } = match;
  const rawIv = fi ? parseStrictFinite(fi.fundingIntervalHours) : NaN;
  const hasValidIv = Number.isFinite(rawIv) && rawIv > 0;
  const rawMax = fi ? parseStrictFinite(fi.fundingFeeCap ?? fi.adjustedFundingRateCap) : NaN;
  const rawMin = fi ? parseStrictFinite(fi.fundingFeeFloor ?? fi.adjustedFundingRateFloor) : NaN;
  const intervalHours = hasValidIv ? rawIv : 8;
  const fMax = Number.isFinite(rawMax) ? rawMax : 0.02;
  const fMin = Number.isFinite(rawMin) ? rawMin : -0.02;

  const [piWrap, asClock] = await Promise.all([
    fetchJsonWithMeta(
      `https://fapi.asterdex.com/fapi/v1/premiumIndex?symbol=${encodeURIComponent(symbol)}`,
      { stage: "premiumIndex" }
    ),
    fetchVenueClock("aster", "https://fapi.asterdex.com/fapi/v1/time", (d) => d?.serverTime),
  ]);
  const { data: pi, httpDate, reqMidMs } = piWrap;
  const clock = asClock.timeSource === "exchange-time" || asClock.timeSource === "http-date"
    ? asClock
    : resolveClockInfo(NaN, httpDate, reqMidMs);
  const { quoteUpdatedAtMs, quoteLagMs } = computeQuoteLagMs(pi?.time, clock.exchangeNowMs);
  const nextFundingTime = parseStrictFinite(pi?.nextFundingTime);
  if (!Number.isFinite(nextFundingTime)) {
    throw new Error("[premiumIndex] nextFundingTime 无效");
  }
  const rawPiInterest = parseStrictFinite(pi?.interestRate);
  const rawFiInterest = fi ? parseStrictFinite(fi.interestRate) : NaN;
  const interest8h = Number.isFinite(rawPiInterest)
    ? rawPiInterest
    : Number.isFinite(rawFiInterest)
      ? rawFiInterest
      : DEFAULT_INTEREST_8H;
  const displayFundingRate = parseStrictFinite(pi?.lastFundingRate);
  const tEndMs = roundToMinuteMs(nextFundingTime);
  const tStartMs = tEndMs - intervalHours * 3600000;
  const weightMode = getWeightMode("aster", intervalHours);

  const kl = await fetchBinanceStyleKlinesPaginated(
    "https://fapi.asterdex.com/fapi/v1/premiumIndexKlines",
    symbol,
    tStartMs,
    tEndMs,
    "premiumIndexKlines"
  );
  const samples = (Array.isArray(kl) ? kl : [])
    .map((row) => ({
      ts: parseStrictFinite(row?.[0]),
      closeTimeMs: parseStrictFinite(row?.[6]),
      p: parseStrictFinite(row?.[4]),
    }))
    .filter((s) => Number.isFinite(s.ts) && Number.isFinite(s.p));

  const twap = computeWeightedPremiumState(samples, intervalHours, {
    tStartMs,
    weightMode,
    nowMs: clock.exchangeNowMs,
    windowMode: "start_inclusive",
    sampleTimeKind: "bar_open",
  });
  const seriesLatest = pickLatestNumeric(twap.series);
  const pNowSourceKey = Number.isFinite(twap.provisionalPremium)
    ? "twap_provisional"
    : Number.isFinite(seriesLatest)
      ? "twap_series"
      : "none";
  const pNow = pNowSourceKey === "twap_provisional"
    ? twap.provisionalPremium
    : pNowSourceKey === "twap_series"
      ? seriesLatest
      : NaN;
  const freshness = resolvePremiumFreshness({
    twap,
    pNow,
    usedSource: pNowSourceKey,
    exchangeNowMs: clock.exchangeNowMs,
  });

  let settled = null;
  let latestSettledTimeMs = null;
  if (Number.isFinite(tEndMs) && clock.exchangeNowMs >= tEndMs) {
    settled = await tryFetchBinanceStyleSettled(
      "https://fapi.asterdex.com/fapi/v1/fundingRate",
      symbol,
      tStartMs,
      tEndMs
    );
    if (settled && Number.isFinite(settled.fundingTime)) {
      latestSettledTimeMs = settled.fundingTime;
    }
  } else if (shouldQueryLatestSettled(options, tStartMs, tEndMs, clock.exchangeNowMs)) {
    latestSettledTimeMs = await tryFetchBinanceStyleLatestSettledTime(
      "https://fapi.asterdex.com/fapi/v1/fundingRate",
      symbol,
      clock.exchangeNowMs
    );
  }
  const isExpired = computeIsExpired(tEndMs, clock.exchangeNowMs, settled, twap, false);
  const awaitingPeriodData = computeAwaitingPeriodData(meta.id, twap, pNow, false, Boolean(settled), isExpired);

  const notes = [];
  if (!hasValidIv || !Number.isFinite(rawMax) || !Number.isFinite(rawMin)) {
    notes.push("未见于 fundingInfo 或字段缺失，按本地默认 8h / ±2% 处理");
  }
  if (weightMode === "equal") {
    notes.push("Aster 1h 官方按 5s 等权采样（M=720）；当前采用1m近似采样，实际结算可能因5s采样差异触及上下限。");
  }
  if (Number.isFinite(quoteLagMs) && quoteLagMs >= 15000) {
    notes.push(`Aster 行情更新滞后 ${Math.round(quoteLagMs / 1000)}s（未影响服务器倒计时）`);
  }
  const staleNote = buildStalePremiumNote(meta.name, freshness);
  if (staleNote) notes.push(staleNote);
  if (twap.filledCount > 0) {
    notes.push(`历史内部缺口已有限前向填充 ${twap.filledCount} 分钟`);
  }
  if (twap.pauseReason) {
    notes.push(twap.pauseReason);
  }

  return baseResult(meta, {
    contract: symbol,
    multiplier,
    intervalHours,
    weightMode,
    dataSource: "aster_premium_klines_1m",
    tStartMs,
    tEndMs,
    fMin,
    fMax,
    interest8h,
    displayFundingRate,
    displayFundingNote: "滚动N小时参考",
    pNow,
    twap,
    isHyperliquid: false,
    timeSource: clock.timeSource,
    clockOffsetMs: clock.clockOffsetMs,
    clockRttMs: clock.clockRttMs ?? null,
    exchangeNowMs: clock.exchangeNowMs,
    quoteUpdatedAtMs,
    quoteLagMs,
    ...freshness,
    awaitingPeriodData,
    latestSettledTimeMs,
    isSettled: Boolean(settled),
    settledFundingRate: settled ? settled.fundingRate : null,
    settledFundingTime: settled ? settled.fundingTime : null,
    isExpired,
    paramSources: {
      intervalHours: hasValidIv ? "fundingInfo" : "fallback_default",
      limits: Number.isFinite(rawMax) && Number.isFinite(rawMin) ? "fundingInfo" : "fallback_default",
      interest8h: Number.isFinite(rawPiInterest)
        ? "premiumIndex"
        : Number.isFinite(rawFiInterest)
          ? "fundingInfo"
          : "fallback_default",
    },
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !Number.isFinite(rawMax) || !Number.isFinite(rawMin),
      minuteApprox1h: weightMode === "equal",
      delisted: false,
    },
  });
}

// 4. OKX (Tier 2 native premium-history primary; non-silent Mark-Index fallback)
function isOkxMissingInstrument(res) {
  if (!res || typeof res !== "object") return false;
  if (res.code === "0") {
    return !Array.isArray(res.data) || res.data.length === 0;
  }
  if (res.code === "51001") return true;
  const msg = String(res.msg || "");
  return /doesn't exist|not exist|not found/i.test(msg);
}

async function getOkxCatalog() {
  return getCached("okx", CATALOG_TTL_MS, async () => {
    const res = await fetchJson("https://www.okx.com/api/v5/public/instruments?instType=SWAP", {
      stage: "instruments",
    });
    if (res.code !== "0") {
      throw new Error(`[instruments] ${res.msg || `OKX instruments error (${res.code})`}`);
    }
    const map = new Map();
    for (const item of res.data || []) {
      if (item.state === "live" && item.instId.endsWith("-USDT-SWAP")) {
        map.set(item.instId, item);
      }
    }
    return map;
  });
}

async function fetchOkxPremiumHistoryPaginated(instId, tStartMs, maxPages = 12) {
  const byRawTs = new Map();
  let after = "";
  for (let page = 0; page < maxPages; page++) {
    const url =
      `https://www.okx.com/api/v5/public/premium-history?instId=${encodeURIComponent(instId)}&limit=100` +
      (after ? `&after=${encodeURIComponent(after)}` : "");
    const res = await fetchJson(url, { stage: "premium-history" });
    if (res.code !== "0") {
      throw new Error(`[premium-history] ${res.msg || `OKX premium-history error (${res.code})`}`);
    }
    const rows = Array.isArray(res.data) ? res.data : [];
    if (rows.length === 0) break;
    let oldest = Infinity;
    for (const row of rows) {
      const rawTs = parseStrictFinite(row?.ts);
      const prem = parseStrictFinite(row?.premium);
      if (Number.isFinite(rawTs) && Number.isFinite(prem)) {
        // Keep exact raw timestamp for deduplication; flooring happens inside computeWeightedPremiumState.
        byRawTs.set(rawTs, { ts: rawTs, p: prem });
        if (rawTs < oldest) oldest = rawTs;
      }
    }
    if (!Number.isFinite(oldest) || oldest <= tStartMs) break;
    if (String(oldest) === after) break; // guard against non-advancing cursor
    after = String(oldest);
  }
  return Array.from(byRawTs.values()).sort((a, b) => a.ts - b.ts);
}

async function fetchOkxCandlesPaginated(endpoint, instId, tStartMs, maxPages = 3) {
  const stage = endpoint === "mark-price-candles" ? "mark-candles" : "index-candles";
  const out = new Map();
  let after = "";
  for (let page = 0; page < maxPages; page++) {
    const url =
      `https://www.okx.com/api/v5/market/${endpoint}?instId=${encodeURIComponent(instId)}&bar=1m&limit=300` +
      (after ? `&after=${encodeURIComponent(after)}` : "");
    const res = await fetchJson(url, { stage });
    if (res.code !== "0") {
      throw new Error(`[${stage}] ${res.msg || `OKX ${endpoint} error (${res.code})`}`);
    }
    const rows = res.data || [];
    if (rows.length === 0) break;
    let oldest = Infinity;
    for (const row of rows) {
      if (!Array.isArray(row) || row.length < 5) continue;
      const rawTs = parseStrictFinite(row[0]);
      const close = parseStrictFinite(row[4]);
      if (!Number.isFinite(rawTs) || !Number.isFinite(close)) continue;
      const ts = floorToMinuteMs(rawTs);
      // OKX mark-price-candles & index-candles return 6 cols: [ts, o, h, l, c, confirm].
      // confirm is at row[5]: "1"=confirmed closed, "0"=unconfirmed; malformed/missing stays null for strict time-boundary check.
      const rawConfirm = row.length >= 6 && row[5] !== null && row[5] !== undefined ? String(row[5]).trim() : "";
      const confirmed = rawConfirm === "1" ? true : rawConfirm === "0" ? false : null;
      out.set(ts, { p: close, confirmed });
      if (ts < oldest) oldest = ts;
    }
    if (!Number.isFinite(oldest) || oldest <= tStartMs) break;
    if (String(oldest) === after) break;
    after = String(oldest);
  }
  return out;
}

async function fetchOkx(base, options = {}) {
  const meta = EXCHANGE_ORDER[3];
  const directInstId = `${base}-USDT-SWAP`;
  let instId = directInstId;
  let multiplier = "1";
  let fr = null;
  let httpDate = null;

  const directWrap = await fetchJsonWithMeta(
    `https://www.okx.com/api/v5/public/funding-rate?instId=${encodeURIComponent(directInstId)}`,
    { stage: "funding-rate" }
  );
  const directRes = directWrap.data;
  httpDate = directWrap.httpDate;
  let reqMidMs = directWrap.reqMidMs;

  if (directRes && directRes.code === "0" && Array.isArray(directRes.data) && directRes.data.length > 0) {
    fr = directRes.data[0];
  } else if (isOkxMissingInstrument(directRes)) {
    const catalog = await getOkxCatalog();
    const candidates = MULTIPLIERS.map((m) => ({
      symbol: `${m}${base}-USDT-SWAP`,
      multiplier: m || "1",
    }));
    const match = pickFromMap(catalog, candidates);
    if (!match) {
      return baseResult(meta, { status: "unlisted" });
    }
    instId = match.symbol;
    multiplier = match.multiplier;
    const frWrap = await fetchJsonWithMeta(
      `https://www.okx.com/api/v5/public/funding-rate?instId=${encodeURIComponent(instId)}`,
      { stage: "funding-rate" }
    );
    httpDate = frWrap.httpDate;
    reqMidMs = frWrap.reqMidMs;
    const frRes = frWrap.data;
    if (frRes.code !== "0" || !frRes.data?.length) {
      throw new Error(`[funding-rate] ${frRes.msg || "OKX funding-rate empty"}`);
    }
    fr = frRes.data[0];
  } else {
    const code = directRes?.code ?? "unknown";
    throw new Error(`[funding-rate] ${directRes?.msg || `OKX funding-rate error (code ${code})`}`);
  }

  // Never treat fr.ts (quote update timestamp) as exchange clock; calibrate via /api/v5/public/time RTT midpoint.
  const clock = await fetchVenueClock(
    "okx",
    "https://www.okx.com/api/v5/public/time",
    (d) => (d?.code === "0" ? d?.data?.[0]?.ts : NaN),
    httpDate,
    reqMidMs
  );
  const { quoteUpdatedAtMs, quoteLagMs } = computeQuoteLagMs(fr?.ts, clock.exchangeNowMs);
  const indexId = instId.replace(/-SWAP$/, "");
  const fundingTime = parseStrictFinite(fr.fundingTime);
  if (!Number.isFinite(fundingTime)) {
    throw new Error("[funding-rate] fundingTime 无效");
  }
  const nextFundingTime = parseStrictFinite(fr.nextFundingTime);
  const prevFundingTime = parseStrictFinite(fr.prevFundingTime);
  const hasPrevIv = Number.isFinite(fundingTime) && Number.isFinite(prevFundingTime) && fundingTime > prevFundingTime;
  const hasNextIv = Number.isFinite(nextFundingTime) && Number.isFinite(fundingTime) && nextFundingTime > fundingTime;
  const rawInterval = hasPrevIv
    ? (fundingTime - prevFundingTime) / 3600000
    : hasNextIv
      ? (nextFundingTime - fundingTime) / 3600000
      : NaN;
  const intervalHours = Number.isFinite(rawInterval) && rawInterval > 0
    ? Math.max(1, Math.round(rawInterval * 100) / 100)
    : 8;
  const okxIntervalSource = !Number.isFinite(rawInterval) || rawInterval <= 0
    ? "fallback_default"
    : hasPrevIv
      ? "funding-rate-prev"
      : "funding-rate-next";
  const tEndMs = roundToMinuteMs(fundingTime);
  const tStartMs = tEndMs - intervalHours * 3600000;
  const isNextPeriod = fr.method === "next_period";
  const formulaType = fr.formulaType || "unknown";
  const rawMin = parseStrictFinite(fr.minFundingRate);
  const rawMax = parseStrictFinite(fr.maxFundingRate);
  const rawInterest = parseStrictFinite(fr.interestRate);
  const fMin = Number.isFinite(rawMin) ? rawMin : -0.01;
  const fMax = Number.isFinite(rawMax) ? rawMax : 0.01;
  const interest8h = Number.isFinite(rawInterest) ? rawInterest : DEFAULT_INTEREST_8H;

  let samples = [];
  let dataSource = "okx_premium_history";
  let isDegraded = false;
  let isProxy = false;
  let degradedReason = null;
  let tierLabel = meta.tierLabel;
  let precisionLevel = "medium";

  try {
    samples = await fetchOkxPremiumHistoryPaginated(instId, tStartMs, 12);
    if (samples.length === 0 && clock.exchangeNowMs - tStartMs >= 60000) {
      throw new Error("[premium-history] 返回为空");
    }
  } catch (err) {
    // Non-silent fallback to Mark-Index proxy
    isDegraded = true;
    isProxy = true;
    dataSource = "okx_mark_index_proxy";
    degradedReason = err?.message ? String(err.message) : "premium-history 不可用";
    tierLabel = "降级·Mark-Index";
    precisionLevel = "low";
    const okxFallbackPages = Math.max(3, Math.ceil((intervalHours * 60) / 280) + 1);
    const [markMap, indexMap] = await Promise.all([
      fetchOkxCandlesPaginated("mark-price-candles", instId, tStartMs, okxFallbackPages),
      fetchOkxCandlesPaginated("index-candles", indexId, tStartMs, okxFallbackPages),
    ]);
    samples = alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs, "start_inclusive");
  }

  const twap = computeWeightedPremiumState(samples, intervalHours, {
    tStartMs,
    weightMode: "linear",
    nowMs: clock.exchangeNowMs,
    windowMode: "start_inclusive",
    sampleTimeKind: isProxy ? "bar_open" : "sample_ts",
  });

  // Pause prediction on legacy formulaType="noRate" whose rules are not verified in this engine.
  const isUnsupportedFormula = formulaType === "noRate";
  if (isUnsupportedFormula) {
    twap.dataSufficient = false;
    twap.pauseReason = "OKX formulaType = noRate（旧版规则未在本工具中验证），已暂停预测";
  }

  const liveFrPrem = parseStrictFinite(fr.premium);
  const seriesLatest = pickLatestNumeric(twap.series);
  const pNowSourceKey = Number.isFinite(liveFrPrem)
    ? "okx_fr_premium"
    : Number.isFinite(twap.provisionalPremium)
      ? "twap_provisional"
      : Number.isFinite(seriesLatest)
        ? "twap_series"
        : "none";
  const pNow = pNowSourceKey === "okx_fr_premium"
    ? liveFrPrem
    : pNowSourceKey === "twap_provisional"
      ? twap.provisionalPremium
      : pNowSourceKey === "twap_series"
        ? seriesLatest
        : NaN;
  const freshness = resolvePremiumFreshness({
    twap,
    pNow,
    usedSource: pNowSourceKey,
    liveQuoteTsMs: quoteUpdatedAtMs,
    exchangeNowMs: clock.exchangeNowMs,
  });

  const lockedPeriod = isNextPeriod
    ? {
        fundingTime: tEndMs,
        fundingRate: parseStrictFinite(fr.fundingRate),
        nextFundingTime: Number.isFinite(nextFundingTime) ? roundToMinuteMs(nextFundingTime) : null,
        note: "下节点费率已锁定，情景推演不影响该已固定费率",
      }
    : null;

  // Confirm settled status strictly when exchange confirms matching fundingTime.
  // Never match a prior locked next_period node as settled for the predicted cycle.
  let isSettled = false;
  let settledFundingRate = null;
  let settledFundingTime = null;
  let latestSettledTimeMs = null;
  if (
    !isNextPeriod &&
    fr.settState === "settled" &&
    Number.isFinite(prevFundingTime) &&
    Number.isFinite(parseStrictFinite(fr.settFundingRate)) &&
    Math.abs(prevFundingTime - tEndMs) <= 60000
  ) {
    isSettled = true;
    settledFundingRate = parseStrictFinite(fr.settFundingRate);
    settledFundingTime = prevFundingTime;
    latestSettledTimeMs = prevFundingTime;
  } else if (
    (!isNextPeriod && Number.isFinite(tEndMs) && clock.exchangeNowMs >= tEndMs) ||
    shouldQueryLatestSettled(options, tStartMs, tEndMs, clock.exchangeNowMs)
  ) {
    try {
      const hRes = await fetchJson(
        `https://www.okx.com/api/v5/public/funding-rate-history?instId=${encodeURIComponent(instId)}&limit=3`,
        { stage: "funding-rate-history" }
      );
      if (hRes.code === "0") {
        let latestFt = -Infinity;
        for (const r of hRes.data || []) {
          const ft = parseStrictFinite(r.fundingTime);
          const rate = parseStrictFinite(r.realizedRate ?? r.fundingRate);
          if (Number.isFinite(ft) && ft <= clock.exchangeNowMs + 60000 && ft > latestFt) {
            latestFt = ft;
          }
          if (!isNextPeriod && !isSettled && clock.exchangeNowMs >= tEndMs && Number.isFinite(ft) && Number.isFinite(rate) && Math.abs(ft - tEndMs) <= 60000) {
            isSettled = true;
            settledFundingRate = rate;
            settledFundingTime = ft;
          }
        }
        if (Number.isFinite(latestFt)) latestSettledTimeMs = latestFt;
      }
    } catch {
      // ignore optional settled check error
    }
  }
  const isExpired = computeIsExpired(tEndMs, clock.exchangeNowMs, isSettled, twap, isProxy);
  const awaitingPeriodData = isUnsupportedFormula
    ? false
    : computeAwaitingPeriodData(meta.id, twap, pNow, isProxy, isSettled, isExpired);

  const notes = [];
  if (isDegraded) {
    notes.push(`数据源已降级为 Mark-Index 代理（原因：${degradedReason}），低精度估算不可确认锁定`);
  }
  if (formulaType === "noRate") {
    notes.push("OKX formulaType = noRate（旧版规则未在本工具中验证），已暂停预测，请仅参考平台实时显示");
  }
  if (Number.isFinite(quoteLagMs) && quoteLagMs >= 15000) {
    notes.push(`OKX 行情更新滞后 ${Math.round(quoteLagMs / 1000)}s（倒计时仍以服务器时钟为准）`);
  }
  const staleNote = buildStalePremiumNote(meta.name, freshness);
  if (staleNote) notes.push(staleNote);
  if (isNextPeriod) {
    notes.push("OKX method = next_period：下节点费率已固定，情景推演仅作用于后续可预测节点，不改变已锁定费率");
  }
  if (twap.filledCount > 0) {
    notes.push(`历史内部缺口已有限前向填充 ${twap.filledCount} 分钟`);
  }
  if (twap.duplicateCount > 0) {
    notes.push(`原生溢价同分钟去重 ${twap.duplicateCount} 条（取最新时间戳）`);
  }
  if (twap.pauseReason) {
    notes.push(twap.pauseReason);
  }

  return baseResult(meta, {
    tierLabel,
    contract: instId,
    multiplier,
    intervalHours,
    weightMode: "linear",
    dataSource,
    isDegraded,
    isProxy,
    degradedReason,
    precisionLevel,
    formulaType,
    okxMethod: fr.method || "unknown",
    lockedPeriod,
    tStartMs,
    tEndMs,
    fMin,
    fMax,
    interest8h,
    displayFundingRate: parseStrictFinite(fr.fundingRate),
    displayFundingNote: isNextPeriod ? "下节点已锁定" : "平台实时预测",
    pNow,
    twap,
    isHyperliquid: false,
    timeSource: clock.timeSource,
    clockOffsetMs: clock.clockOffsetMs,
    clockRttMs: clock.clockRttMs ?? null,
    exchangeNowMs: clock.exchangeNowMs,
    quoteUpdatedAtMs,
    quoteLagMs,
    ...freshness,
    awaitingPeriodData,
    latestSettledTimeMs,
    isSettled,
    settledFundingRate,
    settledFundingTime,
    isExpired,
    paramSources: {
      intervalHours: okxIntervalSource,
      limits: Number.isFinite(rawMin) && Number.isFinite(rawMax) ? "funding-rate" : "fallback_default",
      interest8h: Number.isFinite(rawInterest) ? "funding-rate" : "fallback_default",
    },
    notes,
    flags: {
      okxNextPeriod: isNextPeriod,
      unsupportedFormula: isUnsupportedFormula,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !Number.isFinite(rawMin) || !Number.isFinite(rawMax),
      delisted: false,
    },
  });
}

// 5. Gate (Tier 2 native premium_index; seconds timestamp; start < ts <= end; interest_rate / 3)
async function getGateCatalog() {
  return getCached("gate", CATALOG_TTL_MS, async () => {
    const list = await fetchJson("https://api.gateio.ws/api/v4/futures/usdt/contracts", { stage: "contracts" });
    const map = new Map();
    for (const item of Array.isArray(list) ? list : []) {
      if (item.status === "trading" && !item.in_delisting && item.name.endsWith("_USDT")) {
        map.set(item.name, item);
      }
    }
    return map;
  });
}

async function fetchGatePremiumIndexPaginated(pair, tStartMs, toMs) {
  const out = [];
  const startSec = Math.floor(tStartMs / 1000);
  const endSec = Math.max(startSec, Math.floor(toMs / 1000));
  let curFrom = startSec;
  for (let page = 0; page < 4; page++) {
    const curTo = Math.min(endSec, curFrom + 999 * 60);
    // Gate premium_index returns max 100 rows if limit is omitted even with from/to.
    const url =
      `https://api.gateio.ws/api/v4/futures/usdt/premium_index?contract=${encodeURIComponent(pair)}` +
      `&interval=1m&from=${curFrom}&to=${curTo}&limit=1000`;
    const rows = await fetchJson(url, { stage: "premium_index" });
    if (Array.isArray(rows)) {
      for (const r of rows) {
        const tSec = parseStrictFinite(r?.t);
        const c = parseStrictFinite(r?.c);
        if (Number.isFinite(tSec) && Number.isFinite(c)) {
          out.push({ ts: tSec * 1000, p: c });
        }
      }
    }
    if (curTo >= endSec) break;
    curFrom = curTo + 60;
  }
  return out;
}

async function fetchGate(base, options = {}) {
  const meta = EXCHANGE_ORDER[4];
  const catalog = await getGateCatalog();
  const candidates = MULTIPLIERS.map((m) => ({
    symbol: `${m}${base}_USDT`,
    multiplier: m || "1",
  }));
  const match = pickFromMap(catalog, candidates);
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol: pair, multiplier } = match;
  const { data: ct, httpDate, reqMidMs } = await fetchJsonWithMeta(
    `https://api.gateio.ws/api/v4/futures/usdt/contracts/${encodeURIComponent(pair)}`,
    { stage: "contract-detail" }
  );
  const clock = resolveClockInfo(NaN, httpDate, reqMidMs);
  const rawIvSec = parseStrictFinite(ct.funding_interval);
  const hasValidIvSec = Number.isFinite(rawIvSec) && rawIvSec > 0;
  const intervalHours = hasValidIvSec ? rawIvSec / 3600 : 8;
  const nextApplySec = parseStrictFinite(ct.funding_next_apply);
  if (!Number.isFinite(nextApplySec)) {
    throw new Error("[contract-detail] funding_next_apply 无效");
  }
  const tEndMs = roundToMinuteMs(nextApplySec * 1000);
  const tStartMs = tEndMs - intervalHours * 3600000;
  const rawLimit = parseStrictFinite(ct.funding_rate_limit);
  const limit = Number.isFinite(rawLimit) ? Math.abs(rawLimit) : 0.02;
  const rawDailyInterest = parseStrictFinite(ct.interest_rate);
  const interest8h = Number.isFinite(rawDailyInterest) ? rawDailyInterest / 3 : DEFAULT_INTEREST_8H;

  let samples = [];
  let dataSource = "gate_premium_index_1m";
  let isDegraded = false;
  let isProxy = false;
  let degradedReason = null;
  let tierLabel = meta.tierLabel;
  let precisionLevel = "medium";

  const queryEndMs = Math.min(tEndMs, clock.exchangeNowMs);
  let rawSampleCount = 0;
  try {
    samples = await fetchGatePremiumIndexPaginated(pair, tStartMs, queryEndMs);
    rawSampleCount = samples.length;
    if (samples.length === 0 && clock.exchangeNowMs - tStartMs >= 60000) {
      throw new Error("[premium_index] 返回为空");
    }
  } catch (err) {
    // Non-silent fallback to Mark-Index proxy
    isDegraded = true;
    isProxy = true;
    dataSource = "gate_mark_index_proxy";
    degradedReason = err?.message ? String(err.message) : "premium_index 不可用";
    tierLabel = "降级·Mark-Index";
    precisionLevel = "low";
    const fromSec = Math.floor(tStartMs / 1000);
    const toSec = Math.floor(queryEndMs / 1000);
    const fetchGateFallbackCandles = async (contractName, stage) => {
      const rows = [];
      let curFrom = fromSec;
      for (let page = 0; page < 4; page++) {
        const curTo = Math.min(toSec, curFrom + 999 * 60);
        // Gate candlesticks forbids combining limit with from/to (HTTP 400 INVALID_PARAM_VALUE).
        const batch = await fetchJson(
          `https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=${encodeURIComponent(contractName)}&interval=1m&from=${curFrom}&to=${curTo}`,
          { stage }
        );
        if (Array.isArray(batch)) rows.push(...batch);
        if (curTo >= toSec) break;
        curFrom = curTo + 60;
      }
      return rows;
    };
    const [markRows, indexRows] = await Promise.all([
      fetchGateFallbackCandles(`mark_${pair}`, "mark-candles"),
      fetchGateFallbackCandles(`index_${pair}`, "index-candles"),
    ]);
    const markMap = new Map();
    for (const r of Array.isArray(markRows) ? markRows : []) {
      const ts = roundToMinuteMs(parseStrictFinite(r?.t) * 1000);
      const c = parseStrictFinite(r?.c);
      if (Number.isFinite(ts) && Number.isFinite(c)) markMap.set(ts, { p: c, confirmed: null });
    }
    const indexMap = new Map();
    for (const r of Array.isArray(indexRows) ? indexRows : []) {
      const ts = roundToMinuteMs(parseStrictFinite(r?.t) * 1000);
      const c = parseStrictFinite(r?.c);
      if (Number.isFinite(ts) && Number.isFinite(c)) indexMap.set(ts, { p: c, confirmed: null });
    }
    // Gate fallback mark/index candlesticks use candle START timestamps: start <= ts < end and ts + 60s <= nowMs.
    samples = alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs, "start_inclusive", 60000);
    rawSampleCount = samples.length;
  }

  // Native premium_index uses end-inclusive alignment (start < ts <= end); fallback candlesticks use start-inclusive ([start, end)).
  const gateWindowMode = isProxy ? "start_inclusive" : "end_inclusive";
  const twap = computeWeightedPremiumState(samples, intervalHours, {
    tStartMs,
    weightMode: "linear",
    nowMs: clock.exchangeNowMs,
    windowMode: gateWindowMode,
    sampleTimeKind: gateWindowMode === "end_inclusive" ? "bar_close" : "bar_open",
  });

  // Prefer latest native premium sample (provisional or latest observed).
  const seriesLatest = pickLatestNumeric(twap.series);
  let pNowSourceKey = Number.isFinite(twap.provisionalPremium)
    ? "twap_provisional"
    : Number.isFinite(seriesLatest)
      ? "twap_series"
      : "none";
  let pNow = pNowSourceKey === "twap_provisional"
    ? twap.provisionalPremium
    : pNowSourceKey === "twap_series"
      ? seriesLatest
      : NaN;
  let pNowProxyFallback = false;
  if (!Number.isFinite(pNow) && isProxy) {
    const liveMark = parseStrictFinite(ct.mark_price);
    const liveIndex = parseStrictFinite(ct.index_price);
    if (Number.isFinite(liveMark) && Number.isFinite(liveIndex) && liveIndex > 0) {
      pNow = (liveMark - liveIndex) / liveIndex;
      pNowProxyFallback = true;
    }
  }
  const freshness = resolvePremiumFreshness({
    twap,
    pNow,
    usedSource: pNowSourceKey,
    exchangeNowMs: clock.exchangeNowMs,
    isProxyFallback: pNowProxyFallback,
  });

  let settled = null;
  let latestSettledTimeMs = null;
  if (
    (Number.isFinite(tEndMs) && clock.exchangeNowMs >= tEndMs) ||
    shouldQueryLatestSettled(options, tStartMs, tEndMs, clock.exchangeNowMs)
  ) {
    try {
      const rows = await fetchJson(
        `https://api.gateio.ws/api/v4/futures/usdt/funding_rate?contract=${encodeURIComponent(pair)}&limit=3`,
        { stage: "funding_rate" }
      );
      let latestFt = -Infinity;
      for (const r of Array.isArray(rows) ? rows : []) {
        const ft = parseStrictFinite(r?.t) * 1000;
        const rate = parseStrictFinite(r?.r);
        if (Number.isFinite(ft) && ft <= clock.exchangeNowMs + 60000 && ft > latestFt) {
          latestFt = ft;
        }
        if (!settled && clock.exchangeNowMs >= tEndMs && Number.isFinite(ft) && Number.isFinite(rate) && Math.abs(ft - tEndMs) <= 60000) {
          settled = { fundingTime: ft, fundingRate: rate };
        }
      }
      if (Number.isFinite(latestFt)) latestSettledTimeMs = latestFt;
    } catch {
      // ignore optional settled check error
    }
  }
  const isExpired = computeIsExpired(tEndMs, clock.exchangeNowMs, settled, twap, isProxy);
  const awaitingPeriodData = computeAwaitingPeriodData(meta.id, twap, pNow, isProxy, Boolean(settled), isExpired);

  const notes = [
    Number.isFinite(rawDailyInterest)
      ? `基准利率按 Gate 日利率 (${(rawDailyInterest * 100).toFixed(4)}%) / 3 折算 8h`
      : "未返回 interest_rate，按默认 0.01%/8h 处理",
  ];
  if (isDegraded) {
    notes.push(`数据源已降级为 Mark-Index 代理（原因：${degradedReason}），低精度估算不可确认锁定`);
  }
  if (pNowProxyFallback) {
    notes.push("实时溢价暂由 Mark-Index 代理估算");
  }
  const staleNote = buildStalePremiumNote(meta.name, freshness);
  if (staleNote) notes.push(staleNote);
  if (twap.filledCount > 0) {
    notes.push(`历史内部缺口已有限前向填充 ${twap.filledCount} 分钟`);
  }
  if (twap.pauseReason) {
    notes.push(twap.pauseReason);
  }

  return baseResult(meta, {
    tierLabel,
    contract: pair,
    multiplier,
    intervalHours,
    weightMode: "linear",
    dataSource,
    rawSampleCount,
    windowMode: gateWindowMode,
    isDegraded,
    isProxy,
    degradedReason,
    precisionLevel,
    tStartMs,
    tEndMs,
    fMin: -limit,
    fMax: limit,
    interest8h,
    displayFundingRate: toNum(ct.funding_rate_indicative, toNum(ct.funding_rate)),
    displayFundingNote: "平台实时预测",
    pNow,
    twap,
    isHyperliquid: false,
    timeSource: clock.timeSource,
    clockOffsetMs: clock.clockOffsetMs,
    exchangeNowMs: clock.exchangeNowMs,
    ...freshness,
    awaitingPeriodData,
    latestSettledTimeMs,
    isSettled: Boolean(settled),
    settledFundingRate: settled ? settled.fundingRate : null,
    settledFundingTime: settled ? settled.fundingTime : null,
    isExpired,
    paramSources: {
      intervalHours: hasValidIvSec ? "contracts" : "fallback_default",
      limits: Number.isFinite(rawLimit) ? "contracts" : "fallback_default",
      interest8h: Number.isFinite(rawDailyInterest) ? "contracts_daily_div3" : "fallback_default",
    },
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !Number.isFinite(rawLimit),
      delisted: false,
    },
  });
}

// 6. Bitget (Tier 2 native API v3 type=premium candles; non-silent v2 Mark-Index fallback)
async function getBitgetCatalog() {
  return getCached("bitget", CATALOG_TTL_MS, async () => {
    const res = await fetchJson("https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES", { stage: "contracts" });
    if (res.code !== "00000") {
      throw new Error(`[contracts] ${res.msg || "Bitget contracts error"}`);
    }
    const map = new Map();
    for (const item of res.data || []) {
      if (item.symbolStatus === "normal" && item.quoteCoin === "USDT") {
        map.set(item.symbol, item);
      }
    }
    return map;
  });
}

async function fetchBitgetV3PremiumCandles(symbol, tStartMs, exchangeNowMs) {
  const byTs = new Map();
  // Primary single request: limit=1000 covers 16.6h of 1m native premium index candles.
  const url =
    `https://api.bitget.com/api/v3/market/candles?category=USDT-FUTURES` +
    `&symbol=${encodeURIComponent(symbol)}&interval=1m&type=premium&limit=1000`;
  const res = await fetchJson(url, { stage: "v3-premium-candles" });
  if (res.code !== "00000") {
    throw new Error(`[v3-premium-candles] ${res.msg || `Bitget v3 candles error (${res.code})`}`);
  }
  const rows = Array.isArray(res.data) ? res.data : [];
  let oldest = Infinity;
  for (const row of rows) {
    const ts = floorToMinuteMs(parseStrictFinite(row?.[0]));
    const close = parseStrictFinite(row?.[4]);
    if (Number.isFinite(ts) && Number.isFinite(close)) {
      byTs.set(ts, close);
      if (ts < oldest) oldest = ts;
    }
  }
  // If contract interval > 16h or gaps left oldest > tStartMs, paginate via v3 history-candles (max 100/page).
  if (Number.isFinite(oldest) && oldest > tStartMs) {
    let endTime = oldest;
    for (let page = 0; page < 10; page++) {
      const hUrl =
        `https://api.bitget.com/api/v3/market/history-candles?category=USDT-FUTURES` +
        `&symbol=${encodeURIComponent(symbol)}&interval=1m&type=premium&limit=100&endTime=${Math.floor(endTime)}`;
      const hRes = await fetchJson(hUrl, { stage: "v3-history-premium-candles" });
      if (hRes.code !== "00000") {
        throw new Error(`[v3-history-premium-candles] ${hRes.msg || `Bitget v3 history-candles error (${hRes.code})`}`);
      }
      const hRows = Array.isArray(hRes.data) ? hRes.data : [];
      if (hRows.length === 0) break;
      let pageOldest = Infinity;
      for (const row of hRows) {
        const ts = floorToMinuteMs(parseStrictFinite(row?.[0]));
        const close = parseStrictFinite(row?.[4]);
        if (Number.isFinite(ts) && Number.isFinite(close)) {
          byTs.set(ts, close);
          if (ts < pageOldest) pageOldest = ts;
        }
      }
      if (!Number.isFinite(pageOldest) || pageOldest >= endTime || pageOldest <= tStartMs) break;
      endTime = pageOldest;
    }
  }
  return Array.from(byTs.entries())
    .map(([ts, p]) => ({ ts, p }))
    .filter((s) => Number.isFinite(exchangeNowMs) ? s.ts <= exchangeNowMs + 60000 : true)
    .sort((a, b) => a.ts - b.ts);
}

async function fetchBitgetCandlesPaginated(endpoint, symbol, tStartMs, nowMs, maxPages = 3) {
  const stage = endpoint === "history-mark-candles" ? "mark-candles" : "index-candles";
  const out = new Map();
  let endTime = nowMs + 60000;
  for (let page = 0; page < maxPages; page++) {
    const url = `https://api.bitget.com/api/v2/mix/market/${endpoint}?symbol=${encodeURIComponent(symbol)}&productType=USDT-FUTURES&granularity=1m&limit=200&endTime=${Math.floor(endTime)}`;
    const res = await fetchJson(url, { stage });
    if (res.code !== "00000") {
      throw new Error(`[${stage}] ${res.msg || `Bitget ${endpoint} error`}`);
    }
    const rows = res.data || [];
    if (rows.length === 0) break;
    let oldest = Infinity;
    for (const row of rows) {
      const ts = floorToMinuteMs(parseStrictFinite(row?.[0]));
      const close = parseStrictFinite(row?.[4]);
      if (Number.isFinite(ts) && Number.isFinite(close)) {
        out.set(ts, { p: close, confirmed: null });
        if (ts < oldest) oldest = ts;
      }
    }
    if (!Number.isFinite(oldest) || oldest <= tStartMs || oldest >= endTime) break;
    endTime = oldest;
  }
  return out;
}

async function fetchBitget(base, options = {}) {
  const meta = EXCHANGE_ORDER[5];
  const catalog = await getBitgetCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: ct } = match;

  const [frWrap, tkRes] = await Promise.all([
    fetchJsonWithMeta(
      `https://api.bitget.com/api/v2/mix/market/current-fund-rate?symbol=${encodeURIComponent(symbol)}&productType=USDT-FUTURES`,
      { stage: "current-fund-rate" }
    ),
    fetchJson(
      `https://api.bitget.com/api/v2/mix/market/ticker?symbol=${encodeURIComponent(symbol)}&productType=USDT-FUTURES`,
      { stage: "ticker" }
    ),
  ]);
  const frRes = frWrap.data;
  if (frRes.code !== "00000" || !frRes.data?.length) {
    throw new Error(`[current-fund-rate] ${frRes.msg || "Bitget current-fund-rate empty"}`);
  }
  if (tkRes.code !== "00000" || !tkRes.data?.length) {
    throw new Error(`[ticker] ${tkRes.msg || "Bitget ticker empty"}`);
  }

  const clock = resolveClockInfo(frRes?.requestTime, frWrap.httpDate, frWrap.reqMidMs);
  const fr = frRes.data[0];
  const tk = tkRes.data[0];
  const { quoteUpdatedAtMs, quoteLagMs } = computeQuoteLagMs(tk?.ts, clock.exchangeNowMs);
  const rawFrIv = parseStrictFinite(fr.fundingRateInterval);
  const rawCtIv = parseStrictFinite(ct.fundInterval);
  const rawIv = Number.isFinite(rawFrIv) && rawFrIv > 0 ? rawFrIv : rawCtIv;
  const bitgetIvSource =
    Number.isFinite(rawFrIv) && rawFrIv > 0
      ? "current-fund-rate"
      : Number.isFinite(rawCtIv) && rawCtIv > 0
        ? "fallback_contracts_cache"
        : "fallback_default";
  const rawMin = parseStrictFinite(fr.minFundingRate ?? ct.minFundingRate);
  const rawMax = parseStrictFinite(fr.maxFundingRate ?? ct.maxFundingRate);
  const intervalHours = Number.isFinite(rawIv) && rawIv > 0 ? rawIv : 8;
  const fMin = Number.isFinite(rawMin) ? rawMin : -0.02;
  const fMax = Number.isFinite(rawMax) ? rawMax : 0.02;
  const rawNextUpdate = parseStrictFinite(fr.nextUpdate);
  if (!Number.isFinite(rawNextUpdate)) {
    throw new Error("[current-fund-rate] nextUpdate 无效");
  }
  const tEndMs = roundToMinuteMs(rawNextUpdate);
  const tStartMs = tEndMs - intervalHours * 3600000;

  let samples = [];
  let dataSource = "bitget_v3_premium_candles_1m";
  let isDegraded = false;
  let isProxy = false;
  let degradedReason = null;
  let tierLabel = meta.tierLabel;
  let precisionLevel = "medium";

  try {
    samples = await fetchBitgetV3PremiumCandles(symbol, tStartMs, clock.exchangeNowMs);
    if (samples.length === 0 && clock.exchangeNowMs - tStartMs >= 60000) {
      throw new Error("[v3-premium-candles] 返回为空");
    }
  } catch (err) {
    // Non-silent fallback to v2 Mark-Index proxy
    isDegraded = true;
    isProxy = true;
    dataSource = "bitget_v2_mark_index_proxy";
    degradedReason = err?.message ? String(err.message) : "Bitget v3 原生溢价不可用";
    tierLabel = "降级·Mark-Index";
    precisionLevel = "low";
    const bgFallbackPages = Math.max(3, Math.ceil((intervalHours * 60) / 180) + 1);
    const [markMap, indexMap] = await Promise.all([
      fetchBitgetCandlesPaginated("history-mark-candles", symbol, tStartMs, clock.exchangeNowMs, bgFallbackPages),
      fetchBitgetCandlesPaginated("history-index-candles", symbol, tStartMs, clock.exchangeNowMs, bgFallbackPages),
    ]);
    samples = alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs, "start_inclusive");
  }

  const twap = computeWeightedPremiumState(samples, intervalHours, {
    tStartMs,
    weightMode: "linear",
    nowMs: clock.exchangeNowMs,
    windowMode: "start_inclusive",
    sampleTimeKind: "bar_open",
  });

  const seriesLatest = pickLatestNumeric(twap.series);
  const pNowSourceKey = Number.isFinite(twap.provisionalPremium)
    ? "twap_provisional"
    : Number.isFinite(seriesLatest)
      ? "twap_series"
      : "none";
  let pNow = pNowSourceKey === "twap_provisional"
    ? twap.provisionalPremium
    : pNowSourceKey === "twap_series"
      ? seriesLatest
      : NaN;
  let pNowProxyFallback = false;
  if (!Number.isFinite(pNow) && isProxy) {
    const liveMark = parseStrictFinite(tk.markPrice);
    const liveIndex = parseStrictFinite(tk.indexPrice);
    if (Number.isFinite(liveMark) && Number.isFinite(liveIndex) && liveIndex > 0) {
      pNow = (liveMark - liveIndex) / liveIndex;
      pNowProxyFallback = true;
    }
  }
  const freshness = resolvePremiumFreshness({
    twap,
    pNow,
    usedSource: pNowSourceKey,
    exchangeNowMs: clock.exchangeNowMs,
    isProxyFallback: pNowProxyFallback,
  });

  let settled = null;
  let latestSettledTimeMs = null;
  if (
    (Number.isFinite(tEndMs) && clock.exchangeNowMs >= tEndMs) ||
    shouldQueryLatestSettled(options, tStartMs, tEndMs, clock.exchangeNowMs)
  ) {
    try {
      const hRes = await fetchJson(
        `https://api.bitget.com/api/v2/mix/market/history-fund-rate?symbol=${encodeURIComponent(symbol)}&productType=USDT-FUTURES&pageSize=3`,
        { stage: "history-fund-rate" }
      );
      if (hRes.code === "00000") {
        let latestFt = -Infinity;
        for (const r of hRes.data || []) {
          const ft = parseStrictFinite(r?.fundingTime);
          const rate = parseStrictFinite(r?.fundingRate);
          if (Number.isFinite(ft) && ft <= clock.exchangeNowMs + 60000 && ft > latestFt) {
            latestFt = ft;
          }
          if (!settled && clock.exchangeNowMs >= tEndMs && Number.isFinite(ft) && Number.isFinite(rate) && Math.abs(ft - tEndMs) <= 60000) {
            settled = { fundingTime: ft, fundingRate: rate };
          }
        }
        if (Number.isFinite(latestFt)) latestSettledTimeMs = latestFt;
      }
    } catch {
      // ignore optional settled check error
    }
  }
  const isExpired = computeIsExpired(tEndMs, clock.exchangeNowMs, settled, twap, isProxy);
  const awaitingPeriodData = computeAwaitingPeriodData(meta.id, twap, pNow, isProxy, Boolean(settled), isExpired);

  const notes = [];
  if (isDegraded) {
    notes.push(`数据源已降级为 v2 Mark-Index 代理（原因：${degradedReason}），低精度估算不可确认锁定`);
  } else {
    notes.push("已接入 Bitget API v3 原生溢价 1m K 线（子分钟采样差异仍可能带来 0.1~1bp 误差；公开 API 不返利率字段，默认按 0.01%/8h）");
  }
  if (pNowProxyFallback) {
    notes.push("实时溢价暂由 Mark-Index 代理估算");
  }
  if (Number.isFinite(quoteLagMs) && quoteLagMs >= 15000) {
    notes.push(`Bitget 行情更新滞后 ${Math.round(quoteLagMs / 1000)}s（未影响服务器倒计时）`);
  }
  const staleNote = buildStalePremiumNote(meta.name, freshness);
  if (staleNote) notes.push(staleNote);
  if (twap.filledCount > 0) {
    notes.push(`历史内部缺口已有限前向填充 ${twap.filledCount} 分钟`);
  }
  if (twap.pauseReason) {
    notes.push(twap.pauseReason);
  }

  return baseResult(meta, {
    tierLabel,
    contract: symbol,
    multiplier,
    intervalHours,
    weightMode: "linear",
    dataSource,
    isDegraded,
    isProxy,
    degradedReason,
    precisionLevel,
    tStartMs,
    tEndMs,
    fMin,
    fMax,
    interest8h: DEFAULT_INTEREST_8H,
    displayFundingRate: toNum(fr.fundingRate, toNum(tk.fundingRate)),
    displayFundingNote: "平台实时预测",
    pNow,
    twap,
    isHyperliquid: false,
    timeSource: clock.timeSource,
    clockOffsetMs: clock.clockOffsetMs,
    exchangeNowMs: clock.exchangeNowMs,
    quoteUpdatedAtMs,
    quoteLagMs,
    ...freshness,
    awaitingPeriodData,
    latestSettledTimeMs,
    isSettled: Boolean(settled),
    settledFundingRate: settled ? settled.fundingRate : null,
    settledFundingTime: settled ? settled.fundingTime : null,
    isExpired,
    paramSources: {
      intervalHours: bitgetIvSource,
      limits: Number.isFinite(rawMin) && Number.isFinite(rawMax) ? "current-fund-rate" : "fallback_default",
      interest8h: "fallback_default_0.01pct",
    },
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !Number.isFinite(rawMin) || !Number.isFinite(rawMax),
      delisted: false,
    },
  });
}

// 7. Hyperliquid (Tier 3 live funding reverse-solve; equal-weight 5s SMA; filter isDelisted AFTER index pairing!)
async function getHyperliquidSnapshot() {
  return getCached("hl", HL_TTL_MS, async () => {
    const { data, httpDate, reqMidMs } = await fetchJsonWithMeta("https://api.hyperliquid.xyz/info", {
      stage: "metaAndAssetCtxs",
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ type: "metaAndAssetCtxs" }),
    });
    const universe = Array.isArray(data?.[0]?.universe) ? data[0].universe : [];
    const ctxs = Array.isArray(data?.[1]) ? data[1] : [];
    const exact = new Map();
    const upper = new Map();
    const delistedExact = new Set();
    const delistedUpper = new Set();

    // Critical: pair universe[i] with ctxs[i] by ORIGINAL INDEX before filtering isDelisted!
    for (let i = 0; i < universe.length; i++) {
      const entry = universe[i];
      const ctx = ctxs[i];
      const name = entry?.name;
      if (!name) continue;
      if (entry.isDelisted === true) {
        delistedExact.add(name);
        delistedUpper.add(name.toUpperCase());
        continue;
      }
      if (!ctx) continue;
      const funding = parseStrictFinite(ctx.funding);
      const premium = parseStrictFinite(ctx.premium);
      if (!Number.isFinite(funding) || !Number.isFinite(premium)) continue;
      const item = { name, ctx, rawIndex: i };
      exact.set(name, item);
      if (!upper.has(name.toUpperCase())) {
        upper.set(name.toUpperCase(), item);
      }
    }
    const clock = resolveClockInfo(NaN, httpDate, reqMidMs);
    return { exact, upper, delistedExact, delistedUpper, clock };
  });
}

async function fetchHyperliquid(base) {
  const meta = EXCHANGE_ORDER[6];
  const { exact, upper, delistedExact, delistedUpper, clock } = await getHyperliquidSnapshot();
  const candidates = [
    { name: base, multiplier: "1" },
    { name: `k${base}`, multiplier: "1000" },
    { name: `1000${base}`, multiplier: "1000" },
    { name: `10000${base}`, multiplier: "10000" },
  ];
  let hit = null;
  let sawDelisted = null;
  for (const c of candidates) {
    if (exact.has(c.name)) {
      hit = { ...exact.get(c.name), multiplier: c.multiplier };
      break;
    }
    if (upper.has(c.name.toUpperCase())) {
      hit = { ...upper.get(c.name.toUpperCase()), multiplier: c.multiplier };
      break;
    }
    if (delistedExact.has(c.name) || delistedUpper.has(c.name.toUpperCase())) {
      sawDelisted = c.name;
    }
  }
  if (!hit) {
    return baseResult(meta, {
      status: "unlisted",
      notes: sawDelisted ? [`Hyperliquid 合约 ${sawDelisted} 已下架（isDelisted=true）`] : [],
      flags: {
        okxNextPeriod: false,
        hlCapped: false,
        hlDeadzone: false,
        capDefaulted: false,
        delisted: Boolean(sawDelisted),
      },
    });
  }

  const liveFunding = parseStrictFinite(hit.ctx.funding);
  const livePremium = parseStrictFinite(hit.ctx.premium);
  const hl = computeHyperliquidState(liveFunding, livePremium, clock.exchangeNowMs);
  const hlFreshness = resolvePremiumFreshness({
    twap: hl,
    pNow: livePremium,
    usedSource: "hl_ctx_premium",
    exchangeNowMs: clock.exchangeNowMs,
  });

  const notes = [
    "Hyperliquid 公开快照仅提供实时 ctx.funding / ctx.premium，已过采样数为时间估算值（非真实采集条数），且 ctx.funding 与本小时 5s 累计时点同步性未获历史接口直证",
  ];
  if (hl.isCapped) {
    notes.push("盘中已触及 ±0.5%/h 封顶，真实累计溢价可能更极端，当前展示单侧保守界限");
  } else if (hl.isDeadzone) {
    notes.push("当前处于 +0.00125%/h 死区，历史平均溢价可位于 [-0.04%, +0.06%]，已按区间展示预测与临界溢价范围");
  }

  return baseResult(meta, {
    contract: hit.name,
    multiplier: hit.multiplier,
    intervalHours: hl.intervalHours,
    weightMode: "equal",
    dataSource: "hl_meta_asset_ctxs_reverse",
    precisionLevel: "estimated",
    tStartMs: hl.tStartMs,
    tEndMs: hl.tEndMs,
    fMin: hl.fMin,
    fMax: hl.fMax,
    interest8h: hl.interest8h,
    displayFundingRate: liveFunding,
    displayFundingNote: "1h 等权实时反推参考",
    pNow: livePremium,
    twap: {
      weightMode: "equal",
      M: hl.M,
      k: hl.k,
      estimatedSamples: hl.estimatedSamples,
      wTot: hl.wTot,
      wPast: hl.wPast,
      wMissing: 0,
      wRem: hl.wRem,
      sPast: hl.sPast,
      sPastLow: hl.sPastLow,
      sPastHigh: hl.sPastHigh,
      pBarPast: hl.pBarPast,
      pBarPastLow: hl.pBarPastLow,
      pBarPastHigh: hl.pBarPastHigh,
      pBarPastBoundOp: hl.pBarPastBoundOp,
      series: hl.series,
      observedCount: null, // never report estimated count as observed count
      filledCount: 0,
      missingCount: 0,
      coverageRatio: null,
      latestSampleTs: hl.latestSampleTs,
      isSamplingComplete: false,
      dataSufficient: hl.dataSufficient,
      dataDegraded: hl.dataDegraded,
      sampleCountIsEstimated: true,
      pauseReason: hl.pauseReason,
    },
    isHyperliquid: true,
    timeSource: clock.timeSource,
    clockOffsetMs: clock.clockOffsetMs,
    exchangeNowMs: clock.exchangeNowMs,
    ...hlFreshness,
    awaitingPeriodData: !Number.isFinite(livePremium) || !hl.dataSufficient,
    isSettled: false,
    settledFundingRate: null,
    settledFundingTime: null,
    isExpired: false,
    paramSources: {
      intervalHours: "hl_official_spec_1h",
      limits: "hl_official_spec_0.5pct_h",
      interest8h: "hl_official_spec_0.01pct_8h",
    },
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: hl.isCapped,
      hlDeadzone: hl.isDeadzone,
      capDefaulted: false,
      delisted: false,
    },
  });
}

const FETCHERS = {
  binance: fetchBinance,
  bybit: fetchBybit,
  aster: fetchAster,
  okx: fetchOkx,
  gate: fetchGate,
  bitget: fetchBitget,
  hyperliquid: fetchHyperliquid,
};

/**
 * Concurrently fetch one exchange, isolating errors cleanly.
 */
export async function fetchExchange(id, base, options = {}) {
  const meta = EXCHANGE_ORDER.find((e) => e.id === id);
  try {
    return await FETCHERS[id](base, options);
  } catch (err) {
    return baseResult(meta, {
      status: "error",
      error: err?.message ? String(err.message) : "请求失败",
    });
  }
}
