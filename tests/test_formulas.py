"""Offline automated tests for 7-exchange funding-cap math, critical premium inversion, and adapters."""

from __future__ import annotations

import json
import math
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import verify_formulas as vf  # noqa: E402

MATH_JS_URI = (REPO_ROOT / "js" / "math.js").as_uri()
EXCHANGES_JS_URI = (REPO_ROOT / "js" / "exchanges.js").as_uri()
APP_JS_URI = (REPO_ROOT / "js" / "app.js").as_uri()
FIXED_NOW_MS = 1797913800000  # 2026-12-22T04:30:00Z
T_END_8H_MS = 1797926400000   # 2026-12-22T08:00:00Z
T_END_4H_MS = 1797926400000   # 2026-12-22T08:00:00Z
T_START_4H_MS = T_END_4H_MS - 4 * 3600000
T_START_8H_MS = T_END_8H_MS - 8 * 3600000
T_END_1H_MS = 1797915600000   # 2026-12-22T05:00:00Z
T_START_1H_MS = T_END_1H_MS - 3600000

EXPECTED_EXCHANGES = ("binance", "bybit", "aster", "okx", "gate", "bitget", "hyperliquid")

# Deterministic mock-environment preamble that works on both macOS JavaScriptCore and Node.js.
# Always stub timers because jsc ships setTimeout without clearTimeout (which would stall 12s/test).
JS_SHIM_PREAMBLE = f"""
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {{}};
globalThis.fetch = async (url) => {{
  throw new Error("UNMOCKED_URL: " + url);
}};
if (typeof globalThis.AbortController !== "function") {{
  globalThis.AbortController = class AbortController {{
    constructor() {{ this.signal = {{ aborted: false }}; }}
    abort() {{ this.signal.aborted = true; }}
  }};
}}
Date.now = () => {FIXED_NOW_MS};
"""


def run_exchanges_harness(body_js: str, payload: Dict[str, Any]) -> Any:
    driver = f"""
{JS_SHIM_PREAMBLE}
import {{
  EXCHANGE_ORDER,
  fetchExchange,
  normalizeBaseSymbol,
}} from "{EXCHANGES_JS_URI}";
import {{
  computeLinearTwapState,
  computeHyperliquidState,
  evaluateMarketPrediction,
}} from "{MATH_JS_URI}";

const INPUT = {json.dumps(payload)};
const REQUEST_URLS = [];

function makeResp(body, status = 200) {{
  return {{
    ok: status >= 200 && status < 300,
    status,
    async json() {{ return body; }},
  }};
}}

function fail(err) {{
  const msg = err && err.stack ? err.stack : String(err);
  if (typeof print === "function") print(JSON.stringify({{ __error: msg }}));
  else console.log(JSON.stringify({{ __error: msg }}));
}}

function emit(obj) {{
  const out = JSON.stringify(obj);
  if (typeof print === "function") print(out);
  else console.log(out);
}}

(async () => {{
  try {{
    {body_js}
  }} catch (err) {{
    fail(err);
  }}
}})();
"""
    _, data = vf.run_js_module(driver, timeout=20)
    if isinstance(data, dict) and "__error" in data:
        raise AssertionError(f"JS adapter harness error: {data['__error']}")
    return data


def make_twap_state(closes: List[float], interval_hours: float) -> Dict[str, Any]:
    m = round(interval_hours * 60)
    k = len(closes)
    w_tot = m * (m + 1) / 2.0
    w_past = k * (k + 1) / 2.0
    s_past = sum((i + 1) * p for i, p in enumerate(closes))
    return {
        "M": m,
        "k": k,
        "wTot": w_tot,
        "wPast": w_past,
        "wRem": w_tot - w_past,
        "sPast": s_past,
        "pBarPast": s_past / w_past if w_past > 0 else None,
    }


def make_sma_state(closes: List[float], total_samples: int = 720) -> Dict[str, Any]:
    k = len(closes)
    s_past = sum(closes)
    return {
        "M": total_samples,
        "k": k,
        "wTot": float(total_samples),
        "wPast": float(k),
        "wRem": float(total_samples - k),
        "sPast": s_past,
        "pBarPast": s_past / k if k > 0 else None,
    }


class TestVerifyFormulasParity(unittest.TestCase):
    def test_js_python_parity_suite(self) -> None:
        res = vf.verify_js_math_parity()
        self.assertTrue(res["ok"], res.get("reason", "JS/Python parity failed"))
        self.assertGreaterEqual(res["cases"], 40)
        self.assertLess(res["max_abs_err"], 1e-12)


class TestCriticalPremiumInversion(unittest.TestCase):
    PROFILES = (
        {"venue": "binance", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "model": "twap"},
        {"venue": "binance", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "model": "twap"},
        {"venue": "binance", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "model": "twap"},
        {"venue": "bybit", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "model": "twap"},
        {"venue": "bybit", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.005, "fMax": 0.005, "model": "twap"},
        {"venue": "aster", "intervalHours": 4, "interest8h": 0.00015, "fMin": -0.025, "fMax": 0.025, "model": "twap"},
        {"venue": "okx", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.01, "fMax": 0.01, "model": "twap"},
        {"venue": "okx", "intervalHours": 4, "interest8h": 0.0002, "fMin": -0.015, "fMax": 0.015, "model": "twap"},
        {"venue": "gate", "intervalHours": 8, "interest8h": 0.0003 / 3.0, "fMin": -0.015, "fMax": 0.015, "model": "twap"},
        {"venue": "bitget", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "model": "twap"},
        {"venue": "hyperliquid", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.005, "fMax": 0.005, "model": "sma"},
    )

    def test_all_7_exchanges_roundtrip_inversion(self) -> None:
        seen_venues = {p["venue"] for p in self.PROFILES}
        self.assertEqual(seen_venues, set(EXPECTED_EXCHANGES))

        for prof in self.PROFILES:
            n = prof["intervalHours"]
            i8 = prof["interest8h"]
            f_min = prof["fMin"]
            f_max = prof["fMax"]
            if prof["model"] == "twap":
                m = round(n * 60)
                k = m // 2
                w_tot = m * (m + 1) / 2.0
                w_past = k * (k + 1) / 2.0
            else:
                m = 720
                k = 360
                w_tot = float(m)
                w_past = float(k)
            w_rem = w_tot - w_past
            s_past = w_past * 0.0012

            base_case = {
                "intervalHours": n,
                "interest8h": i8,
                "fMin": f_min,
                "fMax": f_max,
                "wTot": w_tot,
                "wRem": w_rem,
                "sPast": s_past,
                "pNow": 0.0015,
            }
            ev = vf.py_eval_prediction(base_case)
            self.assertFalse(ev["upperDegenerate"])
            self.assertFalse(ev["lowerDegenerate"])
            self.assertLess(ev["pBarLower"], ev["pBarUpper"])
            self.assertLess(ev["pFloor"], ev["pCap"])

            at_cap = vf.py_eval_prediction({**base_case, "assumedRemainingPremium": ev["pCap"]})
            below_cap = vf.py_eval_prediction({**base_case, "assumedRemainingPremium": ev["pCap"] - 1e-4})
            at_floor = vf.py_eval_prediction({**base_case, "assumedRemainingPremium": ev["pFloor"]})
            above_floor = vf.py_eval_prediction({**base_case, "assumedRemainingPremium": ev["pFloor"] + 1e-4})

            self.assertAlmostEqual(at_cap["fPred"], f_max, places=12, msg=f"{prof}")
            self.assertLess(below_cap["fPred"], f_max, msg=f"{prof}")
            self.assertAlmostEqual(at_floor["fPred"], f_min, places=12, msg=f"{prof}")
            self.assertGreater(above_floor["fPred"], f_min, msg=f"{prof}")

    def test_deadzone_flat_band(self) -> None:
        i8 = 0.0001
        d = vf.CLAMP_BAND
        for n in (1, 4, 8):
            expected = i8 * (n / 8.0)
            for p_bar in (i8 - d, i8 - d / 2.0, i8, i8 + d / 2.0, i8 + d):
                self.assertAlmostEqual(
                    vf.py_funding_from_pbar(p_bar, n, i8, -0.02, 0.02, d),
                    expected,
                    places=15,
                )

    def test_wrem_zero_locked_boundary_ignores_opposite_extreme(self) -> None:
        for p_bar_past, expected_code, expected_f in (
            (0.06, "cap_pos", 0.02),
            (-0.06, "cap_neg", -0.02),
            (0.002, "locked", (0.002 - vf.CLAMP_BAND) * 0.5),
            (0.036, "approaching", (0.036 - vf.CLAMP_BAND) * 0.5),
        ):
            ev_neg = vf.py_eval_prediction({
                "intervalHours": 4,
                "interest8h": 0.0001,
                "fMin": -0.02,
                "fMax": 0.02,
                "wTot": 28920,
                "wRem": 0,
                "sPast": 28920 * p_bar_past,
                "pNow": -0.99,
            })
            ev_pos = vf.py_eval_prediction({
                "intervalHours": 4,
                "interest8h": 0.0001,
                "fMin": -0.02,
                "fMax": 0.02,
                "wTot": 28920,
                "wRem": 0,
                "sPast": 28920 * p_bar_past,
                "pNow": 0.99,
            })
            for ev in (ev_neg, ev_pos):
                self.assertTrue(ev["isLocked"])
                self.assertIsNone(ev["pCap"])
                self.assertIsNone(ev["pFloor"])
                self.assertIsNone(ev["deltaToCap"])
                self.assertIsNone(ev["deltaToFloor"])
                self.assertFalse(ev["pCapLockHint"])
                self.assertFalse(ev["pFloorLockHint"])
                self.assertEqual(ev["statusCode"], expected_code)
                self.assertAlmostEqual(ev["fPred"], expected_f, places=12)

    def test_reverse_extreme_hints_and_pullback(self) -> None:
        # Late 4h period already far above positive cap line -> pCap < 0.
        pos_case = {
            "intervalHours": 4,
            "interest8h": 0.0001,
            "fMin": -0.02,
            "fMax": 0.02,
            "wTot": 28920,
            "wRem": 6765,
            "sPast": 22155 * 0.06,
            "pNow": 0.01,
        }
        ev_pos = vf.py_eval_prediction(pos_case)
        self.assertTrue(ev_pos["pCapLockHint"])
        self.assertLess(ev_pos["pCap"], 0)
        self.assertIsNotNone(ev_pos["lockLikelyText"])
        pulled_pos = vf.py_eval_prediction({**pos_case, "assumedRemainingPremium": ev_pos["pCap"] - 0.005})
        self.assertLess(pulled_pos["fPred"], 0.02)

        # Late 4h period already far below negative floor line -> pFloor > 0.
        neg_case = {**pos_case, "sPast": 22155 * -0.06, "pNow": -0.01}
        ev_neg = vf.py_eval_prediction(neg_case)
        self.assertTrue(ev_neg["pFloorLockHint"])
        self.assertGreater(ev_neg["pFloor"], 0)
        self.assertIsNotNone(ev_neg["lockLikelyText"])
        pulled_neg = vf.py_eval_prediction({**neg_case, "assumedRemainingPremium": ev_neg["pFloor"] + 0.005})
        self.assertGreater(pulled_neg["fPred"], -0.02)

    def test_linear_twap_vs_equal_weight_properties(self) -> None:
        const_closes = [0.003] * 30
        rising_closes = [0.001 * (i + 1) for i in range(30)]
        falling_closes = list(reversed(rising_closes))

        twap_const = make_twap_state(const_closes, 1)
        sma_const = make_sma_state(const_closes, 60)
        self.assertAlmostEqual(twap_const["pBarPast"], sma_const["pBarPast"], places=15)

        twap_rise = make_twap_state(rising_closes, 1)
        sma_rise = make_sma_state(rising_closes, 60)
        self.assertGreater(twap_rise["pBarPast"], sma_rise["pBarPast"])

        twap_fall = make_twap_state(falling_closes, 1)
        sma_fall = make_sma_state(falling_closes, 60)
        self.assertLess(twap_fall["pBarPast"], sma_fall["pBarPast"])

        # At halfway point k=M/2, linear TWAP has ~75% remaining weight vs 50% for equal-weight SMA.
        self.assertGreater(twap_const["wRem"] / twap_const["wTot"], sma_const["wRem"] / sma_const["wTot"])
        self.assertGreater(twap_const["wRem"] / twap_const["wTot"], 0.74)
        self.assertAlmostEqual(sma_const["wRem"] / sma_const["wTot"], 0.5, places=12)

    def test_hyperliquid_reverse_solve_roundtrip(self) -> None:
        for p_bar_true in (-0.03, -0.005, -0.001, 0.001, 0.008, 0.035):
            f_live = vf.py_funding_from_pbar(p_bar_true, 1, 0.0001, -0.005, 0.005)
            st = vf.py_hl_state(f_live, p_bar_true, FIXED_NOW_MS)
            self.assertFalse(st["isCapped"])
            self.assertFalse(st["isDeadzone"])
            self.assertAlmostEqual(st["pBarPast"], p_bar_true, places=12)

        capped_pos = vf.py_hl_state(0.005, 0.06, FIXED_NOW_MS)
        self.assertTrue(capped_pos["isCapped"])
        self.assertAlmostEqual(capped_pos["pBarPast"], 0.0405, places=12)
        capped_neg = vf.py_hl_state(-0.005, -0.06, FIXED_NOW_MS)
        self.assertTrue(capped_neg["isCapped"])
        self.assertAlmostEqual(capped_neg["pBarPast"], -0.0405, places=12)


class TestExchangeAdaptersOffline(unittest.TestCase):
    def test_exchange_order_and_normalize_symbol(self) -> None:
        raw_inputs = [
            "BTC",
            "btc-usdt-swap",
            "eth_usdt",
            "1000PEPEUSDT",
            "1000000BONK_USDT",
            "kPEPE",
            "kSHIB",
            "KAS",
            "KAT",
            "KAVA",
            "  solperp ",
            "DOGE-USD",
            "",
        ]
        expected = [
            "BTC",
            "BTC",
            "ETH",
            "PEPE",
            "BONK",
            "PEPE",
            "SHIB",
            "KAS",
            "KAT",
            "KAVA",
            "SOL",
            "DOGE",
            "",
        ]
        body = """
emit({
  ids: EXCHANGE_ORDER.map((e) => e.id),
  normalized: INPUT.raw.map((s) => normalizeBaseSymbol(s)),
});
"""
        data = run_exchanges_harness(body, {"raw": raw_inputs})
        self.assertEqual(tuple(data["ids"]), EXPECTED_EXCHANGES)
        self.assertEqual(data["normalized"], expected)

    def test_all_7_exchanges_full_adapter_flow_and_multipliers(self) -> None:
        # 5 consecutive 1m bars for 4h / 8h fixtures (increasing to verify Bybit DESC sort!).
        closes_5 = [0.001, 0.002, 0.003, 0.004, 0.005]
        # OKX PEPE 1000x multiplier fixture with 1 missing interior minute (index 1 missing -> forward filled with 0.001).
        okx_pepe_marks = [
            [str(T_START_8H_MS + 180000), "0", "0", "0", "10.05"],  # idx 4 -> p=0.005
            [str(T_START_8H_MS + 120000), "0", "0", "0", "10.04"],  # idx 3 -> p=0.004
            [str(T_START_8H_MS), "0", "0", "0", "10.01"],           # idx 1 -> p=0.001 (idx 2 missing -> filled 0.001)
        ]
        okx_pepe_indexes = [
            [str(T_START_8H_MS + 180000), "0", "0", "0", "10.0"],
            [str(T_START_8H_MS + 120000), "0", "0", "0", "10.0"],
            [str(T_START_8H_MS), "0", "0", "0", "10.0"],
        ]
        # Bitget 2-page pagination fixture (4 bars split across 2 pages).
        bitget_marks_p1 = [[str(T_START_8H_MS + 180000), "0", "0", "0", "100.4"], [str(T_START_8H_MS + 120000), "0", "0", "0", "100.3"]]
        bitget_marks_p2 = [[str(T_START_8H_MS + 60000), "0", "0", "0", "100.2"], [str(T_START_8H_MS), "0", "0", "0", "100.1"]]
        bitget_idx_p1 = [[str(T_START_8H_MS + 180000), "0", "0", "0", "100.0"], [str(T_START_8H_MS + 120000), "0", "0", "0", "100.0"]]
        bitget_idx_p2 = [[str(T_START_8H_MS + 60000), "0", "0", "0", "100.0"], [str(T_START_8H_MS), "0", "0", "0", "100.0"]]

        payload = {
            "tStart4h": T_START_4H_MS,
            "tEnd4h": T_END_4H_MS,
            "tStart8h": T_START_8H_MS,
            "tEnd8h": T_END_8H_MS,
            "closes5": closes_5,
            "okxPepeMarks": okx_pepe_marks,
            "okxPepeIndexes": okx_pepe_indexes,
            "bitgetMarksP1": bitget_marks_p1,
            "bitgetMarksP2": bitget_marks_p2,
            "bitgetIdxP1": bitget_idx_p1,
            "bitgetIdxP2": bitget_idx_p2,
        }
        body = """
globalThis.fetch = async (url) => {
  REQUEST_URLS.push(url);

  // Binance
  if (url === "https://fapi.binance.com/fapi/v1/exchangeInfo") {
    return makeResp({
      symbols: [
        { symbol: "BTCUSDT", baseAsset: "BTC", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" },
        { symbol: "1000PEPEUSDT", baseAsset: "1000PEPE", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" },
      ],
    });
  }
  if (url === "https://fapi.binance.com/fapi/v1/fundingInfo") {
    return makeResp([
      { symbol: "1000PEPEUSDT", fundingIntervalHours: 4, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" },
    ]);
  }
  if (url.startsWith("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=")) {
    // Intentionally misleading lastFundingRate (0.019) to ensure adapter never reverse-solves from it.
    return makeResp({ nextFundingTime: INPUT.tEnd4h, interestRate: "0.0001", lastFundingRate: "0.019" });
  }
  if (url.startsWith("https://fapi.binance.com/fapi/v1/premiumIndexKlines?")) {
    return makeResp(INPUT.closes5.map((p, i) => [INPUT.tStart4h + i * 60000, "0", "0", "0", String(p)]));
  }

  // Bybit (paginated instruments-info + DESC klines)
  if (url.startsWith("https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000")) {
    if (!url.includes("cursor=")) {
      return makeResp({
        retCode: 0,
        result: {
          list: [{ symbol: "BTCUSDT", status: "Trading", contractType: "LinearPerpetual", quoteCoin: "USDT", fundingInterval: "480", upperFundingRate: "0.01", lowerFundingRate: "-0.01" }],
          nextPageCursor: "p2",
        },
      });
    }
    return makeResp({
      retCode: 0,
      result: {
        list: [{ symbol: "1000PEPEUSDT", status: "Trading", contractType: "LinearPerpetual", quoteCoin: "USDT", fundingInterval: "240", upperFundingRate: "0.02", lowerFundingRate: "-0.02" }],
        nextPageCursor: "",
      },
    });
  }
  if (url.startsWith("https://api.bybit.com/v5/market/tickers?")) {
    return makeResp({ retCode: 0, result: { list: [{ fundingRate: "0.0012", nextFundingTime: String(INPUT.tEnd4h) }] } });
  }
  if (url.startsWith("https://api.bybit.com/v5/market/premium-index-price-kline?")) {
    // Returned in DESC order on Bybit.
    const desc = INPUT.closes5.map((p, i) => [String(INPUT.tStart4h + i * 60000), "0", "0", "0", String(p)]).reverse();
    return makeResp({ retCode: 0, result: { list: desc } });
  }

  // Aster
  if (url === "https://fapi.asterdex.com/fapi/v1/fundingInfo") {
    return makeResp([
      { symbol: "1000PEPEUSDT", fundingIntervalHours: 4, fundingFeeCap: "0.025", fundingFeeFloor: "-0.025", interestRate: "0.0002" },
    ]);
  }
  if (url === "https://fapi.asterdex.com/fapi/v1/exchangeInfo") {
    return makeResp({
      symbols: [{ symbol: "1000PEPEUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }],
    });
  }
  if (url.startsWith("https://fapi.asterdex.com/fapi/v1/premiumIndex?symbol=")) {
    return makeResp({ nextFundingTime: INPUT.tEnd4h, interestRate: "0.0002", lastFundingRate: "0.024" });
  }
  if (url.startsWith("https://fapi.asterdex.com/fapi/v1/premiumIndexKlines?")) {
    return makeResp(INPUT.closes5.map((p, i) => [INPUT.tStart4h + i * 60000, "0", "0", "0", String(p)]));
  }

  // OKX (direct-first BTC, missing PEPE -> fallback instruments -> 1000PEPE-USDT-SWAP + gap fill)
  if (url === "https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP") {
    return makeResp({
      code: "0",
      data: [{
        instId: "BTC-USDT-SWAP",
        fundingTime: String(INPUT.tEnd8h),
        prevFundingTime: String(INPUT.tStart8h),
        fundingRate: "0.0003",
        minFundingRate: "-0.01",
        maxFundingRate: "0.01",
        interestRate: "0.0001",
        premium: "0.002",
        method: "next_period",
      }],
    });
  }
  if (url === "https://www.okx.com/api/v5/public/funding-rate?instId=PEPE-USDT-SWAP") {
    return makeResp({ code: "51001", msg: "Instrument ID doesn't exist", data: [] });
  }
  if (url === "https://www.okx.com/api/v5/public/funding-rate?instId=SHIB-USDT-SWAP") {
    return makeResp({ code: "0", data: [] });
  }
  if (url === "https://www.okx.com/api/v5/public/instruments?instType=SWAP") {
    return makeResp({
      code: "0",
      data: [
        { instId: "1000PEPE-USDT-SWAP", state: "live" },
        { instId: "1000000SHIB-USDT-SWAP", state: "live" },
      ],
    });
  }
  if (url === "https://www.okx.com/api/v5/public/funding-rate?instId=1000PEPE-USDT-SWAP") {
    return makeResp({
      code: "0",
      data: [{
        instId: "1000PEPE-USDT-SWAP",
        fundingTime: String(INPUT.tEnd8h),
        prevFundingTime: String(INPUT.tStart8h),
        fundingRate: "0.0011",
        minFundingRate: "-0.015",
        maxFundingRate: "0.015",
        interestRate: "0.0001",
        premium: "",
        method: "current_period",
      }],
    });
  }
  if (url === "https://www.okx.com/api/v5/public/funding-rate?instId=1000000SHIB-USDT-SWAP") {
    return makeResp({
      code: "0",
      data: [{
        instId: "1000000SHIB-USDT-SWAP",
        fundingTime: String(INPUT.tEnd8h),
        prevFundingTime: String(INPUT.tStart8h),
        fundingRate: "0.0004",
        minFundingRate: "-0.01",
        maxFundingRate: "0.01",
        interestRate: "0.0001",
        premium: "0.001",
        method: "current_period",
      }],
    });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/mark-price-candles?instId=BTC-USDT-SWAP")) {
    return makeResp({ code: "0", data: [[String(INPUT.tStart8h), "0", "0", "0", "100.2"]] });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/index-candles?instId=BTC-USDT&")) {
    return makeResp({ code: "0", data: [[String(INPUT.tStart8h), "0", "0", "0", "100.0"]] });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/mark-price-candles?instId=1000PEPE-USDT-SWAP")) {
    return makeResp({ code: "0", data: INPUT.okxPepeMarks });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/index-candles?instId=1000PEPE-USDT&")) {
    return makeResp({ code: "0", data: INPUT.okxPepeIndexes });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/mark-price-candles?instId=1000000SHIB-USDT-SWAP")) {
    return makeResp({ code: "0", data: [[String(INPUT.tStart8h), "0", "0", "0", "10.01"]] });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/index-candles?instId=1000000SHIB-USDT&")) {
    return makeResp({ code: "0", data: [[String(INPUT.tStart8h), "0", "0", "0", "10.0"]] });
  }
  if (url === "https://www.okx.com/api/v5/public/funding-rate?instId=NONEXISTENTXYZ999-USDT-SWAP") {
    return makeResp({ code: "0", data: [] });
  }

  // Gate (daily interest_rate / 3 -> 8h)
  if (url === "https://api.gateio.ws/api/v4/futures/usdt/contracts") {
    return makeResp([{ name: "1000PEPE_USDT", status: "trading", in_delisting: false }]);
  }
  if (url === "https://api.gateio.ws/api/v4/futures/usdt/contracts/1000PEPE_USDT") {
    return makeResp({
      name: "1000PEPE_USDT",
      funding_interval: 28800,
      funding_next_apply: INPUT.tEnd8h / 1000,
      funding_rate_limit: "0.015",
      interest_rate: "0.0003",
      mark_price: "100.6",
      index_price: "100.0",
      funding_rate_indicative: "0.001",
    });
  }
  if (url.includes("contract=mark_1000PEPE_USDT")) {
    return makeResp(INPUT.closes5.map((p, i) => ({ t: (INPUT.tStart8h + i * 60000) / 1000, c: String(100 * (1 + p)) })));
  }
  if (url.includes("contract=index_1000PEPE_USDT")) {
    return makeResp(INPUT.closes5.map((_, i) => ({ t: (INPUT.tStart8h + i * 60000) / 1000, c: "100" })));
  }

  // Bitget (2-page history-*-candles)
  if (url === "https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES") {
    return makeResp({ code: "00000", data: [{ symbol: "1000PEPEUSDT", symbolStatus: "normal", quoteCoin: "USDT", fundInterval: "8" }] });
  }
  if (url.startsWith("https://api.bitget.com/api/v2/mix/market/current-fund-rate?")) {
    return makeResp({ code: "00000", data: [{ fundingRateInterval: "8", minFundingRate: "-0.02", maxFundingRate: "0.02", nextUpdate: String(INPUT.tEnd8h), fundingRate: "0.001" }] });
  }
  if (url.startsWith("https://api.bitget.com/api/v2/mix/market/ticker?")) {
    return makeResp({ code: "00000", data: [{ markPrice: "100.4", indexPrice: "100.0", fundingRate: "0.001" }] });
  }
  if (url.includes("history-mark-candles")) {
    const isPage2 = url.includes("endTime=" + (INPUT.tStart8h + 120000));
    return makeResp({ code: "00000", data: isPage2 ? INPUT.bitgetMarksP2 : INPUT.bitgetMarksP1 });
  }
  if (url.includes("history-index-candles")) {
    const isPage2 = url.includes("endTime=" + (INPUT.tStart8h + 120000));
    return makeResp({ code: "00000", data: isPage2 ? INPUT.bitgetIdxP2 : INPUT.bitgetIdxP1 });
  }

  // Hyperliquid
  if (url === "https://api.hyperliquid.xyz/info") {
    return makeResp([
      { universe: [{ name: "BTC" }, { name: "kPEPE" }, { name: "DEAD" }, { name: "CAPPOS" }, { name: "CAPNEG" }] },
      [
        { funding: "0.0005", premium: "0.004" },
        { funding: "-0.0012", premium: "-0.01" },
        { funding: "0.0000125", premium: "0.0" },
        { funding: "0.005", premium: "0.06" },
        { funding: "-0.005", premium: "-0.06" },
      ],
    ]);
  }

  throw new Error("UNMOCKED_URL: " + url);
};

// 1. OKX direct-first fast path must NOT download instruments table.
const okxBtc = await fetchExchange("okx", "BTC");
const okxBtcUrls = REQUEST_URLS.slice();
const okxBtcUsedInstruments = okxBtcUrls.some((u) => u.includes("/public/instruments"));

// 2. OKX multiplier contract fallback (PEPE via 51001, SHIB via empty data[]).
const okxPepe = await fetchExchange("okx", "PEPE");
const okxShib = await fetchExchange("okx", "SHIB");
const okxUnlisted = await fetchExchange("okx", "NONEXISTENTXYZ999");

// 3. Other 6 exchanges (with multiplier contracts & Binance default fundingInfo fallback).
const binanceBtc = await fetchExchange("binance", "BTC");
const binancePepe = await fetchExchange("binance", "PEPE");
const bybitPepe = await fetchExchange("bybit", "PEPE");
const asterPepe = await fetchExchange("aster", "PEPE");
const gatePepe = await fetchExchange("gate", "PEPE");
const bitgetPepe = await fetchExchange("bitget", "PEPE");
const hlPepe = await fetchExchange("hyperliquid", "PEPE");
const hlDead = await fetchExchange("hyperliquid", "DEAD");
const hlCapPos = await fetchExchange("hyperliquid", "CAPPOS");
const hlCapNeg = await fetchExchange("hyperliquid", "CAPNEG");
const hlUnlisted = await fetchExchange("hyperliquid", "NONEXISTENTXYZ999");

const predOf = (r) => r.status === "ok" ? evaluateMarketPrediction({
  intervalHours: r.intervalHours,
  interest8h: r.interest8h,
  fMin: r.fMin,
  fMax: r.fMax,
  wTot: r.twap.wTot,
  wPast: r.twap.wPast,
  wRem: r.twap.wRem,
  sPast: r.twap.sPast,
  k: r.twap.k,
  M: r.twap.M,
  pBarPast: r.twap.pBarPast,
  pNow: r.pNow,
}) : null;

emit({
  okxBtc,
  okxBtcUsedInstruments,
  okxPepe,
  okxPepePred: predOf(okxPepe),
  okxShib,
  okxUnlisted,
  binanceBtc,
  binancePepe,
  bybitPepe,
  asterPepe,
  gatePepe,
  bitgetPepe,
  hlPepe,
  hlDead,
  hlCapPos,
  hlCapNeg,
  hlUnlisted,
  urls: REQUEST_URLS,
});
"""
        data = run_exchanges_harness(body, payload)
        expected_pbar_5 = make_twap_state(closes_5, 4)["pBarPast"]
        wrong_desc_pbar_5 = make_twap_state(list(reversed(closes_5)), 4)["pBarPast"]

        # Binance
        self.assertEqual(data["binanceBtc"]["contract"], "BTCUSDT")
        self.assertTrue(data["binanceBtc"]["flags"]["capDefaulted"])
        self.assertEqual(data["binanceBtc"]["intervalHours"], 8)
        self.assertEqual(data["binancePepe"]["contract"], "1000PEPEUSDT")
        self.assertEqual(data["binancePepe"]["multiplier"], "1000")
        self.assertEqual(data["binancePepe"]["intervalHours"], 4)
        self.assertAlmostEqual(data["binancePepe"]["twap"]["pBarPast"], expected_pbar_5, places=12)
        self.assertEqual(data["binancePepe"]["displayFundingRate"], 0.019)

        # Bybit (DESC order sorted ascending!)
        self.assertEqual(data["bybitPepe"]["contract"], "1000PEPEUSDT")
        self.assertEqual(data["bybitPepe"]["multiplier"], "1000")
        self.assertEqual(data["bybitPepe"]["intervalHours"], 4)
        self.assertTrue(any("instruments-info?category=linear&limit=1000&cursor=p2" in u for u in data["urls"]))
        self.assertAlmostEqual(data["bybitPepe"]["twap"]["pBarPast"], expected_pbar_5, places=12)
        self.assertNotAlmostEqual(data["bybitPepe"]["twap"]["pBarPast"], wrong_desc_pbar_5, places=6)

        # Aster
        self.assertEqual(data["asterPepe"]["contract"], "1000PEPEUSDT")
        self.assertEqual(data["asterPepe"]["multiplier"], "1000")
        self.assertAlmostEqual(data["asterPepe"]["fMax"], 0.025, places=12)
        self.assertAlmostEqual(data["asterPepe"]["fMin"], -0.025, places=12)
        self.assertAlmostEqual(data["asterPepe"]["interest8h"], 0.0002, places=12)
        self.assertAlmostEqual(data["asterPepe"]["twap"]["pBarPast"], expected_pbar_5, places=12)

        # OKX direct-first + next_period + 1000PEPE-USDT-SWAP multiplier + gap fill + unlisted
        self.assertFalse(data["okxBtcUsedInstruments"])
        self.assertEqual(data["okxBtc"]["contract"], "BTC-USDT-SWAP")
        self.assertTrue(data["okxBtc"]["flags"]["okxNextPeriod"])
        self.assertEqual(data["okxBtc"]["displayFundingNote"], "下节点已锁定")
        self.assertTrue(any("index-candles?instId=BTC-USDT&" in u for u in data["urls"]))

        self.assertEqual(data["okxPepe"]["contract"], "1000PEPE-USDT-SWAP")
        self.assertEqual(data["okxPepe"]["multiplier"], "1000")
        self.assertTrue(any("index-candles?instId=1000PEPE-USDT&" in u for u in data["urls"]))
        self.assertFalse(any("index-candles?instId=1000PEPE-USDT-SWAP" in u for u in data["urls"]))
        self.assertEqual(data["okxPepe"]["twap"]["observedCount"], 3)
        self.assertEqual(data["okxPepe"]["twap"]["filledCount"], 1)
        # Minutes 1..4: 0.001, 0.001 (filled), 0.004, 0.005 -> weighted sum / (1+2+3+4)
        expected_okx_pbar = (1 * 0.001 + 2 * 0.001 + 3 * 0.004 + 4 * 0.005) / 10.0
        self.assertAlmostEqual(data["okxPepe"]["twap"]["pBarPast"], expected_okx_pbar, places=12)
        self.assertAlmostEqual(data["okxPepe"]["pNow"], 0.005, places=12)  # fallback from empty fr.premium
        self.assertAlmostEqual(
            data["okxPepePred"]["pBarUpper"],
            0.015 + vf.CLAMP_BAND,
            places=12,
        )
        self.assertEqual(data["okxShib"]["contract"], "1000000SHIB-USDT-SWAP")
        self.assertEqual(data["okxShib"]["multiplier"], "1000000")
        self.assertTrue(any("index-candles?instId=1000000SHIB-USDT&" in u for u in data["urls"]))
        self.assertEqual(data["okxUnlisted"]["status"], "unlisted")

        # Gate daily interest_rate / 3
        self.assertEqual(data["gatePepe"]["contract"], "1000PEPE_USDT")
        self.assertEqual(data["gatePepe"]["multiplier"], "1000")
        self.assertAlmostEqual(data["gatePepe"]["interest8h"], 0.0001, places=12)
        self.assertAlmostEqual(data["gatePepe"]["fMax"], 0.015, places=12)
        self.assertAlmostEqual(data["gatePepe"]["fMin"], -0.015, places=12)
        self.assertAlmostEqual(data["gatePepe"]["pNow"], 0.006, places=12)
        self.assertAlmostEqual(data["gatePepe"]["twap"]["pBarPast"], expected_pbar_5, places=12)

        # Bitget 2-page history-*-candles
        self.assertEqual(data["bitgetPepe"]["contract"], "1000PEPEUSDT")
        self.assertEqual(data["bitgetPepe"]["multiplier"], "1000")
        self.assertEqual(sum(1 for u in data["urls"] if "history-mark-candles" in u), 2)
        self.assertEqual(sum(1 for u in data["urls"] if "history-index-candles" in u), 2)
        self.assertEqual(data["bitgetPepe"]["twap"]["k"], 4)
        expected_bg_pbar = (1 * 0.001 + 2 * 0.002 + 3 * 0.003 + 4 * 0.004) / 10.0
        self.assertAlmostEqual(data["bitgetPepe"]["twap"]["pBarPast"], expected_bg_pbar, places=12)

        # Hyperliquid equal-weight SMA + kPEPE multiplier + deadzone + capped
        self.assertEqual(data["hlPepe"]["contract"], "kPEPE")
        self.assertEqual(data["hlPepe"]["multiplier"], "1000")
        self.assertTrue(data["hlPepe"]["isHyperliquid"])
        self.assertEqual(data["hlPepe"]["twap"]["M"], 720)
        self.assertEqual(data["hlPepe"]["twap"]["k"], 360)
        self.assertAlmostEqual(data["hlPepe"]["twap"]["pBarPast"], 8 * -0.0012 - vf.CLAMP_BAND, places=12)
        self.assertTrue(data["hlDead"]["flags"]["hlDeadzone"])
        self.assertAlmostEqual(data["hlDead"]["twap"]["pBarPast"], 0.0001, places=12)
        self.assertTrue(data["hlCapPos"]["flags"]["hlCapped"])
        self.assertAlmostEqual(data["hlCapPos"]["twap"]["pBarPast"], 0.0405, places=12)
        self.assertTrue(data["hlCapNeg"]["flags"]["hlCapped"])
        self.assertAlmostEqual(data["hlCapNeg"]["twap"]["pBarPast"], -0.0405, places=12)
        self.assertEqual(data["hlUnlisted"]["status"], "unlisted")

    def test_okx_non_missing_error_skips_instruments_fallback(self) -> None:
        body = """
globalThis.fetch = async (url) => {
  REQUEST_URLS.push(url);
  if (url.includes("/public/funding-rate?")) {
    return makeResp({ code: "50011", msg: "Rate limit reached", data: [] });
  }
  throw new Error("UNEXPECTED_URL: " + url);
};
const res = await fetchExchange("okx", "BTC");
emit({ res, usedInstruments: REQUEST_URLS.some((u) => u.includes("/public/instruments")) });
"""
        data = run_exchanges_harness(body, {})
        self.assertEqual(data["res"]["status"], "error")
        self.assertIn("[funding-rate]", data["res"]["error"])
        self.assertIn("Rate limit", data["res"]["error"])
        self.assertFalse(data["usedInstruments"])

    def test_aster_graceful_when_exchange_info_fails(self) -> None:
        body = """
globalThis.fetch = async (url) => {
  if (url === "https://fapi.asterdex.com/fapi/v1/fundingInfo") {
    return makeResp([{ symbol: "BTCUSDT", fundingIntervalHours: 8, fundingFeeCap: "0.02", fundingFeeFloor: "-0.02" }]);
  }
  if (url === "https://fapi.asterdex.com/fapi/v1/exchangeInfo") {
    return makeResp({}, 503);
  }
  if (url.startsWith("https://fapi.asterdex.com/fapi/v1/premiumIndex?symbol=")) {
    return makeResp({ nextFundingTime: INPUT.tEnd8h, interestRate: "0.0001", lastFundingRate: "0.005" });
  }
  if (url.startsWith("https://fapi.asterdex.com/fapi/v1/premiumIndexKlines?")) {
    return makeResp([[INPUT.tStart8h, "0", "0", "0", "0.002"]]);
  }
  throw new Error("UNEXPECTED_URL: " + url);
};
emit(await fetchExchange("aster", "BTC"));
"""
        data = run_exchanges_harness(body, {"tStart8h": T_START_8H_MS, "tEnd8h": T_END_8H_MS})
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["contract"], "BTCUSDT")
        self.assertAlmostEqual(data["twap"]["pBarPast"], 0.002, places=12)


def run_app_scenario(search: str, action_js: str = "") -> Dict[str, Any]:
    driver = f"""
{JS_SHIM_PREAMBLE}
const INTERVALS = [];
globalThis.setInterval = (fn, ms) => {{
  const id = INTERVALS.length + 1;
  INTERVALS.push({{ id, fn, ms, cleared: false }});
  return id;
}};
globalThis.clearInterval = (id) => {{
  const item = INTERVALS.find((x) => x.id === id);
  if (item) item.cleared = true;
}};

if (typeof globalThis.URLSearchParams !== "function") {{
  globalThis.URLSearchParams = class URLSearchParams {{
    constructor(search = "") {{
      this.map = new Map();
      const raw = String(search || "").replace(/^\\?/, "");
      for (const part of raw.split("&")) {{
        if (!part) continue;
        const eq = part.indexOf("=");
        const k = decodeURIComponent((eq >= 0 ? part.slice(0, eq) : part).replace(/\\+/g, " "));
        const v = decodeURIComponent((eq >= 0 ? part.slice(eq + 1) : "").replace(/\\+/g, " "));
        this.map.set(k, v);
      }}
    }}
    get(k) {{ return this.map.has(k) ? this.map.get(k) : null; }}
    set(k, v) {{ this.map.set(String(k), String(v)); }}
    toString() {{
      const parts = [];
      for (const [k, v] of this.map.entries()) {{
        parts.push(encodeURIComponent(k) + "=" + encodeURIComponent(v));
      }}
      return parts.join("&");
    }}
  }};
}}

if (typeof globalThis.URL !== "function") {{
  globalThis.URL = class URL {{
    constructor(href) {{
      const str = String(href);
      const qIdx = str.indexOf("?");
      const hIdx = str.indexOf("#");
      const pathEnd = qIdx >= 0 ? qIdx : (hIdx >= 0 ? hIdx : str.length);
      this.base = str.slice(0, pathEnd);
      this.hash = hIdx >= 0 ? str.slice(hIdx) : "";
      const qRaw = qIdx >= 0 ? str.slice(qIdx + 1, hIdx >= 0 ? hIdx : str.length) : "";
      this.searchParams = new URLSearchParams(qRaw);
    }}
    toString() {{
      const qs = this.searchParams.toString();
      return this.base + (qs ? "?" + qs : "") + this.hash;
    }}
  }};
}}

class FakeNode {{
  constructor(tag) {{
    this.tagName = String(tag).toUpperCase();
    this.attrs = {{}};
    this.dataset = {{}};
    this.children = [];
    this.listeners = {{}};
    this.className = "";
    this.value = "";
    this.hidden = false;
    this.checked = false;
    this.disabled = false;
    this.focused = 0;
    this._text = "";
    this._html = "";
  }}
  get textContent() {{
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent).join("");
  }}
  set textContent(v) {{
    this._text = v === null || v === undefined ? "" : String(v);
    this.children = [];
  }}
  get innerHTML() {{ return this._html; }}
  set innerHTML(v) {{
    this._html = String(v);
    this.children = [];
    this._text = "";
  }}
  appendChild(child) {{
    this.children.push(child);
    return child;
  }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  addEventListener(type, fn) {{
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }}
  dispatch(type, ev = {{}}) {{
    const list = this.listeners[type] || [];
    for (const fn of list) fn({{ preventDefault() {{}}, stopPropagation() {{}}, ...ev }});
  }}
  focus() {{ this.focused += 1; }}
}}

const ELEMENT_MAP = new Map();
const getEl = (id) => {{
  if (!ELEMENT_MAP.has(id)) ELEMENT_MAP.set(id, new FakeNode("div"));
  return ELEMENT_MAP.get(id);
}};
const INPUT_EL = getEl("symbol-input");
INPUT_EL.value = "";
const CLEAR_BTN = getEl("clear-input-btn");
CLEAR_BTN.hidden = true;
const RECENT_GROUP = getEl("recent-group");
RECENT_GROUP.hidden = true;
const SLIDER_EL = getEl("scenario-slider");
SLIDER_EL.value = "0";
const META_THEME = new FakeNode("meta");
const DOC_EL = new FakeNode("html");
DOC_EL.dataset.theme = "dark";

const STORAGE = new Map();
globalThis.localStorage = {{
  getItem(k) {{ return STORAGE.has(k) ? STORAGE.get(k) : null; }},
  setItem(k, v) {{ STORAGE.set(String(k), String(v)); }},
}};

const REPLACE_CALLS = [];
const INITIAL_SEARCH = {json.dumps(search)};
const INITIAL_HREF = "https://surfacebuaa-maker.github.io/funding-cap-predictor/" + INITIAL_SEARCH;
globalThis.window = {{
  location: {{ href: INITIAL_HREF, search: INITIAL_SEARCH }},
  history: {{
    replaceState(_state, _title, nextUrl) {{
      REPLACE_CALLS.push(String(nextUrl));
      globalThis.window.location.href = String(nextUrl);
      const qIdx = String(nextUrl).indexOf("?");
      globalThis.window.location.search = qIdx >= 0 ? String(nextUrl).slice(qIdx) : "";
    }},
  }},
  matchMedia() {{ return {{ matches: false, addEventListener() {{}} }}; }},
}};

globalThis.document = {{
  documentElement: DOC_EL,
  visibilityState: "visible",
  getElementById: getEl,
  querySelector(sel) {{
    if (sel === 'meta[name="theme-color"]') return META_THEME;
    return null;
  }},
  querySelectorAll() {{ return []; }},
  createElement(tag) {{ return new FakeNode(tag); }},
  createElementNS(_ns, tag) {{ return new FakeNode(tag); }},
  createTextNode(text) {{
    const n = new FakeNode("#text");
    n.textContent = text;
    return n;
  }},
}};

const FETCH_URLS = [];
globalThis.fetch = async (url) => {{
  FETCH_URLS.push(String(url));
  return {{
    ok: false,
    status: 500,
    async json() {{ return {{}}; }},
  }};
}};

function emit(obj) {{
  const out = JSON.stringify(obj);
  if (typeof print === "function") print(out);
  else console.log(out);
}}

(async () => {{
  try {{
    await import("{APP_JS_URI}");
    const tick = () => new Promise((r) => {{ Promise.resolve().then(() => Promise.resolve().then(r)); }});
    await tick();
    await tick();
    {action_js}
    await tick();
    const body = getEl("matrix-body");
    emit({{
      fetchUrls: FETCH_URLS,
      replaceCalls: REPLACE_CALLS,
      storageKeys: Array.from(STORAGE.keys()),
      inputValue: getEl("symbol-input").value,
      inputFocused: getEl("symbol-input").focused,
      clearHidden: getEl("clear-input-btn").hidden,
      kpiSymbol: getEl("kpi-symbol").textContent,
      kpiUpdated: getEl("kpi-updated").textContent,
      kpiCoverage: getEl("kpi-coverage").textContent,
      kpiCoverageSub: getEl("kpi-coverage-sub").textContent,
      kpiCapped: getEl("kpi-capped").textContent,
      kpiCappedSub: getEl("kpi-capped-sub").textContent,
      kpiApproaching: getEl("kpi-approaching").textContent,
      kpiSoonest: getEl("kpi-soonest").textContent,
      scenarioStatus: getEl("scenario-status").textContent,
      scenarioClass: getEl("scenario-status").className,
      rowClasses: body.children.map((r) => r.className),
      bodyText: body.children.map((r) => r.textContent).join("\\n"),
      activeHotChips: getEl("hot-chips").children
        .filter((c) => c.className.includes("active"))
        .map((c) => c.textContent),
      intervalMsList: INTERVALS.filter((i) => !i.cleared).map((i) => i.ms),
      extra: globalThis.__extra || null,
    }});
  }} catch (err) {{
    const msg = err && err.stack ? err.stack : String(err);
    emit({{ __error: msg }});
  }}
}})();
"""
    _, data = vf.run_js_module(driver, timeout=20)
    if isinstance(data, dict) and "__error" in data:
        raise AssertionError(f"JS app harness error: {data['__error']}")
    return data


class TestAppInitialStateAndEmptyGuards(unittest.TestCase):
    def test_empty_and_blank_url_starts_unselected_without_requests(self) -> None:
        for search in ("", "?symbol=", "?symbol=%20%20", "?foo=bar"):
            with self.subTest(search=search):
                data = run_app_scenario(search)
                self.assertEqual(data["fetchUrls"], [])
                self.assertEqual(data["replaceCalls"], [])
                self.assertEqual(data["storageKeys"], [])
                self.assertEqual(data["inputValue"], "")
                self.assertTrue(data["clearHidden"])
                self.assertEqual(data["activeHotChips"], [])
                self.assertEqual(data["kpiSymbol"], "—")
                self.assertEqual(data["kpiUpdated"], "等待查询")
                self.assertEqual(data["kpiCoverage"], "0 / 7")
                self.assertEqual(data["kpiCoverageSub"], "并发只读公开接口")
                self.assertEqual(data["kpiCapped"], "0")
                self.assertEqual(data["kpiCappedSub"], "正满 0 · 负满 0")
                self.assertEqual(data["kpiApproaching"], "0")
                self.assertEqual(data["kpiSoonest"], "最近结算 —")
                self.assertEqual(data["rowClasses"], ["empty-state-row"])
                self.assertNotIn("error-row", " ".join(data["rowClasses"]))
                self.assertIn("暂未选择币种", data["bodyText"])

    def test_empty_state_interaction_guards(self) -> None:
        actions = """
// Refresh button click with empty symbol should focus input without fetching.
getEl("refresh-btn").dispatch("click");
// Empty and whitespace form submits should focus input without fetching.
getEl("symbol-input").value = "";
getEl("search-form").dispatch("submit");
getEl("symbol-input").value = "   ";
getEl("search-form").dispatch("submit");
getEl("symbol-input").value = "";
// Auto-refresh 30s tick with empty symbol should do nothing.
const autoEl = getEl("auto-refresh-toggle");
autoEl.checked = true;
autoEl.dispatch("change");
let autoTicked = 0;
for (const iv of INTERVALS) {
  if (!iv.cleared && iv.ms === 30000) {
    autoTicked += 1;
    iv.fn();
  }
}
// Scenario slider -> input -> reset should safely update pill and keep empty row.
const slider = getEl("scenario-slider");
slider.value = "2.5";
slider.dispatch("input");
const afterSlider = getEl("scenario-status").textContent;
const sInput = getEl("scenario-input");
sInput.value = "-1.25";
sInput.dispatch("input");
const afterInput = getEl("scenario-status").textContent;
getEl("scenario-reset").dispatch("click");
globalThis.__extra = { autoTicked, afterSlider, afterInput };
"""
        data = run_app_scenario("", actions)
        self.assertEqual(data["fetchUrls"], [])
        self.assertEqual(data["replaceCalls"], [])
        self.assertEqual(data["inputFocused"], 3)
        self.assertIn(30000, data["intervalMsList"])
        self.assertEqual(data["extra"]["autoTicked"], 1)
        self.assertEqual(data["rowClasses"], ["empty-state-row"])
        self.assertEqual(data["extra"]["afterSlider"], "情景推演：假设剩余溢价 +2.50%")
        self.assertEqual(data["extra"]["afterInput"], "情景推演：假设剩余溢价 -1.25%")
        self.assertEqual(data["scenarioStatus"], "实时模式（各所取当前 P_now）")
        self.assertEqual(data["kpiSymbol"], "—")

    def test_scenario_controls_update_status_text_when_empty(self) -> None:
        actions = """
const slider = getEl("scenario-slider");
slider.value = "2.5";
slider.dispatch("input");
"""
        data = run_app_scenario("", actions)
        self.assertEqual(data["fetchUrls"], [])
        self.assertEqual(data["rowClasses"], ["empty-state-row"])
        self.assertEqual(data["scenarioStatus"], "情景推演：假设剩余溢价 +2.50%")
        self.assertEqual(data["scenarioClass"], "scenario-pill simulated")

    def test_valid_url_symbol_still_auto_queries_and_blank_submit_keeps_state(self) -> None:
        actions = """
const initialInputValue = getEl("symbol-input").value;
const countBeforeBlank = FETCH_URLS.length;
getEl("symbol-input").value = "   ";
getEl("search-form").dispatch("submit");
await tick();
globalThis.__extra = {
  initialInputValue,
  blankDelta: FETCH_URLS.length - countBeforeBlank,
};
"""
        data = run_app_scenario("?symbol=BTC", actions)
        self.assertGreater(len(data["fetchUrls"]), 0)
        self.assertEqual(data["extra"]["initialInputValue"], "BTC")
        self.assertEqual(data["extra"]["blankDelta"], 0)
        self.assertFalse(data["clearHidden"])
        self.assertEqual(data["activeHotChips"], ["BTC"])
        self.assertTrue(any("?symbol=BTC" in u for u in data["replaceCalls"]))
        self.assertEqual(data["inputFocused"], 1)
        self.assertNotIn("empty-state-row", data["rowClasses"])

    def test_hot_chip_click_triggers_query_from_empty_state(self) -> None:
        actions = """
const ethChip = getEl("hot-chips").children.find((c) => c.textContent === "ETH");
if (!ethChip) throw new Error("Missing ETH hot chip");
ethChip.dispatch("click");
"""
        data = run_app_scenario("", actions)
        self.assertGreater(len(data["fetchUrls"]), 0)
        self.assertEqual(data["inputValue"], "ETH")
        self.assertFalse(data["clearHidden"])
        self.assertEqual(data["activeHotChips"], ["ETH"])
        self.assertTrue(any("?symbol=ETH" in u for u in data["replaceCalls"]))


class TestStaticZeroBuildGuard(unittest.TestCase):
    def test_static_pages_layout_preserved(self) -> None:
        for rel in ("index.html", "styles.css", "js/math.js", "js/exchanges.js", "js/svg.js", "js/app.js"):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing static asset: {rel}")
        self.assertFalse((REPO_ROOT / "package.json").exists(), "Zero-build static repo must not add package.json")
        html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('type="module"', html)
        self.assertIn("./js/app.js?v=20261230-1", html)
        self.assertIn("./styles.css?v=20261230-1", html)
        app_js = (REPO_ROOT / "js" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('symbol: "INIT"', app_js)
        self.assertNotIn('|| "INIT"', app_js)


if __name__ == "__main__":
    unittest.main()
