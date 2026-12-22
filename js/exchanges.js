// 7-exchange public API adapters, session caches, and cross-exchange symbol mapping.

import {
  DEFAULT_INTEREST_8H,
  computeHyperliquidState,
  computeLinearTwapState,
} from "./math.js";

const CATALOG_TTL_MS = 10 * 60 * 1000;
const HL_TTL_MS = 3 * 1000;
const REQUEST_TIMEOUT_MS = 12000;
const MULTIPLIERS = ["", "1000", "10000", "100000", "1000000"];

export const EXCHANGE_ORDER = [
  { id: "binance", name: "Binance", tier: 1, tierLabel: "Tier 1 精确K线" },
  { id: "bybit", name: "Bybit", tier: 1, tierLabel: "Tier 1 精确K线" },
  { id: "aster", name: "Aster", tier: 1, tierLabel: "Tier 1 精确K线" },
  { id: "okx", name: "OKX", tier: 2, tierLabel: "Tier 2 Mark-Index" },
  { id: "gate", name: "Gate", tier: 2, tierLabel: "Tier 2 Mark-Index" },
  { id: "bitget", name: "Bitget", tier: 2, tierLabel: "Tier 2 Mark-Index" },
  { id: "hyperliquid", name: "Hyperliquid", tier: 3, tierLabel: "Tier 3 实时反推" },
];

const cache = {
  binance: { ts: 0, promise: null, data: null },
  bybit: { ts: 0, promise: null, data: null },
  aster: { ts: 0, promise: null, data: null },
  okx: { ts: 0, promise: null, data: null },
  gate: { ts: 0, promise: null, data: null },
  bitget: { ts: 0, promise: null, data: null },
  hl: { ts: 0, promise: null, data: null },
};

function toNum(v, fallback = NaN) {
  if (v === null || v === undefined || v === "") return fallback;
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function roundToMinuteMs(ms) {
  return Math.round(ms / 60000) * 60000;
}

async function fetchJson(url, options = {}, timeoutMs = REQUEST_TIMEOUT_MS) {
  const { stage = "", ...fetchOptions } = options || {};
  const prefix = stage ? `[${stage}] ` : "";
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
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
    return await resp.json();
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

async function getCached(key, ttlMs, loader) {
  const slot = cache[key];
  const now = Date.now();
  if (slot.data && now - slot.ts < ttlMs) {
    return slot.data;
  }
  if (slot.promise) {
    return slot.promise;
  }
  slot.promise = loader()
    .then((data) => {
      slot.data = data;
      slot.ts = Date.now();
      return data;
    })
    .finally(() => {
      slot.promise = null;
    });
  return slot.promise;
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

  // Strip common quote/contract suffixes (case-insensitive)
  s = s
    .replace(/-USDT-SWAP$/i, "")
    .replace(/_USDT$/i, "")
    .replace(/USDT$/i, "")
    .replace(/PERP$/i, "")
    .replace(/-USD$/i, "")
    .replace(/USD$/i, "");

  // Handle Hyperliquid lowercase 'k' multiplier prefix (e.g. kPEPE, kSHIB) without harming KAS/KAT
  const hlK = s.match(/^k([A-Z0-9]{2,})$/);
  if (hlK) {
    return hlK[1].toUpperCase();
  }

  s = s.toUpperCase().replace(/[^A-Z0-9]/g, "");

  // Unwrap pasted numeric multipliers like 1000PEPE / 1000000BONK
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

function alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs) {
  const samples = [];
  const timestamps = Array.from(markMap.keys())
    .filter((ts) => ts >= tStartMs && ts < tEndMs && indexMap.has(ts))
    .sort((a, b) => a - b);

  for (const ts of timestamps) {
    const m = markMap.get(ts);
    const ix = indexMap.get(ts);
    if (Number.isFinite(m) && Number.isFinite(ix) && ix > 0) {
      samples.push({ ts, p: (m - ix) / ix });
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
    ...extra,
  };
}

// 1. Binance (Tier 1 exact premiumIndexKlines)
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

async function fetchBinance(base) {
  const meta = EXCHANGE_ORDER[0];
  const catalog = await getBinanceCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: symInfo } = match;
  const fi = symInfo.fundingInfo;
  const intervalHours = fi ? toNum(fi.fundingIntervalHours, 8) : 8;
  const fMax = fi ? toNum(fi.adjustedFundingRateCap, 0.02) : 0.02;
  const fMin = fi ? toNum(fi.adjustedFundingRateFloor, -0.02) : -0.02;

  const pi = await fetchJson(`https://fapi.binance.com/fapi/v1/premiumIndex?symbol=${encodeURIComponent(symbol)}`, { stage: "premiumIndex" });
  const nextFundingTime = toNum(pi.nextFundingTime);
  const interest8h = toNum(pi.interestRate, DEFAULT_INTEREST_8H);
  const displayFundingRate = toNum(pi.lastFundingRate);
  const tEndMs = roundToMinuteMs(nextFundingTime);
  const tStartMs = tEndMs - intervalHours * 3600000;

  const kl = await fetchJson(
    `https://fapi.binance.com/fapi/v1/premiumIndexKlines?symbol=${encodeURIComponent(symbol)}&interval=1m&startTime=${tStartMs}&limit=1000`,
    { stage: "premiumIndexKlines" }
  );
  const samples = (Array.isArray(kl) ? kl : [])
    .map((row) => ({ ts: roundToMinuteMs(toNum(row[0])), p: toNum(row[4]) }))
    .filter((s) => Number.isFinite(s.ts) && Number.isFinite(s.p) && s.ts >= tStartMs && s.ts < tEndMs)
    .sort((a, b) => a.ts - b.ts);

  const twap = computeLinearTwapState(samples, intervalHours, tStartMs);
  const pNow = samples.length > 0 ? samples[samples.length - 1].p : NaN;

  return baseResult(meta, {
    contract: symbol,
    multiplier,
    intervalHours,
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
    notes: fi ? [] : ["未见于 fundingInfo，按默认 8h / ±2% 处理"],
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !fi,
    },
  });
}

// 2. Bybit (Tier 1 exact premium-index-price-kline, DESC order!)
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

async function fetchBybit(base) {
  const meta = EXCHANGE_ORDER[1];
  const catalog = await getBybitCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: inst } = match;
  const intervalHours = toNum(inst.fundingInterval, 480) / 60;
  const fMax = toNum(inst.upperFundingRate, 0.02);
  const fMin = toNum(inst.lowerFundingRate, -0.02);

  const tkRes = await fetchJson(
    `https://api.bybit.com/v5/market/tickers?category=linear&symbol=${encodeURIComponent(symbol)}`,
    { stage: "tickers" }
  );
  if (tkRes.retCode !== 0 || !tkRes.result?.list?.length) {
    throw new Error(`[tickers] ${tkRes.retMsg || "Bybit ticker empty"}`);
  }
  const tk = tkRes.result.list[0];
  const displayFundingRate = toNum(tk.fundingRate);
  const tEndMs = roundToMinuteMs(toNum(tk.nextFundingTime));
  const tStartMs = tEndMs - intervalHours * 3600000;

  const klRes = await fetchJson(
    `https://api.bybit.com/v5/market/premium-index-price-kline?category=linear&symbol=${encodeURIComponent(symbol)}&interval=1&start=${tStartMs}&limit=1000`,
    { stage: "premium-index-price-kline" }
  );
  if (klRes.retCode !== 0) {
    throw new Error(`[premium-index-price-kline] ${klRes.retMsg || "Bybit kline error"}`);
  }
  // Critical: Bybit returns descending order; sort ascending by timestamp.
  const rows = (klRes.result?.list || []).slice().sort((a, b) => toNum(a[0]) - toNum(b[0]));
  const samples = rows
    .map((row) => ({ ts: roundToMinuteMs(toNum(row[0])), p: toNum(row[4]) }))
    .filter((s) => Number.isFinite(s.ts) && Number.isFinite(s.p) && s.ts >= tStartMs && s.ts < tEndMs);

  const twap = computeLinearTwapState(samples, intervalHours, tStartMs);
  const pNow = samples.length > 0 ? samples[samples.length - 1].p : NaN;

  return baseResult(meta, {
    contract: symbol,
    multiplier,
    intervalHours,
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
    notes: [],
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: false,
    },
  });
}

// 3. Aster (Tier 1 exact premiumIndexKlines, Binance-isomorphic)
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

async function fetchAster(base) {
  const meta = EXCHANGE_ORDER[2];
  const catalog = await getAsterCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: fi } = match;
  const intervalHours = fi ? toNum(fi.fundingIntervalHours, 8) : 8;
  const fMax = fi ? toNum(fi.fundingFeeCap ?? fi.adjustedFundingRateCap, 0.02) : 0.02;
  const fMin = fi ? toNum(fi.fundingFeeFloor ?? fi.adjustedFundingRateFloor, -0.02) : -0.02;

  const pi = await fetchJson(`https://fapi.asterdex.com/fapi/v1/premiumIndex?symbol=${encodeURIComponent(symbol)}`, { stage: "premiumIndex" });
  const nextFundingTime = toNum(pi.nextFundingTime);
  const interest8h = toNum(pi.interestRate, fi ? toNum(fi.interestRate, DEFAULT_INTEREST_8H) : DEFAULT_INTEREST_8H);
  const displayFundingRate = toNum(pi.lastFundingRate);
  const tEndMs = roundToMinuteMs(nextFundingTime);
  const tStartMs = tEndMs - intervalHours * 3600000;

  const kl = await fetchJson(
    `https://fapi.asterdex.com/fapi/v1/premiumIndexKlines?symbol=${encodeURIComponent(symbol)}&interval=1m&startTime=${tStartMs}&limit=1000`,
    { stage: "premiumIndexKlines" }
  );
  const samples = (Array.isArray(kl) ? kl : [])
    .map((row) => ({ ts: roundToMinuteMs(toNum(row[0])), p: toNum(row[4]) }))
    .filter((s) => Number.isFinite(s.ts) && Number.isFinite(s.p) && s.ts >= tStartMs && s.ts < tEndMs)
    .sort((a, b) => a.ts - b.ts);

  const twap = computeLinearTwapState(samples, intervalHours, tStartMs);
  const pNow = samples.length > 0 ? samples[samples.length - 1].p : NaN;

  return baseResult(meta, {
    contract: symbol,
    multiplier,
    intervalHours,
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
    notes: fi ? [] : ["未见于 fundingInfo，按默认 8h / ±2% 处理"],
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: !fi,
    },
  });
}

// 4. OKX (Tier 2 Mark-Index proxy; direct funding-rate first, instruments fallback only on miss)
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
      const ts = roundToMinuteMs(toNum(row[0]));
      const close = toNum(row[4]);
      if (Number.isFinite(ts) && Number.isFinite(close)) {
        out.set(ts, close);
        if (ts < oldest) oldest = ts;
      }
    }
    if (!Number.isFinite(oldest) || oldest <= tStartMs) break;
    after = String(oldest);
  }
  return out;
}

async function fetchOkx(base) {
  const meta = EXCHANGE_ORDER[3];
  const directInstId = `${base}-USDT-SWAP`;
  let instId = directInstId;
  let multiplier = "1";
  let fr = null;

  // Fast path: query funding-rate directly to avoid downloading the ~615KB instruments catalog.
  const directRes = await fetchJson(
    `https://www.okx.com/api/v5/public/funding-rate?instId=${encodeURIComponent(directInstId)}`,
    { stage: "funding-rate" }
  );
  if (directRes && directRes.code === "0" && Array.isArray(directRes.data) && directRes.data.length > 0) {
    fr = directRes.data[0];
  } else if (isOkxMissingInstrument(directRes)) {
    // Only fall back to full instruments table when direct lookup confirms miss/empty.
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
    const frRes = await fetchJson(
      `https://www.okx.com/api/v5/public/funding-rate?instId=${encodeURIComponent(instId)}`,
      { stage: "funding-rate" }
    );
    if (frRes.code !== "0" || !frRes.data?.length) {
      throw new Error(`[funding-rate] ${frRes.msg || "OKX funding-rate empty"}`);
    }
    fr = frRes.data[0];
  } else {
    const code = directRes?.code ?? "unknown";
    throw new Error(`[funding-rate] ${directRes?.msg || `OKX funding-rate error (code ${code})`}`);
  }

  const indexId = instId.replace(/-SWAP$/, "");
  const fundingTime = toNum(fr.fundingTime);
  const nextFundingTime = toNum(fr.nextFundingTime);
  const prevFundingTime = toNum(fr.prevFundingTime);
  const rawInterval =
    Number.isFinite(fundingTime) && Number.isFinite(prevFundingTime) && fundingTime > prevFundingTime
      ? (fundingTime - prevFundingTime) / 3600000
      : Number.isFinite(nextFundingTime) && Number.isFinite(fundingTime) && nextFundingTime > fundingTime
        ? (nextFundingTime - fundingTime) / 3600000
        : 8;
  const intervalHours = Math.max(1, Math.round(rawInterval * 100) / 100);
  const tEndMs = roundToMinuteMs(fundingTime);
  const tStartMs = tEndMs - intervalHours * 3600000;
  const isNextPeriod = fr.method === "next_period";

  const [markMap, indexMap] = await Promise.all([
    fetchOkxCandlesPaginated("mark-price-candles", instId, tStartMs, 3),
    fetchOkxCandlesPaginated("index-candles", indexId, tStartMs, 3),
  ]);

  const samples = alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs);
  const twap = computeLinearTwapState(samples, intervalHours, tStartMs);

  let pNow = toNum(fr.premium);
  if (!Number.isFinite(pNow) && samples.length > 0) {
    pNow = samples[samples.length - 1].p;
  }

  const notes = [];
  if (isNextPeriod) {
    notes.push("下节点费率已锁定，当前溢价计入下下节点");
  }
  if (twap.filledCount > 0) {
    notes.push(`Mark-Index 对齐缺口已前向填充 ${twap.filledCount} 分钟`);
  }

  return baseResult(meta, {
    contract: instId,
    multiplier,
    intervalHours,
    tStartMs,
    tEndMs,
    fMin: toNum(fr.minFundingRate, -0.01),
    fMax: toNum(fr.maxFundingRate, 0.01),
    interest8h: toNum(fr.interestRate, DEFAULT_INTEREST_8H),
    displayFundingRate: toNum(fr.fundingRate),
    displayFundingNote: isNextPeriod ? "下节点已锁定" : "平台实时预测",
    pNow,
    twap,
    isHyperliquid: false,
    notes,
    flags: {
      okxNextPeriod: isNextPeriod,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: false,
    },
  });
}

// 5. Gate (Tier 2 Mark-Index proxy; interest_rate is DAILY -> /3!)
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

async function fetchGate(base) {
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
  const ct = await fetchJson(`https://api.gateio.ws/api/v4/futures/usdt/contracts/${encodeURIComponent(pair)}`, { stage: "contract-detail" });
  const intervalHours = toNum(ct.funding_interval, 28800) / 3600;
  const tEndMs = roundToMinuteMs(toNum(ct.funding_next_apply) * 1000);
  const tStartMs = tEndMs - intervalHours * 3600000;
  const limit = Math.abs(toNum(ct.funding_rate_limit, 0.02));
  const interest8h = toNum(ct.interest_rate, 0.0003) / 3; // Daily rate -> 8h rate

  const fromSec = Math.floor(tStartMs / 1000);
  const toSec = Math.floor(Date.now() / 1000);
  const [markRows, indexRows] = await Promise.all([
    fetchJson(
      `https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=mark_${encodeURIComponent(pair)}&interval=1m&from=${fromSec}&to=${toSec}`,
      { stage: "mark-candles" }
    ),
    fetchJson(
      `https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=index_${encodeURIComponent(pair)}&interval=1m&from=${fromSec}&to=${toSec}`,
      { stage: "index-candles" }
    ),
  ]);

  const markMap = new Map();
  for (const r of Array.isArray(markRows) ? markRows : []) {
    const ts = roundToMinuteMs(toNum(r.t) * 1000);
    const c = toNum(r.c);
    if (Number.isFinite(ts) && Number.isFinite(c)) markMap.set(ts, c);
  }
  const indexMap = new Map();
  for (const r of Array.isArray(indexRows) ? indexRows : []) {
    const ts = roundToMinuteMs(toNum(r.t) * 1000);
    const c = toNum(r.c);
    if (Number.isFinite(ts) && Number.isFinite(c)) indexMap.set(ts, c);
  }

  const samples = alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs);
  const twap = computeLinearTwapState(samples, intervalHours, tStartMs);

  const liveMark = toNum(ct.mark_price);
  const liveIndex = toNum(ct.index_price);
  const pNow =
    Number.isFinite(liveMark) && Number.isFinite(liveIndex) && liveIndex > 0
      ? (liveMark - liveIndex) / liveIndex
      : samples.length > 0
        ? samples[samples.length - 1].p
        : NaN;

  const notes = ["基准利率按 Gate 日利率 / 3 折算 8h"];
  if (twap.filledCount > 0) {
    notes.push(`Mark-Index 对齐缺口已前向填充 ${twap.filledCount} 分钟`);
  }

  return baseResult(meta, {
    contract: pair,
    multiplier,
    intervalHours,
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
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: false,
    },
  });
}

// 6. Bitget (Tier 2 Mark-Index proxy; history-*-candles max 200 per page)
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

async function fetchBitgetCandlesPaginated(endpoint, symbol, tStartMs, maxPages = 3) {
  const stage = endpoint === "history-mark-candles" ? "mark-candles" : "index-candles";
  const out = new Map();
  let endTime = Date.now() + 60000;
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
      const ts = roundToMinuteMs(toNum(row[0]));
      const close = toNum(row[4]);
      if (Number.isFinite(ts) && Number.isFinite(close)) {
        out.set(ts, close);
        if (ts < oldest) oldest = ts;
      }
    }
    if (!Number.isFinite(oldest) || oldest <= tStartMs) break;
    endTime = oldest;
  }
  return out;
}

async function fetchBitget(base) {
  const meta = EXCHANGE_ORDER[5];
  const catalog = await getBitgetCatalog();
  const match = pickFromMap(catalog, buildLinearCandidates(base, "USDT"));
  if (!match) {
    return baseResult(meta, { status: "unlisted" });
  }
  const { symbol, multiplier, meta: ct } = match;

  const [frRes, tkRes] = await Promise.all([
    fetchJson(`https://api.bitget.com/api/v2/mix/market/current-fund-rate?symbol=${encodeURIComponent(symbol)}&productType=USDT-FUTURES`, { stage: "current-fund-rate" }),
    fetchJson(`https://api.bitget.com/api/v2/mix/market/ticker?symbol=${encodeURIComponent(symbol)}&productType=USDT-FUTURES`, { stage: "ticker" }),
  ]);
  if (frRes.code !== "00000" || !frRes.data?.length) {
    throw new Error(`[current-fund-rate] ${frRes.msg || "Bitget current-fund-rate empty"}`);
  }
  if (tkRes.code !== "00000" || !tkRes.data?.length) {
    throw new Error(`[ticker] ${tkRes.msg || "Bitget ticker empty"}`);
  }

  const fr = frRes.data[0];
  const tk = tkRes.data[0];
  const intervalHours = toNum(fr.fundingRateInterval ?? ct.fundInterval, 8);
  const fMin = toNum(fr.minFundingRate ?? ct.minFundingRate, -0.02);
  const fMax = toNum(fr.maxFundingRate ?? ct.maxFundingRate, 0.02);
  const tEndMs = roundToMinuteMs(toNum(fr.nextUpdate));
  const tStartMs = tEndMs - intervalHours * 3600000;

  const [markMap, indexMap] = await Promise.all([
    fetchBitgetCandlesPaginated("history-mark-candles", symbol, tStartMs, 3),
    fetchBitgetCandlesPaginated("history-index-candles", symbol, tStartMs, 3),
  ]);

  const samples = alignMarkAndIndex(markMap, indexMap, tStartMs, tEndMs);
  const twap = computeLinearTwapState(samples, intervalHours, tStartMs);

  const liveMark = toNum(tk.markPrice);
  const liveIndex = toNum(tk.indexPrice);
  const pNow =
    Number.isFinite(liveMark) && Number.isFinite(liveIndex) && liveIndex > 0
      ? (liveMark - liveIndex) / liveIndex
      : samples.length > 0
        ? samples[samples.length - 1].p
        : NaN;

  const notes = [];
  if (twap.filledCount > 0) {
    notes.push(`Mark-Index 对齐缺口已前向填充 ${twap.filledCount} 分钟`);
  }

  return baseResult(meta, {
    contract: symbol,
    multiplier,
    intervalHours,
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
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: false,
      hlDeadzone: false,
      capDefaulted: false,
    },
  });
}

// 7. Hyperliquid (Tier 3 live funding reverse-solve; equal-weight 5s SMA)
async function getHyperliquidSnapshot() {
  return getCached("hl", HL_TTL_MS, async () => {
    const data = await fetchJson("https://api.hyperliquid.xyz/info", {
      stage: "metaAndAssetCtxs",
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ type: "metaAndAssetCtxs" }),
    });
    const universe = data?.[0]?.universe || [];
    const ctxs = data?.[1] || [];
    const exact = new Map();
    const upper = new Map();
    for (let i = 0; i < universe.length; i++) {
      const name = universe[i]?.name;
      const ctx = ctxs[i];
      if (!name || !ctx) continue;
      exact.set(name, { name, ctx });
      if (!upper.has(name.toUpperCase())) {
        upper.set(name.toUpperCase(), { name, ctx });
      }
    }
    return { exact, upper };
  });
}

async function fetchHyperliquid(base) {
  const meta = EXCHANGE_ORDER[6];
  const { exact, upper } = await getHyperliquidSnapshot();
  const candidates = [
    { name: base, multiplier: "1" },
    { name: `k${base}`, multiplier: "1000" },
    { name: `1000${base}`, multiplier: "1000" },
    { name: `10000${base}`, multiplier: "10000" },
  ];
  let hit = null;
  for (const c of candidates) {
    if (exact.has(c.name)) {
      hit = { ...exact.get(c.name), multiplier: c.multiplier };
      break;
    }
    if (upper.has(c.name.toUpperCase())) {
      hit = { ...upper.get(c.name.toUpperCase()), multiplier: c.multiplier };
      break;
    }
  }
  if (!hit) {
    return baseResult(meta, { status: "unlisted" });
  }

  const liveFunding = toNum(hit.ctx.funding);
  const livePremium = toNum(hit.ctx.premium);
  const hl = computeHyperliquidState(liveFunding, livePremium, Date.now());

  const notes = [];
  if (hl.isCapped) {
    notes.push("盘中已触及 ±0.5% 封顶，真实累计可能更极端，临界值为保守值");
  } else if (hl.isDeadzone) {
    notes.push("当前处于死区（≈+0.00125%/h），已累计均值按基准 I_8h = +0.01% 近似");
  }

  return baseResult(meta, {
    contract: hit.name,
    multiplier: hit.multiplier,
    intervalHours: hl.intervalHours,
    tStartMs: hl.tStartMs,
    tEndMs: hl.tEndMs,
    fMin: hl.fMin,
    fMax: hl.fMax,
    interest8h: hl.interest8h,
    displayFundingRate: liveFunding,
    displayFundingNote: "1h 等权实时费率",
    pNow: livePremium,
    twap: {
      M: hl.M,
      k: hl.k,
      wTot: hl.wTot,
      wPast: hl.wPast,
      wRem: hl.wRem,
      sPast: hl.sPast,
      pBarPast: hl.pBarPast,
      series: hl.series,
      observedCount: hl.k,
      filledCount: 0,
    },
    isHyperliquid: true,
    notes,
    flags: {
      okxNextPeriod: false,
      hlCapped: hl.isCapped,
      hlDeadzone: hl.isDeadzone,
      capDefaulted: false,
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
export async function fetchExchange(id, base) {
  const meta = EXCHANGE_ORDER.find((e) => e.id === id);
  try {
    return await FETCHERS[id](base);
  } catch (err) {
    return baseResult(meta, {
      status: "error",
      error: err?.message ? String(err.message) : "请求失败",
    });
  }
}
