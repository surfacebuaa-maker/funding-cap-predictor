#!/usr/bin/env python3
"""Verify funding-cap formulas, JS/Python parity, Tier 1 settled backtest, and 7-exchange live parsing."""

import concurrent.futures
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
MATH_JS = REPO_ROOT / "js" / "math.js"
JSC_PATH = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc")
CLAMP_BAND = 0.0005
DEFAULT_I8H = 0.0001
HL_BASE_1H = 0.0000125
HL_CAP_EPS = 0.004999
HL_DEADZONE_EPS = 1e-9
HL_CAP_PBAR = 0.0405
MULTIPLIERS = ("", "1000", "10000", "100000", "1000000")


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def py_funding_from_pbar(
    p_bar: float,
    interval_hours: float,
    interest_8h: float = DEFAULT_I8H,
    f_min: float = -0.02,
    f_max: float = 0.02,
    band: float = CLAMP_BAND,
) -> float:
    raw = (p_bar + clamp(interest_8h - p_bar, -band, band)) * (interval_hours / 8.0)
    return clamp(raw, f_min, f_max)


def py_critical_pbars(
    interval_hours: float,
    interest_8h: float = DEFAULT_I8H,
    f_min: float = -0.02,
    f_max: float = 0.02,
    band: float = CLAMP_BAND,
) -> Tuple[Optional[float], Optional[float], bool, bool]:
    if interval_hours <= 0:
        return None, None, True, True
    inv_scale = 8.0 / interval_hours
    base_scaled = interest_8h * (interval_hours / 8.0)
    if f_max > base_scaled:
        p_upper = f_max * inv_scale + band
        u_deg = False
    else:
        p_upper = f_max * inv_scale - band
        u_deg = True
    if f_min < base_scaled:
        p_lower = f_min * inv_scale - band
        l_deg = False
    else:
        p_lower = f_min * inv_scale + band
        l_deg = True
    return p_upper, p_lower, u_deg, l_deg


def py_solve_remaining(w_tot: float, s_past: float, w_rem: float, p_target: Optional[float]) -> Optional[float]:
    if w_rem <= 0 or p_target is None:
        return None
    return (w_tot * p_target - s_past) / w_rem


def py_hl_state(live_funding: float, live_premium: float, now_ms: int) -> Dict[str, Any]:
    t_start = (now_ms // 3600000) * 3600000
    elapsed = clamp((now_ms - t_start) / 1000.0, 0.0, 3600.0)
    m = 720
    k = min(m, max(0, int(elapsed // 5)))
    w_tot = m
    w_past = k
    w_rem = m - k
    is_capped = False
    is_deadzone = False
    if abs(live_funding) >= HL_CAP_EPS:
        is_capped = True
        p_bar_past = HL_CAP_PBAR if live_funding > 0 else -HL_CAP_PBAR
    elif abs(live_funding - HL_BASE_1H) <= HL_DEADZONE_EPS:
        is_deadzone = True
        p_bar_past = DEFAULT_I8H
    elif live_funding > HL_BASE_1H:
        p_bar_past = 8.0 * live_funding + CLAMP_BAND
    else:
        p_bar_past = 8.0 * live_funding - CLAMP_BAND
    s_past = k * p_bar_past if k > 0 else 0.0
    return {
        "intervalHours": 1,
        "interest8h": DEFAULT_I8H,
        "fMin": -0.005,
        "fMax": 0.005,
        "M": m,
        "k": k,
        "wTot": w_tot,
        "wPast": w_past,
        "wRem": w_rem,
        "sPast": s_past,
        "pBarPast": p_bar_past if k > 0 else None,
        "pNow": live_premium,
        "isCapped": is_capped,
        "isDeadzone": is_deadzone,
    }


def py_eval_prediction(case: Dict[str, Any]) -> Dict[str, Any]:
    n = case["intervalHours"]
    i8 = case.get("interest8h", DEFAULT_I8H)
    f_min = case["fMin"]
    f_max = case["fMax"]
    w_tot = case["wTot"]
    w_rem = case["wRem"]
    s_past = case["sPast"]
    p_now = case["pNow"]
    assumed = case.get("assumedRemainingPremium")
    used = assumed if assumed is not None else p_now
    p_bar_pred = (s_past + w_rem * used) / w_tot if w_tot > 0 else p_now
    f_pred = py_funding_from_pbar(p_bar_pred, n, i8, f_min, f_max)
    p_upper, p_lower, u_deg, l_deg = py_critical_pbars(n, i8, f_min, f_max)
    p_cap = py_solve_remaining(w_tot, s_past, w_rem, p_upper)
    p_floor = py_solve_remaining(w_tot, s_past, w_rem, p_lower)
    return {
        "pBarPred": p_bar_pred,
        "fPred": f_pred,
        "pBarUpper": p_upper,
        "pBarLower": p_lower,
        "upperDegenerate": u_deg,
        "lowerDegenerate": l_deg,
        "pCap": p_cap,
        "pFloor": p_floor,
        "pCapLockHint": p_cap is not None and p_cap < 0,
        "pFloorLockHint": p_floor is not None and p_floor > 0,
    }


def run_js_parity_check() -> bool:
    print("=== [1/3] JS <-> Python 核心公式一致性校验 (< 1e-12) ===")
    eval_cases = [
        {"name": "1h_normal", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 60, "k": 30, "wTot": 1830, "wPast": 465, "wRem": 1365, "sPast": 465 * 0.002, "pBarPast": 0.002, "pNow": 0.004, "assumedRemainingPremium": None},
        {"name": "4h_pos_cap_likely_lock", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * 0.06, "pBarPast": 0.06, "pNow": 0.02, "assumedRemainingPremium": None},
        {"name": "4h_neg_floor_likely_lock", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * -0.06, "pBarPast": -0.06, "pNow": -0.02, "assumedRemainingPremium": None},
        {"name": "8h_deadzone", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "M": 480, "k": 240, "wTot": 115440, "wPast": 28920, "wRem": 86520, "sPast": 28920 * 0.0002, "pBarPast": 0.0002, "pNow": -0.0001, "assumedRemainingPremium": None},
        {"name": "8h_simulated", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "M": 480, "k": 100, "wTot": 115440, "wPast": 5050, "wRem": 110390, "sPast": 5050 * 0.001, "pBarPast": 0.001, "pNow": 0.001, "assumedRemainingPremium": 0.005},
        {"name": "locked_wrem_0", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 240, "wTot": 28920, "wPast": 28920, "wRem": 0, "sPast": 28920 * -0.05, "pBarPast": -0.05, "pNow": 0.1, "assumedRemainingPremium": None},
        {"name": "degenerate_fmax_below_base", "intervalHours": 8, "interest8h": 0.001, "fMin": -0.005, "fMax": 0.0005, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 0.0, "pBarPast": 0.0, "pNow": 0.0002, "assumedRemainingPremium": None},
        {"name": "degenerate_fmin_above_base", "intervalHours": 8, "interest8h": -0.001, "fMin": -0.0005, "fMax": 0.005, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 0.0, "pBarPast": 0.0, "pNow": -0.0002, "assumedRemainingPremium": None},
    ]
    hl_cases = [
        {"name": "hl_pos_normal", "funding": 0.0005, "premium": 0.004, "nowMs": 1797913800000},
        {"name": "hl_neg_normal", "funding": -0.0012, "premium": -0.01, "nowMs": 1797913800000},
        {"name": "hl_deadzone", "funding": 0.0000125, "premium": -0.0002, "nowMs": 1797913800000},
        {"name": "hl_pos_capped", "funding": 0.005, "premium": 0.055, "nowMs": 1797913800000},
        {"name": "hl_neg_capped", "funding": -0.005, "premium": -0.056, "nowMs": 1797913800000},
        {"name": "hl_start_of_hour", "funding": 0.0001, "premium": 0.002, "nowMs": 1797912000000},
        {"name": "hl_end_of_hour", "funding": 0.0008, "premium": 0.009, "nowMs": 1797915600000},
    ]

    runtime = None
    if JSC_PATH.exists():
        runtime = ("jsc", str(JSC_PATH))
    elif shutil.which("node"):
        runtime = ("node", shutil.which("node"))
    else:
        print("[SKIP] 未找到 jsc 或 node 运行时")
        return False

    payload = json.dumps({"evalCases": eval_cases, "hlCases": hl_cases})
    driver_code = f"""
import {{ evaluateMarketPrediction, computeHyperliquidState }} from "{MATH_JS.as_uri()}";
const input = {payload};
const evalOut = input.evalCases.map((c) => ({{ name: c.name, res: evaluateMarketPrediction(c) }}));
const hlOut = input.hlCases.map((c) => {{
  const st = computeHyperliquidState(c.funding, c.premium, c.nowMs);
  const pred = evaluateMarketPrediction(st);
  return {{ name: c.name, st, pred }};
}});
const out = JSON.stringify({{ evalOut, hlOut }});
if (typeof print === "function") print(out); else console.log(out);
"""
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as tf:
        tf.write(driver_code)
        tmp_path = tf.name
    try:
        cmd = [runtime[1], "-m", tmp_path] if runtime[0] == "jsc" else [runtime[1], tmp_path]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10)
        js_data = json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        os.unlink(tmp_path)

    max_err = 0.0
    for c, js_item in zip(eval_cases, js_data["evalOut"]):
        py_res = py_eval_prediction(c)
        js_res = js_item["res"]
        for field in ("pBarPred", "fPred", "pBarUpper", "pBarLower", "pCap", "pFloor"):
            pv, jv = py_res[field], js_res[field]
            if pv is None or jv is None:
                assert pv is None and jv is None, f"{c['name']}.{field} mismatch: py={pv} js={jv}"
            else:
                diff = abs(pv - jv)
                max_err = max(max_err, diff)
                assert diff < 1e-12, f"{c['name']}.{field} diff={diff} (py={pv}, js={jv})"
        for bfield in ("upperDegenerate", "lowerDegenerate", "pCapLockHint", "pFloorLockHint"):
            assert py_res[bfield] == js_res[bfield], f"{c['name']}.{bfield} mismatch"

    for c, js_item in zip(hl_cases, js_data["hlOut"]):
        py_st = py_hl_state(c["funding"], c["premium"], c["nowMs"])
        py_pred = py_eval_prediction(py_st)
        js_st = js_item["st"]
        js_pred = js_item["pred"]
        assert py_st["k"] == js_st["k"], f"{c['name']}.k mismatch"
        assert py_st["isCapped"] == js_st["isCapped"], f"{c['name']}.isCapped mismatch"
        assert py_st["isDeadzone"] == js_st["isDeadzone"], f"{c['name']}.isDeadzone mismatch"
        for field in ("sPast", "pBarPast"):
            pv, jv = py_st[field], js_st[field]
            if pv is None or jv is None:
                assert pv is None and jv is None
            else:
                diff = abs(pv - jv)
                max_err = max(max_err, diff)
                assert diff < 1e-12, f"{c['name']}.{field} diff={diff}"
        for field in ("pBarPred", "fPred", "pCap", "pFloor"):
            pv, jv = py_pred[field], js_pred[field]
            if pv is None or jv is None:
                assert pv is None and jv is None
            else:
                diff = abs(pv - jv)
                max_err = max(max_err, diff)
                assert diff < 1e-12, f"{c['name']}.{field} diff={diff}"

    print(f"[PASS] runtime={runtime[0]} cases={len(eval_cases) + len(hl_cases)} max_abs_err={max_err:.3e}")
    return True


def http_json(url: str, method: str = "GET", body: Optional[dict] = None, timeout: int = 12) -> Any:
    hdrs = {"User-Agent": "funding-cap-predictor-verify/1.0"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def twap_from_closes(closes: List[float], interval_hours: float, i8: float, f_min: float, f_max: float) -> Tuple[float, float]:
    m = len(closes)
    w_tot = m * (m + 1) / 2.0
    s = sum((i + 1) * p for i, p in enumerate(closes))
    p_bar = s / w_tot
    return py_funding_from_pbar(p_bar, interval_hours, i8, f_min, f_max), p_bar


def run_tier1_backtest() -> None:
    print("\n=== [2/3] Tier 1 已结算历史周期回归验证 (1h / 4h / 8h 高费率合约) ===")
    bfi = {x["symbol"]: x for x in http_json("https://fapi.binance.com/fapi/v1/fundingInfo")}
    bei = http_json("https://fapi.binance.com/fapi/v1/exchangeInfo")["symbols"]
    b_trading = {
        s["symbol"]
        for s in bei
        if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT"
    }
    bpi = http_json("https://fapi.binance.com/fapi/v1/premiumIndex")
    by_iv: Dict[int, List[Tuple[float, str, float, float]]] = {1: [], 4: [], 8: []}
    for row in bpi:
        sym = row["symbol"]
        if sym not in b_trading:
            continue
        fi = bfi.get(sym, {})
        iv = int(fi.get("fundingIntervalHours", 8))
        if iv in by_iv:
            fr = float(row["lastFundingRate"])
            cap = float(fi.get("adjustedFundingRateCap", 0.02))
            flr = float(fi.get("adjustedFundingRateFloor", -0.02))
            by_iv[iv].append((abs(fr), sym, flr, cap))

    chosen_binance = []
    for iv in (1, 4, 8):
        by_iv[iv].sort(reverse=True)
        for _, sym, flr, cap in by_iv[iv][:2]:
            chosen_binance.append((sym, iv, flr, cap))

    print(f"{'Venue':<8} {'Symbol':<14} {'N':>3} {'M':>4} {'Pred':>10} {'Actual':>10} {'Err(bp)':>9} {'P_bar':>9}")
    print("-" * 74)

    for sym, iv, flr, cap in chosen_binance:
        hist = http_json(f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={sym}&limit=3")
        last = hist[-1]
        t_end = round(int(last["fundingTime"]) / 60000) * 60000
        t_start = t_end - iv * 3600000
        actual = float(last["fundingRate"])
        kl = http_json(
            f"https://fapi.binance.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&endTime={t_end - 1}&limit=1000"
        )
        closes = [float(x[4]) for x in kl]
        pred, p_bar = twap_from_closes(closes, iv, DEFAULT_I8H, flr, cap)
        print(f"{'Binance':<8} {sym:<14} {iv:>2}h {len(closes):>4} {pred*100:>9.5f}% {actual*100:>9.5f}% {(pred-actual)*10000:>+8.3f}bp {p_bar*100:>8.4f}%")

    for sym in ("BTCUSDT", "INITUSDT"):
        ii = http_json(f"https://api.bybit.com/v5/market/instruments-info?category=linear&symbol={sym}")["result"]["list"][0]
        iv = int(ii["fundingInterval"]) / 60.0
        flr, cap = float(ii["lowerFundingRate"]), float(ii["upperFundingRate"])
        hist = http_json(f"https://api.bybit.com/v5/market/funding/history?category=linear&symbol={sym}&limit=2")["result"]["list"]
        last = hist[0]
        t_end = round(int(last["fundingRateTimestamp"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        actual = float(last["fundingRate"])
        kl = http_json(
            f"https://api.bybit.com/v5/market/premium-index-price-kline?category=linear&symbol={sym}&interval=1&start={t_start}&end={t_end - 60000}&limit=1000"
        )["result"]["list"]
        kl.sort(key=lambda x: int(x[0]))
        closes = [float(x[4]) for x in kl]
        pred, p_bar = twap_from_closes(closes, iv, DEFAULT_I8H, flr, cap)
        print(f"{'Bybit':<8} {sym:<14} {iv:>2g}h {len(closes):>4} {pred*100:>9.5f}% {actual*100:>9.5f}% {(pred-actual)*10000:>+8.3f}bp {p_bar*100:>8.4f}%")

    afi = {x["symbol"]: x for x in http_json("https://fapi.asterdex.com/fapi/v1/fundingInfo")}
    for sym in ("BTCUSDT", "INITUSDT"):
        fi = afi[sym]
        iv = float(fi["fundingIntervalHours"])
        flr, cap = float(fi["fundingFeeFloor"]), float(fi["fundingFeeCap"])
        i8 = float(fi.get("interestRate", DEFAULT_I8H))
        hist = http_json(f"https://fapi.asterdex.com/fapi/v1/fundingRate?symbol={sym}&limit=3")
        last = hist[-1]
        t_end = round(int(last["fundingTime"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        actual = float(last["fundingRate"])
        kl = http_json(
            f"https://fapi.asterdex.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&endTime={t_end - 1}&limit=1000"
        )
        closes = [float(x[4]) for x in kl]
        pred, p_bar = twap_from_closes(closes, iv, i8, flr, cap)
        print(f"{'Aster':<8} {sym:<14} {iv:>2g}h {len(closes):>4} {pred*100:>9.5f}% {actual*100:>9.5f}% {(pred-actual)*10000:>+8.3f}bp {p_bar*100:>8.4f}%")


def probe_all_7_for_symbol(base: str, catalogs: Dict[str, Any]) -> List[Dict[str, Any]]:
    def probe_binance() -> Dict[str, Any]:
        cat = catalogs["binance"]
        sym = next((f"{m}{base}USDT" for m in MULTIPLIERS if f"{m}{base}USDT" in cat), None)
        if not sym:
            return {"venue": "Binance", "status": "unlisted"}
        fi = cat[sym]
        iv = float(fi["fundingIntervalHours"])
        flr, cap = float(fi["adjustedFundingRateFloor"]), float(fi["adjustedFundingRateCap"])
        pi = http_json(f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={sym}")
        t_end = round(int(pi["nextFundingTime"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        kl = http_json(f"https://fapi.binance.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&limit=1000")
        closes = [float(x[4]) for x in kl if t_start <= round(int(x[0]) / 60000) * 60000 < t_end]
        m = int(round(iv * 60))
        k = len(closes)
        w_tot = m * (m + 1) / 2.0
        w_past = k * (k + 1) / 2.0
        s_past = sum((i + 1) * p for i, p in enumerate(closes))
        ev = py_eval_prediction({"intervalHours": iv, "interest8h": float(pi["interestRate"]), "fMin": flr, "fMax": cap, "wTot": w_tot, "wRem": w_tot - w_past, "sPast": s_past, "pNow": closes[-1]})
        return {"venue": "Binance", "status": "ok", "contract": sym, "N": iv, "k": k, "M": m, **ev}

    def probe_bybit() -> Dict[str, Any]:
        cat = catalogs["bybit"]
        sym = next((f"{m}{base}USDT" for m in MULTIPLIERS if f"{m}{base}USDT" in cat), None)
        if not sym:
            return {"venue": "Bybit", "status": "unlisted"}
        ii = cat[sym]
        iv = float(ii["fundingInterval"]) / 60.0
        flr, cap = float(ii["lowerFundingRate"]), float(ii["upperFundingRate"])
        tk = http_json(f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={sym}")["result"]["list"][0]
        t_end = round(int(tk["nextFundingTime"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        kl = http_json(f"https://api.bybit.com/v5/market/premium-index-price-kline?category=linear&symbol={sym}&interval=1&start={t_start}&limit=1000")["result"]["list"]
        kl.sort(key=lambda x: int(x[0]))
        closes = [float(x[4]) for x in kl if t_start <= round(int(x[0]) / 60000) * 60000 < t_end]
        m = int(round(iv * 60))
        k = len(closes)
        w_tot = m * (m + 1) / 2.0
        w_past = k * (k + 1) / 2.0
        s_past = sum((i + 1) * p for i, p in enumerate(closes))
        ev = py_eval_prediction({"intervalHours": iv, "interest8h": DEFAULT_I8H, "fMin": flr, "fMax": cap, "wTot": w_tot, "wRem": w_tot - w_past, "sPast": s_past, "pNow": closes[-1]})
        return {"venue": "Bybit", "status": "ok", "contract": sym, "N": iv, "k": k, "M": m, **ev}

    def probe_aster() -> Dict[str, Any]:
        cat = catalogs["aster"]
        sym = next((f"{m}{base}USDT" for m in MULTIPLIERS if f"{m}{base}USDT" in cat), None)
        if not sym:
            return {"venue": "Aster", "status": "unlisted"}
        fi = cat[sym]
        iv = float(fi["fundingIntervalHours"])
        flr, cap = float(fi["fundingFeeFloor"]), float(fi["fundingFeeCap"])
        pi = http_json(f"https://fapi.asterdex.com/fapi/v1/premiumIndex?symbol={sym}")
        t_end = round(int(pi["nextFundingTime"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        kl = http_json(f"https://fapi.asterdex.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&limit=1000")
        closes = [float(x[4]) for x in kl if t_start <= round(int(x[0]) / 60000) * 60000 < t_end]
        m = int(round(iv * 60))
        k = len(closes)
        w_tot = m * (m + 1) / 2.0
        w_past = k * (k + 1) / 2.0
        s_past = sum((i + 1) * p for i, p in enumerate(closes))
        ev = py_eval_prediction({"intervalHours": iv, "interest8h": float(pi["interestRate"]), "fMin": flr, "fMax": cap, "wTot": w_tot, "wRem": w_tot - w_past, "sPast": s_past, "pNow": closes[-1]})
        return {"venue": "Aster", "status": "ok", "contract": sym, "N": iv, "k": k, "M": m, **ev}

    def probe_okx() -> Dict[str, Any]:
        cat = catalogs["okx"]
        sym = next((f"{m}{base}-USDT-SWAP" for m in MULTIPLIERS if f"{m}{base}-USDT-SWAP" in cat), None)
        if not sym:
            return {"venue": "OKX", "status": "unlisted"}
        idx_id = sym[:-5]
        fr = http_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={sym}")["data"][0]
        t_end = round(int(fr["fundingTime"]) / 60000) * 60000
        prev_t = int(fr["prevFundingTime"])
        iv = max(1.0, round((t_end - prev_t) / 3600000.0, 2))
        t_start = int(t_end - iv * 3600000)

        def paged(ep: str, inst: str) -> Dict[int, float]:
            out: Dict[int, float] = {}
            after = ""
            for _ in range(3):
                url = f"https://www.okx.com/api/v5/market/{ep}?instId={inst}&bar=1m&limit=300" + (f"&after={after}" if after else "")
                rows = http_json(url)["data"]
                if not rows:
                    break
                oldest = min(round(int(r[0]) / 60000) * 60000 for r in rows)
                for r in rows:
                    out[round(int(r[0]) / 60000) * 60000] = float(r[4])
                if oldest <= t_start:
                    break
                after = str(oldest)
            return out

        mk = paged("mark-price-candles", sym)
        ix = paged("index-candles", idx_id)
        ts_list = sorted(t for t in mk if t_start <= t < t_end and t in ix)
        closes = [(mk[t] - ix[t]) / ix[t] for t in ts_list]
        m = int(round(iv * 60))
        k = len(closes)
        w_tot = m * (m + 1) / 2.0
        w_past = k * (k + 1) / 2.0
        s_past = sum((i + 1) * p for i, p in enumerate(closes))
        p_now = float(fr["premium"]) if fr.get("premium") not in (None, "") else closes[-1]
        ev = py_eval_prediction({"intervalHours": iv, "interest8h": float(fr["interestRate"]), "fMin": float(fr["minFundingRate"]), "fMax": float(fr["maxFundingRate"]), "wTot": w_tot, "wRem": w_tot - w_past, "sPast": s_past, "pNow": p_now})
        return {"venue": "OKX", "status": "ok", "contract": sym, "N": iv, "k": k, "M": m, "note": fr.get("method"), **ev}

    def probe_gate() -> Dict[str, Any]:
        cat = catalogs["gate"]
        sym = next((f"{m}{base}_USDT" for m in MULTIPLIERS if f"{m}{base}_USDT" in cat), None)
        if not sym:
            return {"venue": "Gate", "status": "unlisted"}
        ct = http_json(f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{sym}")
        iv = float(ct["funding_interval"]) / 3600.0
        t_end = round(int(ct["funding_next_apply"]) * 1000 / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        to_s = int(time.time())
        from_s = int(t_start // 1000)
        mk = {round(int(r["t"]) * 1000 / 60000) * 60000: float(r["c"]) for r in http_json(f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=mark_{sym}&interval=1m&from={from_s}&to={to_s}")}
        ix = {round(int(r["t"]) * 1000 / 60000) * 60000: float(r["c"]) for r in http_json(f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=index_{sym}&interval=1m&from={from_s}&to={to_s}")}
        ts_list = sorted(t for t in mk if t_start <= t < t_end and t in ix)
        closes = [(mk[t] - ix[t]) / ix[t] for t in ts_list]
        m = int(round(iv * 60))
        k = len(closes)
        w_tot = m * (m + 1) / 2.0
        w_past = k * (k + 1) / 2.0
        s_past = sum((i + 1) * p for i, p in enumerate(closes))
        p_now = (float(ct["mark_price"]) - float(ct["index_price"])) / float(ct["index_price"])
        lim = abs(float(ct["funding_rate_limit"]))
        ev = py_eval_prediction({"intervalHours": iv, "interest8h": float(ct["interest_rate"]) / 3.0, "fMin": -lim, "fMax": lim, "wTot": w_tot, "wRem": w_tot - w_past, "sPast": s_past, "pNow": p_now})
        return {"venue": "Gate", "status": "ok", "contract": sym, "N": iv, "k": k, "M": m, **ev}

    def probe_bitget() -> Dict[str, Any]:
        cat = catalogs["bitget"]
        sym = next((f"{m}{base}USDT" for m in MULTIPLIERS if f"{m}{base}USDT" in cat), None)
        if not sym:
            return {"venue": "Bitget", "status": "unlisted"}
        fr = http_json(f"https://api.bitget.com/api/v2/mix/market/current-fund-rate?symbol={sym}&productType=USDT-FUTURES")["data"][0]
        tk = http_json(f"https://api.bitget.com/api/v2/mix/market/ticker?symbol={sym}&productType=USDT-FUTURES")["data"][0]
        iv = float(fr["fundingRateInterval"])
        t_end = round(int(fr["nextUpdate"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)

        def paged(ep: str) -> Dict[int, float]:
            out: Dict[int, float] = {}
            end_t = int(time.time() * 1000) + 60000
            for _ in range(3):
                rows = http_json(f"https://api.bitget.com/api/v2/mix/market/{ep}?symbol={sym}&productType=USDT-FUTURES&granularity=1m&limit=200&endTime={end_t}")["data"]
                if not rows:
                    break
                oldest = min(round(int(r[0]) / 60000) * 60000 for r in rows)
                for r in rows:
                    out[round(int(r[0]) / 60000) * 60000] = float(r[4])
                if oldest <= t_start:
                    break
                end_t = oldest
            return out

        mk = paged("history-mark-candles")
        ix = paged("history-index-candles")
        ts_list = sorted(t for t in mk if t_start <= t < t_end and t in ix)
        closes = [(mk[t] - ix[t]) / ix[t] for t in ts_list]
        m = int(round(iv * 60))
        k = len(closes)
        w_tot = m * (m + 1) / 2.0
        w_past = k * (k + 1) / 2.0
        s_past = sum((i + 1) * p for i, p in enumerate(closes))
        p_now = (float(tk["markPrice"]) - float(tk["indexPrice"])) / float(tk["indexPrice"])
        ev = py_eval_prediction({"intervalHours": iv, "interest8h": DEFAULT_I8H, "fMin": float(fr["minFundingRate"]), "fMax": float(fr["maxFundingRate"]), "wTot": w_tot, "wRem": w_tot - w_past, "sPast": s_past, "pNow": p_now})
        return {"venue": "Bitget", "status": "ok", "contract": sym, "N": iv, "k": k, "M": m, **ev}

    def probe_hl() -> Dict[str, Any]:
        hl_map = catalogs["hl"]
        hit = next((hl_map[c] for c in (base, f"k{base}", f"1000{base}", f"10000{base}") if c in hl_map), None)
        if not hit:
            return {"venue": "HL", "status": "unlisted"}
        name, ctx = hit
        st = py_hl_state(float(ctx["funding"]), float(ctx["premium"]), int(time.time() * 1000))
        ev = py_eval_prediction(st)
        note = "capped" if st["isCapped"] else ("deadzone" if st["isDeadzone"] else "normal")
        return {"venue": "HL", "status": "ok", "contract": name, "N": 1, "k": st["k"], "M": st["M"], "note": note, **ev}

    fns = [probe_binance, probe_bybit, probe_aster, probe_okx, probe_gate, probe_bitget, probe_hl]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        futs = [ex.submit(fn) for fn in fns]
        for f in futs:
            results.append(f.result())
    return results


def main() -> int:
    ok_parity = run_js_parity_check()
    if not ok_parity:
        return 1
    run_tier1_backtest()

    print("\n=== [3/3] 7 所并发解析实盘验证 (BTC / INIT / PEPE / 不存在币容错) ===")
    catalogs = {
        "binance": {x["symbol"]: x for x in http_json("https://fapi.binance.com/fapi/v1/fundingInfo")},
        "bybit": {x["symbol"]: x for x in http_json("https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000")["result"]["list"] if x.get("status") == "Trading"},
        "aster": {x["symbol"]: x for x in http_json("https://fapi.asterdex.com/fapi/v1/fundingInfo")},
        "okx": {x["instId"]: x for x in http_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP")["data"] if x.get("state") == "live"},
        "gate": {x["name"]: x for x in http_json("https://api.gateio.ws/api/v4/futures/usdt/contracts") if x.get("status") == "trading"},
        "bitget": {x["symbol"]: x for x in http_json("https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES")["data"] if x.get("symbolStatus") == "normal"},
        "hl": {},
    }
    hl_raw = http_json("https://api.hyperliquid.xyz/info", method="POST", body={"type": "metaAndAssetCtxs"})
    for u, c in zip(hl_raw[0]["universe"], hl_raw[1]):
        catalogs["hl"][u["name"]] = (u["name"], c)

    all_ok = True
    for sym in ("BTC", "INIT", "PEPE", "NONEXISTENTXYZ999"):
        print(f"\n-- Symbol: {sym} --")
        rows = probe_all_7_for_symbol(sym, catalogs)
        for r in rows:
            if r["status"] == "ok":
                p_cap_s = f"{r['pCap']*100:+.2f}%" if r["pCap"] is not None else "LOCKED"
                p_flr_s = f"{r['pFloor']*100:+.2f}%" if r["pFloor"] is not None else "LOCKED"
                extra = f" [{r['note']}]" if r.get("note") else ""
                print(
                    f"  {r['venue']:<8} {r['contract']:<16} N={r['N']:g}h k={r['k']:>3}/{r['M']:<3} "
                    f"F_pred={r['fPred']*100:>+8.4f}% p_cap={p_cap_s:<9} p_floor={p_flr_s:<9}{extra}"
                )
            elif r["status"] == "unlisted":
                print(f"  {r['venue']:<8} UNLISTED")
                if sym != "NONEXISTENTXYZ999":
                    all_ok = False
            else:
                print(f"  {r['venue']:<8} ERROR: {r}")
                all_ok = False

    if not all_ok:
        print("\n[FAIL] 部分预期已上架标的未命中或解析失败")
        return 1
    print("\n[PASS] 全部 7 所并发解析与乘数映射验证通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
