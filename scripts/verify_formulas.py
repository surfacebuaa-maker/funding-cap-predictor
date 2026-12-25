#!/usr/bin/env python3
"""Verify funding-cap formulas, JS/Python parity, Tier 1 settled backtest, and 7-exchange live parsing."""

import argparse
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


def js_round(x: float) -> int:
    return math.floor(x + 0.5)


def find_js_runtime() -> Optional[Tuple[str, str]]:
    if JSC_PATH.exists():
        return ("jsc", str(JSC_PATH))
    node_bin = shutil.which("node")
    if node_bin:
        return ("node", node_bin)
    return None


def run_js_module(driver_code: str, timeout: int = 15) -> Tuple[str, Any]:
    runtime = find_js_runtime()
    if runtime is None:
        raise RuntimeError("未找到 jsc 或 node 运行时")
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as tf:
        tf.write(driver_code)
        tmp_path = tf.name
    try:
        cmd = [runtime[1], "-m", tmp_path] if runtime[0] == "jsc" else [runtime[1], tmp_path]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=timeout)
        lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
        if not lines:
            raise RuntimeError(f"JS runtime ({runtime[0]}) returned empty stdout")
        return runtime[0], json.loads(lines[-1])
    finally:
        os.unlink(tmp_path)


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


def py_linear_twap_state(
    samples: List[Dict[str, Any]],
    interval_hours: float,
    t_start_ms: Optional[float] = None,
) -> Dict[str, Any]:
    m = max(1, js_round(interval_hours * 60))
    w_tot = m * (m + 1) / 2.0

    valid = [
        s for s in (samples or [])
        if isinstance(s, dict)
        and isinstance(s.get("p"), (int, float))
        and math.isfinite(s["p"])
        and isinstance(s.get("ts"), (int, float))
        and math.isfinite(s["ts"])
    ]
    if not valid:
        return {
            "M": m,
            "k": 0,
            "wTot": w_tot,
            "wPast": 0,
            "wRem": w_tot,
            "sPast": 0,
            "pBarPast": None,
            "observedCount": 0,
            "filledCount": 0,
        }

    ordered = sorted(valid, key=lambda s: s["ts"])
    base_ts = t_start_ms if (t_start_ms is not None and math.isfinite(t_start_ms)) else ordered[0]["ts"]
    by_minute: Dict[int, Dict[str, Any]] = {}
    for s in ordered:
        idx = js_round((s["ts"] - base_ts) / 60000.0) + 1
        if 1 <= idx <= m:
            by_minute[idx] = {"ts": base_ts + (idx - 1) * 60000.0, "p": float(s["p"]), "filled": False}

    keys = sorted(by_minute.keys())
    if not keys:
        limited = ordered[-m:]
        k = len(limited)
        s_past = sum((i + 1) * float(item["p"]) for i, item in enumerate(limited))
        w_past = k * (k + 1) / 2.0
        return {
            "M": m,
            "k": k,
            "wTot": w_tot,
            "wPast": w_past,
            "wRem": max(0.0, w_tot - w_past),
            "sPast": s_past,
            "pBarPast": s_past / w_past if w_past > 0 else None,
            "observedCount": k,
            "filledCount": 0,
        }

    max_idx = min(m, keys[-1])
    last_p = by_minute[keys[0]]["p"]
    s_past = 0.0
    filled_count = 0
    for i in range(1, max_idx + 1):
        entry = by_minute.get(i)
        if entry is not None:
            last_p = entry["p"]
        else:
            filled_count += 1
        s_past += i * last_p

    k = max_idx
    w_past = k * (k + 1) / 2.0
    w_rem = max(0.0, w_tot - w_past)
    return {
        "M": m,
        "k": k,
        "wTot": w_tot,
        "wPast": w_past,
        "wRem": w_rem,
        "sPast": s_past,
        "pBarPast": s_past / w_past if w_past > 0 else None,
        "observedCount": len(keys),
        "filledCount": filled_count,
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
    band = case.get("band", CLAMP_BAND)
    assumed = case.get("assumedRemainingPremium")
    is_sim = assumed is not None and math.isfinite(assumed)
    used = assumed if is_sim else p_now
    is_locked = w_rem <= 0
    used_safe = used if (used is not None and math.isfinite(used)) else 0.0
    p_bar_pred = (s_past + w_rem * used_safe) / w_tot if w_tot > 0 else p_now
    f_pred = (
        py_funding_from_pbar(p_bar_pred, n, i8, f_min, f_max, band)
        if (p_bar_pred is not None and math.isfinite(p_bar_pred) and n > 0)
        else None
    )
    p_upper, p_lower, u_deg, l_deg = py_critical_pbars(n, i8, f_min, f_max, band)
    p_cap = py_solve_remaining(w_tot, s_past, w_rem, p_upper)
    p_floor = py_solve_remaining(w_tot, s_past, w_rem, p_lower)

    eps = 1e-9
    status_code = "normal"
    status_label = "正常"
    if f_pred is not None:
        if f_pred >= f_max - eps:
            status_code = "cap_pos"
            status_label = "已锁定·正满" if is_locked else "预计正满"
        elif f_pred <= f_min + eps:
            status_code = "cap_neg"
            status_label = "已锁定·负满" if is_locked else "预计负满"
        elif (f_max > 0 and f_pred / f_max >= 0.8) or (f_min < 0 and f_pred / f_min >= 0.8):
            status_code = "approaching"
            status_label = "已锁定·逼近满" if is_locked else "逼近满 ≥80%"
        elif is_locked:
            status_code = "locked"
            status_label = "已锁定"
    elif is_locked:
        status_code = "locked"
        status_label = "已锁定"

    p_cap_hint = p_cap is not None and p_cap < 0
    p_floor_hint = p_floor is not None and p_floor > 0
    lock_likely = "已大概率锁定，除非反向极端溢价才可拉回" if (p_cap_hint or p_floor_hint) else None
    p_now_finite = p_now is not None and math.isfinite(p_now)
    delta_cap = p_cap - p_now if (p_cap is not None and p_now_finite) else None
    delta_floor = p_floor - p_now if (p_floor is not None and p_now_finite) else None
    util = (
        0.0
        if f_pred is None
        else (f_pred / f_max) * 100.0
        if (f_pred >= 0 and f_max > 0)
        else (f_pred / f_min) * 100.0
        if (f_pred < 0 and f_min < 0)
        else 0.0
    )
    return {
        "isSimulated": is_sim,
        "isLocked": is_locked,
        "pBarPred": p_bar_pred if (p_bar_pred is not None and math.isfinite(p_bar_pred)) else None,
        "fPred": f_pred,
        "pBarUpper": p_upper,
        "pBarLower": p_lower,
        "upperDegenerate": u_deg,
        "lowerDegenerate": l_deg,
        "pCap": p_cap,
        "pFloor": p_floor,
        "deltaToCap": delta_cap,
        "deltaToFloor": delta_floor,
        "statusCode": status_code,
        "statusLabel": status_label,
        "pCapLockHint": p_cap_hint,
        "pFloorLockHint": p_floor_hint,
        "lockLikelyText": lock_likely,
        "utilizationPct": util,
    }


def _assert_close_or_none(label: str, pv: Any, jv: Any, tol: float = 1e-12) -> float:
    if pv is None or jv is None:
        assert pv is None and jv is None, f"{label} mismatch: py={pv} js={jv}"
        return 0.0
    diff = abs(pv - jv)
    assert diff < tol, f"{label} diff={diff} (py={pv}, js={jv})"
    return diff


def verify_js_math_parity() -> Dict[str, Any]:
    eval_cases = [
        {"name": "1h_normal", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 60, "k": 30, "wTot": 1830, "wPast": 465, "wRem": 1365, "sPast": 465 * 0.002, "pBarPast": 0.002, "pNow": 0.004, "assumedRemainingPremium": None},
        {"name": "4h_pos_cap_likely_lock", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * 0.06, "pBarPast": 0.06, "pNow": 0.02, "assumedRemainingPremium": None},
        {"name": "4h_neg_floor_likely_lock", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * -0.06, "pBarPast": -0.06, "pNow": -0.02, "assumedRemainingPremium": None},
        {"name": "4h_reverse_extreme_pullback_from_pos_cap", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * 0.06, "pBarPast": 0.06, "pNow": -0.15, "assumedRemainingPremium": -0.08},
        {"name": "4h_reverse_extreme_pullback_from_neg_floor", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * -0.06, "pBarPast": -0.06, "pNow": 0.15, "assumedRemainingPremium": 0.08},
        {"name": "8h_deadzone", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "M": 480, "k": 240, "wTot": 115440, "wPast": 28920, "wRem": 86520, "sPast": 28920 * 0.0002, "pBarPast": 0.0002, "pNow": -0.0001, "assumedRemainingPremium": None},
        {"name": "8h_approaching_80pct", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.01, "fMax": 0.01, "M": 480, "k": 240, "wTot": 115440, "wPast": 28920, "wRem": 86520, "sPast": 28920 * 0.0085, "pBarPast": 0.0085, "pNow": 0.0085, "assumedRemainingPremium": None},
        {"name": "8h_simulated", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "M": 480, "k": 100, "wTot": 115440, "wPast": 5050, "wRem": 110390, "sPast": 5050 * 0.001, "pBarPast": 0.001, "pNow": 0.001, "assumedRemainingPremium": 0.005},
        {"name": "8h_simulated_zero", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "M": 480, "k": 100, "wTot": 115440, "wPast": 5050, "wRem": 110390, "sPast": 5050 * 0.005, "pBarPast": 0.005, "pNow": 0.009, "assumedRemainingPremium": 0.0},
        {"name": "locked_wrem_0_neg_floor", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 240, "wTot": 28920, "wPast": 28920, "wRem": 0, "sPast": 28920 * -0.05, "pBarPast": -0.05, "pNow": 0.1, "assumedRemainingPremium": None},
        {"name": "locked_wrem_0_pos_cap", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 240, "wTot": 28920, "wPast": 28920, "wRem": 0, "sPast": 28920 * 0.05, "pBarPast": 0.05, "pNow": -0.1, "assumedRemainingPremium": None},
        {"name": "locked_wrem_0_normal", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.01, "fMax": 0.01, "M": 480, "k": 480, "wTot": 115440, "wPast": 115440, "wRem": 0, "sPast": 115440 * 0.002, "pBarPast": 0.002, "pNow": 0.5, "assumedRemainingPremium": None},
        {"name": "locked_wrem_0_approaching", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.01, "fMax": 0.01, "M": 480, "k": 480, "wTot": 115440, "wPast": 115440, "wRem": 0, "sPast": 115440 * 0.009, "pBarPast": 0.009, "pNow": -0.5, "assumedRemainingPremium": None},
        {"name": "locked_wrem_0_hl_equal_weight", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.005, "fMax": 0.005, "M": 720, "k": 720, "wTot": 720, "wPast": 720, "wRem": 0, "sPast": 720 * 0.045, "pBarPast": 0.045, "pNow": -0.5, "assumedRemainingPremium": None},
        {"name": "pnow_nonfinite", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.01, "fMax": 0.01, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 7260 * 0.002, "pBarPast": 0.002, "pNow": None, "assumedRemainingPremium": None},
        {"name": "gate_daily_interest_div3", "intervalHours": 8, "interest8h": 0.0003 / 3.0, "fMin": -0.015, "fMax": 0.015, "M": 480, "k": 300, "wTot": 115440, "wPast": 45150, "wRem": 70290, "sPast": 45150 * 0.004, "pBarPast": 0.004, "pNow": 0.006, "assumedRemainingPremium": None},
        {"name": "okx_4h_custom_interest", "intervalHours": 4, "interest8h": 0.0002, "fMin": -0.015, "fMax": 0.015, "M": 240, "k": 180, "wTot": 28920, "wPast": 16290, "wRem": 12630, "sPast": 16290 * 0.025, "pBarPast": 0.025, "pNow": 0.01, "assumedRemainingPremium": None},
        {"name": "degenerate_fmax_below_base", "intervalHours": 8, "interest8h": 0.001, "fMin": -0.005, "fMax": 0.0005, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 0.0, "pBarPast": 0.0, "pNow": 0.0002, "assumedRemainingPremium": None},
        {"name": "degenerate_fmin_above_base", "intervalHours": 8, "interest8h": -0.001, "fMin": -0.0005, "fMax": 0.005, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 0.0, "pBarPast": 0.0, "pNow": -0.0002, "assumedRemainingPremium": None},
        {"name": "invalid_interval_zero", "intervalHours": 0, "interest8h": 0.0001, "fMin": -0.01, "fMax": 0.01, "M": 0, "k": 0, "wTot": 0, "wPast": 0, "wRem": 0, "sPast": 0, "pBarPast": None, "pNow": 0.001, "assumedRemainingPremium": None},
    ]
    hl_cases = [
        {"name": "hl_pos_normal", "funding": 0.0005, "premium": 0.004, "nowMs": 1797913800000},
        {"name": "hl_neg_normal", "funding": -0.0012, "premium": -0.01, "nowMs": 1797913800000},
        {"name": "hl_pos_below_deadzone", "funding": 0.000005, "premium": -0.0001, "nowMs": 1797913800000},
        {"name": "hl_deadzone", "funding": 0.0000125, "premium": -0.0002, "nowMs": 1797913800000},
        {"name": "hl_deadzone_within_eps", "funding": 0.0000125 + 5e-10, "premium": 0.0, "nowMs": 1797913800000},
        {"name": "hl_pos_capped", "funding": 0.005, "premium": 0.055, "nowMs": 1797913800000},
        {"name": "hl_pos_cap_threshold", "funding": 0.004999, "premium": 0.041, "nowMs": 1797913800000},
        {"name": "hl_neg_capped", "funding": -0.005, "premium": -0.056, "nowMs": 1797913800000},
        {"name": "hl_neg_cap_threshold", "funding": -0.004999, "premium": -0.041, "nowMs": 1797913800000},
        {"name": "hl_start_of_hour", "funding": 0.0001, "premium": 0.002, "nowMs": 1797912000000},
        {"name": "hl_last_bucket_719", "funding": 0.0008, "premium": 0.009, "nowMs": 1797915595000},
        {"name": "hl_last_ms_of_hour_719", "funding": -0.002, "premium": 0.02, "nowMs": 1797915599999},
        {"name": "hl_next_hour_boundary_k0", "funding": 0.0008, "premium": 0.009, "nowMs": 1797915600000},
    ]
    t0 = 1797912000000
    twap_cases = [
        {"name": "twap_empty", "intervalHours": 1, "tStartMs": t0, "samples": []},
        {"name": "twap_all_invalid", "intervalHours": 1, "tStartMs": t0, "samples": [{"ts": t0, "p": None}, {"ts": None, "p": 0.01}]},
        {"name": "twap_unordered_desc", "intervalHours": 1, "tStartMs": t0, "samples": [{"ts": t0 + 180000, "p": 0.004}, {"ts": t0 + 60000, "p": 0.002}, {"ts": t0 + 120000, "p": 0.003}, {"ts": t0, "p": 0.001}]},
        {"name": "twap_interior_gap_fill", "intervalHours": 1, "tStartMs": t0, "samples": [{"ts": t0, "p": 0.001}, {"ts": t0 + 180000, "p": 0.005}]},
        {"name": "twap_leading_gap_fill", "intervalHours": 1, "tStartMs": t0, "samples": [{"ts": t0 + 120000, "p": 0.002}, {"ts": t0 + 180000, "p": 0.004}]},
        {"name": "twap_duplicate_minute", "intervalHours": 1, "tStartMs": t0, "samples": [{"ts": t0, "p": 0.001}, {"ts": t0 + 10000, "p": 0.009}, {"ts": t0 + 60000, "p": 0.002}]},
        {"name": "twap_full_period_locked", "intervalHours": 1, "tStartMs": t0, "samples": [{"ts": t0 + i * 60000, "p": 0.001 + i * 0.0001} for i in range(60)]},
        {"name": "twap_unaligned_fallback", "intervalHours": 1, "tStartMs": t0, "samples": [{"ts": t0 - 600000, "p": 0.001}, {"ts": t0 - 540000, "p": 0.003}]},
    ]
    direct_funding_cases = [
        {"name": "invalid_n_zero", "pBar": 0.01, "intervalHours": 0, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02},
        {"name": "invalid_pbar_null", "pBar": None, "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02},
        {"name": "deadzone_lo", "pBar": -0.0004, "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02},
        {"name": "deadzone_hi", "pBar": 0.0006, "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02},
        {"name": "clamp_upper", "pBar": 0.1, "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02},
        {"name": "clamp_lower", "pBar": -0.1, "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02},
    ]

    if find_js_runtime() is None:
        return {"ok": False, "reason": "未找到 jsc 或 node 运行时"}

    payload = json.dumps({
        "evalCases": eval_cases,
        "hlCases": hl_cases,
        "twapCases": twap_cases,
        "directFundingCases": direct_funding_cases,
    })
    driver_code = f"""
import {{
  computeFundingFromPbar,
  computeCriticalPbars,
  solveRequiredRemainingPremium,
  computeLinearTwapState,
  computeHyperliquidState,
  evaluateMarketPrediction,
}} from "{MATH_JS.as_uri()}";
const input = {payload};
const clean = (x) => (typeof x === "number" && !Number.isFinite(x) ? null : x);
const evalOut = input.evalCases.map((c) => ({{
  name: c.name,
  res: evaluateMarketPrediction({{ ...c, pNow: c.pNow === null ? NaN : c.pNow }}),
}}));
const hlOut = input.hlCases.map((c) => {{
  const st = computeHyperliquidState(c.funding, c.premium, c.nowMs);
  const pred = evaluateMarketPrediction(st);
  return {{ name: c.name, st, pred }};
}});
const twapOut = input.twapCases.map((c) => ({{
  name: c.name,
  res: computeLinearTwapState(
    c.samples.map((s) => ({{ ts: s.ts === null ? NaN : s.ts, p: s.p === null ? NaN : s.p }})),
    c.intervalHours,
    c.tStartMs
  ),
}}));
const directFundingOut = input.directFundingCases.map((c) => ({{
  name: c.name,
  f: clean(computeFundingFromPbar(c.pBar === null ? NaN : c.pBar, c.intervalHours, c.interest8h, c.fMin, c.fMax)),
  crit: computeCriticalPbars(c.intervalHours, c.interest8h, c.fMin, c.fMax),
  solZero: clean(solveRequiredRemainingPremium(100, 50, 0, 0.01)),
  solNeg: clean(solveRequiredRemainingPremium(100, 50, -5, 0.01)),
  solNan: clean(solveRequiredRemainingPremium(100, 50, 50, NaN)),
}}));
const out = JSON.stringify({{ evalOut, hlOut, twapOut, directFundingOut }});
if (typeof print === "function") print(out); else console.log(out);
"""
    runtime_name, js_data = run_js_module(driver_code, timeout=15)

    max_err = 0.0
    for c, js_item in zip(eval_cases, js_data["evalOut"]):
        py_case = dict(c)
        if py_case["pNow"] is None:
            py_case["pNow"] = math.nan
        py_res = py_eval_prediction(py_case)
        js_res = js_item["res"]
        for field in ("pBarPred", "fPred", "pBarUpper", "pBarLower", "pCap", "pFloor", "deltaToCap", "deltaToFloor", "utilizationPct"):
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{field}", py_res[field], js_res[field]))
        for bfield in ("isSimulated", "isLocked", "upperDegenerate", "lowerDegenerate", "pCapLockHint", "pFloorLockHint", "statusCode", "statusLabel", "lockLikelyText"):
            assert py_res[bfield] == js_res[bfield], f"{c['name']}.{bfield} mismatch: py={py_res[bfield]} js={js_res[bfield]}"

    for c, js_item in zip(hl_cases, js_data["hlOut"]):
        py_st = py_hl_state(c["funding"], c["premium"], c["nowMs"])
        py_pred = py_eval_prediction(py_st)
        js_st = js_item["st"]
        js_pred = js_item["pred"]
        for exact_field in ("k", "M", "wTot", "wPast", "wRem", "isCapped", "isDeadzone"):
            assert py_st[exact_field] == js_st[exact_field], f"{c['name']}.{exact_field} mismatch: py={py_st[exact_field]} js={js_st[exact_field]}"
        for field in ("sPast", "pBarPast"):
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{field}", py_st[field], js_st[field]))
        for field in ("pBarPred", "fPred", "pCap", "pFloor", "deltaToCap", "deltaToFloor"):
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{field}", py_pred[field], js_pred[field]))

    for c, js_item in zip(twap_cases, js_data["twapOut"]):
        py_twap = py_linear_twap_state(c["samples"], c["intervalHours"], c["tStartMs"])
        js_twap = js_item["res"]
        for exact_field in ("M", "k", "wTot", "wPast", "wRem", "observedCount", "filledCount"):
            assert py_twap[exact_field] == js_twap[exact_field], f"{c['name']}.{exact_field} mismatch: py={py_twap[exact_field]} js={js_twap[exact_field]}"
        for field in ("sPast", "pBarPast"):
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{field}", py_twap[field], js_twap[field]))

    for c, js_item in zip(direct_funding_cases, js_data["directFundingOut"]):
        if c["pBar"] is None or c["intervalHours"] <= 0:
            assert js_item["f"] is None, f"{c['name']}: expected None funding"
        else:
            py_f = py_funding_from_pbar(c["pBar"], c["intervalHours"], c["interest8h"], c["fMin"], c["fMax"])
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.f", py_f, js_item["f"]))
        p_up, p_lo, u_deg, l_deg = py_critical_pbars(c["intervalHours"], c["interest8h"], c["fMin"], c["fMax"])
        max_err = max(max_err, _assert_close_or_none(f"{c['name']}.pBarUpper", p_up, js_item["crit"]["pBarUpper"]))
        max_err = max(max_err, _assert_close_or_none(f"{c['name']}.pBarLower", p_lo, js_item["crit"]["pBarLower"]))
        assert u_deg == js_item["crit"]["upperDegenerate"] and l_deg == js_item["crit"]["lowerDegenerate"]
        assert js_item["solZero"] is None and js_item["solNeg"] is None and js_item["solNan"] is None

    total_cases = len(eval_cases) + len(hl_cases) + len(twap_cases) + len(direct_funding_cases)
    return {"ok": True, "runtime": runtime_name, "cases": total_cases, "max_abs_err": max_err}


def run_js_parity_check() -> bool:
    print("=== [1/3] JS <-> Python 核心公式一致性校验 (< 1e-12) ===")
    res = verify_js_math_parity()
    if not res["ok"]:
        print(f"[SKIP] {res['reason']}")
        return False
    print(f"[PASS] runtime={res['runtime']} cases={res['cases']} max_abs_err={res['max_abs_err']:.3e}")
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
    parser = argparse.ArgumentParser(description="Verify funding-cap formulas and 7-exchange parsing.")
    parser.add_argument("--offline", action="store_true", help="Run only offline JS/Python formula parity checks.")
    args = parser.parse_args()

    ok_parity = run_js_parity_check()
    if not ok_parity:
        return 1
    if args.offline:
        return 0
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
