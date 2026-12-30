#!/usr/bin/env python3
"""Verify funding-cap formulas, independent piecewise reference, JS/Python parity, Tier 1 backtest, and 7-exchange live parsing."""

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
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
MATH_JS = REPO_ROOT / "js" / "math.js"
JSC_PATH = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc")
CLAMP_BAND = 0.0005
DEFAULT_I8H = 0.0001
HL_BASE_1H = 0.0000125
HL_CAP = 0.005
HL_CAP_TOL = 1e-12
HL_CAP_EPS = HL_CAP - HL_CAP_TOL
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


def run_js_module(driver_code: str, timeout: int = 20) -> Tuple[str, Any]:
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


def independent_piecewise_rate(
    p_bar: float,
    interval_hours: float,
    interest_8h: float = DEFAULT_I8H,
    f_min: float = -0.02,
    f_max: float = 0.02,
    band: float = CLAMP_BAND,
) -> float:
    """Independent piecewise funding-rate definition (no shared clamp helper)."""
    if p_bar < interest_8h - band:
        eff = p_bar + band
    elif p_bar > interest_8h + band:
        eff = p_bar - band
    else:
        eff = interest_8h
    scaled = eff * (interval_hours / 8.0)
    if scaled > f_max:
        return f_max
    if scaled < f_min:
        return f_min
    return scaled


def py_weight_mode(exchange_id: str, interval_hours: float) -> str:
    ex = exchange_id.lower()
    if ex == "hyperliquid":
        return "equal"
    if ex in ("binance", "aster") and interval_hours <= 1.0 + 1e-9:
        return "equal"
    return "linear"


def py_funding_from_pbar(
    p_bar: float,
    interval_hours: float,
    interest_8h: float = DEFAULT_I8H,
    f_min: float = -0.02,
    f_max: float = 0.02,
    band: float = CLAMP_BAND,
) -> Optional[float]:
    if not (
        math.isfinite(p_bar)
        and math.isfinite(interval_hours)
        and interval_hours > 0
        and math.isfinite(interest_8h)
        and math.isfinite(f_min)
        and math.isfinite(f_max)
        and f_min <= f_max
        and math.isfinite(band)
        and band >= 0
    ):
        return None
    diff = interest_8h - p_bar
    eff = interest_8h if abs(diff) <= band else p_bar + clamp(diff, -band, band)
    raw = eff * (interval_hours / 8.0)
    return clamp(raw, f_min, f_max)


def py_critical_pbars(
    interval_hours: float,
    interest_8h: float = DEFAULT_I8H,
    f_min: float = -0.02,
    f_max: float = 0.02,
    band: float = CLAMP_BAND,
) -> Tuple[Optional[float], Optional[float], bool, bool]:
    if not (
        math.isfinite(interval_hours)
        and interval_hours > 0
        and math.isfinite(interest_8h)
        and math.isfinite(f_min)
        and math.isfinite(f_max)
        and f_min <= f_max
        and math.isfinite(band)
        and band >= 0
    ):
        return None, None, True, True
    inv_scale = 8.0 / interval_hours
    base_scaled = interest_8h * (interval_hours / 8.0)
    eps = 1e-15
    if f_max > base_scaled + eps:
        p_upper = f_max * inv_scale + band
        u_deg = False
    elif abs(f_max - base_scaled) <= eps:
        p_upper = interest_8h - band
        u_deg = True
    else:
        p_upper = f_max * inv_scale - band
        u_deg = True

    if f_min < base_scaled - eps:
        p_lower = f_min * inv_scale - band
        l_deg = False
    elif abs(f_min - base_scaled) <= eps:
        p_lower = interest_8h + band
        l_deg = True
    else:
        p_lower = f_min * inv_scale + band
        l_deg = True
    return p_upper, p_lower, u_deg, l_deg


def py_solve_remaining(w_tot: float, s_past: float, w_rem: float, p_target: Optional[float]) -> Optional[float]:
    if not (math.isfinite(w_tot) and w_tot > 0 and math.isfinite(s_past) and math.isfinite(w_rem) and w_rem > 0 and p_target is not None and math.isfinite(p_target)):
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
    bound_op = None
    p_low = None
    p_high = None

    if abs(live_funding) >= HL_CAP - HL_CAP_TOL:
        is_capped = True
        if live_funding > 0:
            p_bar_past = HL_CAP_PBAR
            p_low = HL_CAP_PBAR
            p_high = math.inf
            bound_op = ">="
        else:
            p_bar_past = -HL_CAP_PBAR
            p_low = -math.inf
            p_high = -HL_CAP_PBAR
            bound_op = "<="
    elif abs(live_funding - HL_BASE_1H) <= HL_DEADZONE_EPS:
        is_deadzone = True
        p_bar_past = DEFAULT_I8H
        p_low = DEFAULT_I8H - CLAMP_BAND
        p_high = DEFAULT_I8H + CLAMP_BAND
    elif live_funding > HL_BASE_1H:
        p_bar_past = 8.0 * live_funding + CLAMP_BAND
        p_low = p_bar_past
        p_high = p_bar_past
    else:
        p_bar_past = 8.0 * live_funding - CLAMP_BAND
        p_low = p_bar_past
        p_high = p_bar_past

    s_past = k * p_bar_past if k > 0 else 0.0
    s_low = k * p_low if (k > 0 and math.isfinite(p_low)) else None
    s_high = k * p_high if (k > 0 and math.isfinite(p_high)) else None
    return {
        "weightMode": "equal",
        "intervalHours": 1,
        "interest8h": DEFAULT_I8H,
        "fMin": -0.005,
        "fMax": 0.005,
        "M": m,
        "k": k,
        "estimatedSamples": k,
        "observedCount": None,
        "wTot": w_tot,
        "wPast": w_past,
        "wMissing": 0,
        "wRem": w_rem,
        "sPast": s_past,
        "sPastLow": s_low,
        "sPastHigh": s_high,
        "pBarPast": p_bar_past if k > 0 else None,
        "pBarPastLow": p_low if (k > 0 and math.isfinite(p_low)) else None,
        "pBarPastHigh": p_high if (k > 0 and math.isfinite(p_high)) else None,
        "pBarPastBoundOp": bound_op if k > 0 else None,
        "pNow": live_premium,
        "isCapped": is_capped,
        "isDeadzone": is_deadzone,
        "isHyperliquid": True,
        "hlCapped": is_capped,
        "hlDeadzone": is_deadzone,
        "dataSufficient": math.isfinite(live_funding) and (w_rem == 0 or math.isfinite(live_premium)),
        "dataDegraded": is_capped or is_deadzone,
        "isSamplingComplete": False,
        "sampleCountIsEstimated": True,
    }


def _strict_num(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str) and v.strip() == "":
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


MAX_VALID_EPOCH_MS = 4102444800000


def _is_valid_epoch_ms(ms: Optional[float]) -> bool:
    return ms is not None and math.isfinite(ms) and 1e12 < ms < MAX_VALID_EPOCH_MS


def _resolve_bar_close_time_ms(
    ts: float,
    has_explicit_close: bool,
    raw_close: Any,
    slot_close_ts: float,
    window_mode: str,
) -> Tuple[float, bool]:
    fallback = ts if window_mode == "end_inclusive" else slot_close_ts
    if not has_explicit_close:
        return fallback, False
    ct = _strict_num(raw_close)
    if _is_valid_epoch_ms(ct) and ct >= ts and slot_close_ts - 1 <= ct <= slot_close_ts:
        return ct, False
    return fallback, True


def py_weighted_state(
    samples: List[Dict[str, Any]],
    interval_hours: float,
    t_start_ms: Optional[float] = None,
    weight_mode: str = "linear",
    now_ms: Optional[float] = None,
    slot_duration_ms: int = 60000,
    window_mode: str = "start_inclusive",
    max_interior_gap: int = 5,
    max_fill_ratio: float = 0.1,
    min_coverage_ratio: float = 0.8,
    max_trailing_missing: int = 2,
    close_grace_ms: int = 5000,
) -> Dict[str, Any]:
    mode = "equal" if weight_mode == "equal" else "linear"
    m = max(1, js_round((interval_hours * 3600000) / slot_duration_ms))
    w_tot = float(m if mode == "equal" else m * (m + 1) / 2.0)

    valid = []
    invalid_ts_count = 0
    invalid_close_count = 0
    for s in samples or []:
        if not isinstance(s, dict):
            continue
        ts = _strict_num(s.get("ts"))
        p = _strict_num(s.get("p"))
        if ts is None:
            if s.get("ts") not in (None, ""):
                invalid_ts_count += 1
            continue
        if not _is_valid_epoch_ms(ts):
            invalid_ts_count += 1
            continue
        if p is None:
            continue
        has_explicit_close = "closeTimeMs" in s and s.get("closeTimeMs") is not None
        if "closeTimeMs" in s and s.get("closeTimeMs") is None:
            # Explicit null counts as invalid explicit closeTimeMs
            has_explicit_close = True
        confirmed = None if s.get("confirmed") is None else bool(s.get("confirmed"))
        valid.append({
            "ts": ts,
            "p": p,
            "hasExplicitClose": has_explicit_close,
            "rawCloseTimeMs": s.get("closeTimeMs"),
            "confirmed": confirmed,
        })
    valid.sort(key=lambda x: x["ts"])

    base_ts = t_start_ms if (t_start_ms is not None and _is_valid_epoch_ms(t_start_ms)) else (valid[0]["ts"] if valid else None)
    end_ts = base_ts + m * slot_duration_ms if base_ts is not None else None

    expected = 0
    if base_ts is not None and now_ms is not None and math.isfinite(now_ms):
        elapsed = now_ms - base_ts
        if elapsed < 0:
            expected = 0
        elif elapsed >= m * slot_duration_ms:
            expected = m
        else:
            expected = min(m, max(0, int((elapsed - close_grace_ms) // slot_duration_ms)))

    def make_empty(exp_cnt: int, dup: int = 0, prov_cnt: int = 0) -> Dict[str, Any]:
        miss = max(0, min(m, exp_cnt))
        w_miss = sum(1.0 if mode == "equal" else float(i) for i in range(1, miss + 1))
        return {
            "weightMode": mode,
            "M": m,
            "k": 0,
            "wTot": w_tot,
            "wPast": 0.0,
            "wMissing": w_miss,
            "wRem": max(0.0, w_tot - w_miss),
            "sPast": 0.0,
            "pBarPast": None,
            "observedCount": 0,
            "filledCount": 0,
            "missingCount": miss,
            "leadingMissingCount": miss,
            "trailingMissingCount": 0,
            "interiorMissingCount": 0,
            "duplicateCount": dup,
            "invalidTimestampCount": invalid_ts_count,
            "invalidCloseTimeCount": invalid_close_count,
            "provisionalCount": prov_cnt,
            "coverageRatio": 1.0 if miss == 0 else 0.0,
            "isSamplingComplete": False,
            "dataSufficient": miss == 0,
            "dataDegraded": False,
        }

    if not valid:
        exp = expected if (now_ms is not None and math.isfinite(now_ms)) else m
        return make_empty(exp)

    by_slot: Dict[int, Dict[str, Any]] = {}
    dup = 0
    prov_cnt = 0
    for s in valid:
        if window_mode == "end_inclusive":
            rel = s["ts"] - base_ts
            if rel <= 0 or rel > m * slot_duration_ms:
                continue
            idx = int(math.ceil(rel / slot_duration_ms))
        else:
            if s["ts"] < base_ts or s["ts"] >= end_ts:
                continue
            idx = int(math.floor((s["ts"] - base_ts) / slot_duration_ms)) + 1
        if idx < 1 or idx > m:
            continue
        slot_start = base_ts + (idx - 1) * slot_duration_ms
        slot_close = base_ts + idx * slot_duration_ms
        if now_ms is not None and math.isfinite(now_ms):
            if window_mode == "end_inclusive":
                if slot_start > now_ms:
                    continue
            elif s["ts"] > now_ms:
                continue
        eff_close, bad_close = _resolve_bar_close_time_ms(
            s["ts"], s["hasExplicitClose"], s["rawCloseTimeMs"], slot_close, window_mode
        )
        if bad_close:
            invalid_close_count += 1
        is_closed = True
        if s["confirmed"] is False:
            is_closed = False
        elif now_ms is not None and math.isfinite(now_ms):
            is_closed = eff_close <= now_ms
        if not is_closed:
            prov_cnt += 1
            continue
        if idx in by_slot:
            dup += 1
            if s["ts"] >= by_slot[idx]["rawTs"]:
                by_slot[idx] = {"rawTs": s["ts"], "p": s["p"]}
        else:
            by_slot[idx] = {"rawTs": s["ts"], "p": s["p"]}

    keys = sorted(by_slot.keys())
    if not keys:
        exp = expected if (now_ms is not None and math.isfinite(now_ms)) else m
        return make_empty(exp, dup, prov_cnt)

    first_i, last_i = keys[0], keys[-1]
    horizon = min(m, max(expected, last_i) if (now_ms is not None and math.isfinite(now_ms)) else last_i)
    leading = max(0, first_i - 1)
    trailing = max(0, horizon - last_i)

    fillable = set()
    unfilled_int = set()
    run_start = None
    for i in range(first_i, last_i + 1):
        if i not in by_slot:
            if run_start is None:
                run_start = i
        elif run_start is not None:
            run_len = i - run_start
            if run_len <= max_interior_gap:
                fillable.update(range(run_start, i))
            else:
                unfilled_int.update(range(run_start, i))
            run_start = None

    max_fill = max(1, int(math.floor(horizon * max_fill_ratio)))
    if len(fillable) > max_fill:
        unfilled_int.update(fillable)
        fillable.clear()

    w_past = 0.0
    w_miss = 0.0
    w_rem = 0.0
    s_past = 0.0
    filled = 0
    missing = 0
    last_p = None
    for i in range(1, m + 1):
        w = 1.0 if mode == "equal" else float(i)
        if i in by_slot:
            last_p = by_slot[i]["p"]
            w_past += w
            s_past += w * last_p
        elif i in fillable and last_p is not None:
            filled += 1
            w_past += w
            s_past += w * last_p
        elif i <= horizon:
            missing += 1
            w_miss += w
        else:
            w_rem += w

    obs = len(keys)
    cov = obs / horizon if horizon > 0 else 1.0
    is_sampling_complete = (
        w_rem == 0
        and missing == 0
        and horizon == m
        and (now_ms is None or now_ms >= end_ts - close_grace_ms)
    )
    data_sufficient = True
    data_degraded = False
    if missing > 0:
        data_degraded = True
        if cov < min_coverage_ratio or len(unfilled_int) > 0 or leading > 0 or trailing > max_trailing_missing:
            data_sufficient = False
    elif filled > 0:
        data_degraded = True

    return {
        "weightMode": mode,
        "M": m,
        "k": obs + filled,
        "wTot": w_tot,
        "wPast": w_past,
        "wMissing": w_miss,
        "wRem": w_rem,
        "sPast": s_past,
        "pBarPast": s_past / w_past if w_past > 0 else None,
        "observedCount": obs,
        "filledCount": filled,
        "missingCount": missing,
        "leadingMissingCount": leading,
        "trailingMissingCount": trailing,
        "interiorMissingCount": len(unfilled_int),
        "duplicateCount": dup,
        "invalidTimestampCount": invalid_ts_count,
        "invalidCloseTimeCount": invalid_close_count,
        "provisionalCount": prov_cnt,
        "coverageRatio": cov,
        "isSamplingComplete": is_sampling_complete,
        "dataSufficient": data_sufficient,
        "dataDegraded": data_degraded,
    }


def py_eval_prediction(case: Dict[str, Any]) -> Dict[str, Any]:
    n = case["intervalHours"]
    i8 = case.get("interest8h", DEFAULT_I8H)
    f_min = case["fMin"]
    f_max = case["fMax"]
    w_tot = case["wTot"]
    w_past = case.get("wPast", max(0.0, w_tot - case["wRem"]))
    w_missing = case.get("wMissing", 0.0)
    w_rem = case["wRem"]
    s_past = case["sPast"]
    p_now = case.get("pNow")
    band = case.get("band", CLAMP_BAND)
    assumed = case.get("assumedRemainingPremium")
    is_sim = assumed is not None and math.isfinite(assumed)
    p_now_num = _strict_num(p_now)
    used = assumed if is_sim else p_now_num
    data_sufficient = case.get("dataSufficient", True)
    data_degraded = case.get("dataDegraded", False)
    is_sampling_complete = case.get("isSamplingComplete", False)
    is_settled = case.get("isSettled", False)
    settled_rate = _strict_num(case.get("settledFundingRate"))
    is_expired = case.get("isExpired", False)
    is_proxy = case.get("isProxy", False)
    is_hl = case.get("isHyperliquid", False)
    hl_capped = case.get("hlCapped", False)
    hl_deadzone = case.get("hlDeadzone", False)
    missing_count = case.get("missingCount", 0)
    bound_op = case.get("pBarPastBoundOp")
    s_low = case.get("sPastLow")
    s_high = case.get("sPastHigh")

    valid_params = (
        math.isfinite(n) and n > 0 and math.isfinite(i8)
        and math.isfinite(f_min) and math.isfinite(f_max) and f_min <= f_max
        and math.isfinite(band) and band >= 0 and math.isfinite(w_tot) and w_tot > 0
    )
    p_upper, p_lower, u_deg, l_deg = py_critical_pbars(n, i8, f_min, f_max, band) if valid_params else (None, None, True, True)

    if is_settled and settled_rate is not None:
        return {
            "fPred": settled_rate,
            "pCap": None,
            "pFloor": None,
            "statusCode": "settled",
            "statusLabel": "已结算",
            "isSettled": True,
            "isLocked": True,
            "pBarUpper": p_upper,
            "pBarLower": p_lower,
        }

    if is_expired:
        return {
            "fPred": None,
            "pCap": None,
            "pFloor": None,
            "statusCode": "expired",
            "statusLabel": "已过期",
            "isExpired": True,
            "isLocked": False,
            "pBarUpper": p_upper,
            "pBarLower": p_lower,
        }

    missing_inputs = (
        not valid_params
        or not data_sufficient
        or s_past is None
        or not math.isfinite(s_past)
        or (w_rem > 0 and (used is None or not math.isfinite(used)))
        or (w_past == 0 and w_rem == 0)
    )
    if missing_inputs:
        can_thresh = valid_params and data_sufficient and s_past is not None and math.isfinite(s_past) and w_rem > 0 and w_missing == 0
        return {
            "fPred": None,
            "pBarPred": None,
            "pBarUpper": p_upper,
            "pBarLower": p_lower,
            "upperDegenerate": u_deg,
            "lowerDegenerate": l_deg,
            "pCap": py_solve_remaining(w_tot, s_past, w_rem, p_upper) if can_thresh else None,
            "pFloor": py_solve_remaining(w_tot, s_past, w_rem, p_lower) if can_thresh else None,
            "deltaToCap": None,
            "deltaToFloor": None,
            "statusCode": "insufficient",
            "statusLabel": "数据不足",
            "isLocked": False,
            "fPredRange": None,
            "pCapRange": None,
            "pFloorRange": None,
            "fPredBoundOp": None,
            "pCapBoundOp": None,
            "pFloorBoundOp": None,
            "lockLikelyText": None,
        }

    has_small_miss = w_missing > 0 or missing_count > 0
    denom = (w_past + w_rem) if has_small_miss else w_tot
    rem_val = used if w_rem > 0 else 0.0
    p_bar_pred = (s_past + w_rem * rem_val) / denom if denom > 0 else None
    f_pred = py_funding_from_pbar(p_bar_pred, n, i8, f_min, f_max, band) if p_bar_pred is not None else None
    can_strict = (not has_small_miss) and w_rem > 0
    p_cap = py_solve_remaining(w_tot, s_past, w_rem, p_upper) if can_strict else None
    p_floor = py_solve_remaining(w_tot, s_past, w_rem, p_lower) if can_strict else None
    f_zero = py_funding_from_pbar(s_past / w_tot, n, i8, f_min, f_max, band) if (not has_small_miss and w_tot > 0) else None

    f_range = None
    f_bop = None
    cap_range = None
    flr_range = None
    cap_bop = None
    flr_bop = None
    if is_hl and hl_deadzone and s_low is not None and s_high is not None:
        fl = py_funding_from_pbar((s_low + w_rem * rem_val) / w_tot, n, i8, f_min, f_max, band)
        fh = py_funding_from_pbar((s_high + w_rem * rem_val) / w_tot, n, i8, f_min, f_max, band)
        lo_f, hi_f = min(fl, fh), max(fl, fh)
        if f_pred is not None:
            lo_f = min(lo_f, f_pred)
            hi_f = max(hi_f, f_pred)
        f_range = [lo_f, hi_f]
        if can_strict:
            c1 = py_solve_remaining(w_tot, s_high, w_rem, p_upper)
            c2 = py_solve_remaining(w_tot, s_low, w_rem, p_upper)
            l1 = py_solve_remaining(w_tot, s_high, w_rem, p_lower)
            l2 = py_solve_remaining(w_tot, s_low, w_rem, p_lower)
            cap_range = [min(c1, c2), max(c1, c2)]
            flr_range = [min(l1, l2), max(l1, l2)]
    elif is_hl and hl_capped and bound_op:
        if bound_op == ">=":
            f_bop = ">="
            cap_bop = "<=" if p_cap is not None else None
            flr_bop = "<=" if p_floor is not None else None
        else:
            f_bop = "<="
            cap_bop = ">=" if p_cap is not None else None
            flr_bop = ">=" if p_floor is not None else None

    def _limit_status(val: Optional[float]) -> Optional[str]:
        if val is None or not math.isfinite(val):
            return None
        pos_tol = 8.0 * sys.float_info.epsilon * max(abs(f_max), 0.0)
        neg_tol = 8.0 * sys.float_info.epsilon * max(abs(f_min), 0.0)
        if val >= f_max - pos_tol:
            return "pos"
        if val <= f_min + neg_tol:
            return "neg"
        return None

    sampling_done = bool(is_sampling_complete) and w_rem <= 0 and not has_small_miss
    limit_hit_side = _limit_status(f_pred)
    zero_limit_side = _limit_status(f_zero) if ((not hl_deadzone) and (not hl_capped)) else None
    if sampling_done and not is_proxy and not data_degraded and not is_hl:
        sc, sl = "awaiting_settlement", "采样完成，等待结算"
    elif f_pred is not None:
        z_pos = zero_limit_side == "pos"
        z_neg = zero_limit_side == "neg"
        if limit_hit_side == "pos":
            if z_pos and w_rem > 0 and not is_proxy and not has_small_miss and not hl_capped and not hl_deadzone:
                sc, sl = "cap_pos_zero_rem", "剩余溢价归零仍正满"
            else:
                sc, sl = "cap_pos", ("按假设溢价预计正满" if is_sim else "按当前溢价预计正满")
        elif limit_hit_side == "neg":
            if z_neg and w_rem > 0 and not is_proxy and not has_small_miss and not hl_capped and not hl_deadzone:
                sc, sl = "cap_neg_zero_rem", "剩余溢价归零仍负满"
            else:
                sc, sl = "cap_neg", ("按假设溢价预计负满" if is_sim else "按当前溢价预计负满")
        elif f_pred >= 0 and f_max > 0 and f_pred / f_max >= 0.8:
            sc, sl = "approaching_pos", "逼近正满"
        elif f_pred < 0 and f_min < 0 and f_pred / f_min >= 0.8:
            sc, sl = "approaching_neg", "逼近负满"
        else:
            sc, sl = "normal", "正常"
    else:
        sc, sl = "normal", "正常"

    delta_cap = p_cap - p_now_num if (p_cap is not None and p_now_num is not None) else None
    delta_floor = p_floor - p_now_num if (p_floor is not None and p_now_num is not None) else None
    delta_cap_sim = p_cap - used if (is_sim and p_cap is not None) else None
    delta_floor_sim = p_floor - used if (is_sim and p_floor is not None) else None
    return {
        "isSimulated": is_sim,
        "isLocked": sampling_done and not is_proxy and not data_degraded and not is_hl,
        "pBarPred": p_bar_pred,
        "fPred": f_pred,
        "fPredRange": f_range,
        "fPredBoundOp": f_bop,
        "pBarUpper": p_upper,
        "pBarLower": p_lower,
        "upperDegenerate": u_deg,
        "lowerDegenerate": l_deg,
        "pCap": p_cap,
        "pFloor": p_floor,
        "pCapRange": cap_range,
        "pFloorRange": flr_range,
        "pCapBoundOp": cap_bop,
        "pFloorBoundOp": flr_bop,
        "deltaToCap": delta_cap,
        "deltaToFloor": delta_floor,
        "deltaToCapFromAssumed": delta_cap_sim,
        "deltaToFloorFromAssumed": delta_floor_sim,
        "statusCode": sc,
        "statusLabel": sl,
        "pCapLockHint": p_cap is not None and p_cap < 0 and not hl_deadzone,
        "pFloorLockHint": p_floor is not None and p_floor > 0 and not hl_deadzone,
        "lockLikelyText": None,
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
        {"name": "1h_equal_normal", "weightMode": "equal", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 60, "k": 30, "wTot": 60, "wPast": 30, "wRem": 30, "sPast": 30 * 0.002, "pBarPast": 0.002, "pNow": 0.004},
        {"name": "1h_linear_bybit", "weightMode": "linear", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 60, "k": 30, "wTot": 1830, "wPast": 465, "wRem": 1365, "sPast": 465 * 0.002, "pBarPast": 0.002, "pNow": 0.004},
        {"name": "4h_pos_zero_rem_cap", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * 0.06, "pBarPast": 0.06, "pNow": 0.02},
        {"name": "4h_neg_zero_rem_cap", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 210, "wTot": 28920, "wPast": 22155, "wRem": 6765, "sPast": 22155 * -0.06, "pBarPast": -0.06, "pNow": -0.02},
        {"name": "audit_counterexample_not_locked", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "M": 480, "k": 360, "wTot": 115440, "wPast": 64980, "wRem": 50460, "sPast": 0.0035 * 115440 + 0.00001 * 50460, "pBarPast": 0.006226, "pNow": -0.0002},
        {"name": "asymmetric_limits_zero_interest", "intervalHours": 4, "interest8h": 0.0, "fMin": -0.02, "fMax": 0.005, "M": 240, "k": 120, "wTot": 28920, "wPast": 7260, "wRem": 21660, "sPast": 7260 * 0.008, "pBarPast": 0.008, "pNow": 0.009},
        {"name": "sampling_complete_waiting_settlement", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 240, "wTot": 28920, "wPast": 28920, "wRem": 0, "sPast": 28920 * -0.05, "pBarPast": -0.05, "pNow": 0.1, "isSamplingComplete": True},
        {"name": "settled_confirmed", "intervalHours": 4, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 240, "k": 240, "wTot": 28920, "wPast": 28920, "wRem": 0, "sPast": 0.0, "pBarPast": 0.0, "pNow": 0.0, "isSettled": True, "settledFundingRate": -0.02},
        {"name": "expired_period", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 60, "k": 59, "wTot": 60, "wPast": 59, "wRem": 1, "sPast": 0.1, "pBarPast": 0.0017, "pNow": 0.001, "isExpired": True},
        {"name": "insufficient_empty_data", "intervalHours": 1, "interest8h": 0.0001, "fMin": -0.02, "fMax": 0.02, "M": 60, "k": 0, "wTot": 60, "wPast": 0, "wMissing": 59, "wRem": 1, "sPast": 0.0, "pBarPast": None, "pNow": None, "dataSufficient": False},
        {"name": "exact_plateau_degenerate", "intervalHours": 8, "interest8h": 0.0005, "fMin": -0.005, "fMax": 0.0005, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 0.0, "pBarPast": 0.0, "pNow": 0.0},
        {"name": "fmax_below_base_degenerate", "intervalHours": 8, "interest8h": 0.001, "fMin": -0.005, "fMax": 0.0005, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 0.0, "pBarPast": 0.0, "pNow": 0.0},
        {"name": "fmin_above_base_degenerate", "intervalHours": 8, "interest8h": -0.001, "fMin": -0.0005, "fMax": 0.005, "M": 480, "k": 120, "wTot": 115440, "wPast": 7260, "wRem": 108180, "sPast": 0.0, "pBarPast": 0.0, "pNow": 0.0},
        {"name": "invalid_interval_zero", "intervalHours": 0, "interest8h": 0.0001, "fMin": -0.01, "fMax": 0.01, "M": 0, "k": 0, "wTot": 0, "wPast": 0, "wRem": 0, "sPast": 0, "pBarPast": None, "pNow": 0.001},
        {"name": "simulated_zero_remaining", "intervalHours": 8, "interest8h": 0.0001, "fMin": -0.003, "fMax": 0.003, "M": 480, "k": 100, "wTot": 115440, "wPast": 5050, "wRem": 110390, "sPast": 5050 * 0.005, "pBarPast": 0.005, "pNow": 0.009, "assumedRemainingPremium": 0.0},
    ]
    hl_cases = [
        {"name": "hl_pos_normal", "funding": 0.0005, "premium": 0.004, "nowMs": 1797913800000},
        {"name": "hl_neg_normal", "funding": -0.0012, "premium": -0.01, "nowMs": 1797913800000},
        {"name": "hl_deadzone_90pct", "funding": 0.0000125, "premium": 0.0, "nowMs": 1797912000000 + 3240000},
        {"name": "hl_pos_capped", "funding": 0.005, "premium": 0.055, "nowMs": 1797913800000},
        {"name": "hl_neg_capped", "funding": -0.005, "premium": -0.056, "nowMs": 1797913800000},
        {"name": "hl_last_5s", "funding": 0.0008, "premium": 0.009, "nowMs": 1797915595000},
    ]
    t0 = 1797912000000
    weight_cases = [
        {"name": "eq_empty_at_59m", "mode": "equal", "iv": 1, "tStartMs": t0, "nowMs": t0 + 3545000, "windowMode": "start_inclusive", "samples": []},
        {"name": "eq_start_of_period", "mode": "equal", "iv": 1, "tStartMs": t0, "nowMs": t0 + 10000, "windowMode": "start_inclusive", "samples": []},
        {"name": "eq_unclosed_60th", "mode": "equal", "iv": 1, "tStartMs": t0, "nowMs": t0 + 3545000, "windowMode": "start_inclusive", "samples": [{"ts": t0 + i * 60000, "closeTimeMs": t0 + (i + 1) * 60000 - 1, "p": 0.001 * (i + 1)} for i in range(60)]},
        {"name": "lin_interior_gap_fill", "mode": "linear", "iv": 1, "tStartMs": t0, "nowMs": t0 + 305000, "windowMode": "start_inclusive", "samples": [{"ts": t0, "p": 0.001}, {"ts": t0 + 180000, "p": 0.005}, {"ts": t0 + 240000, "p": 0.006}]},
        {"name": "lin_leading_missing_51_53", "mode": "linear", "iv": 1, "tStartMs": t0, "nowMs": t0 + 3545000, "windowMode": "start_inclusive", "samples": [{"ts": t0 + i * 60000, "p": -0.08} for i in (50, 51, 52)]},
        {"name": "lin_dup_unordered_okx", "mode": "linear", "iv": 1, "tStartMs": t0, "nowMs": t0 + 245000, "windowMode": "start_inclusive", "samples": [{"ts": t0 + 120000, "p": 0.003}, {"ts": t0 + 15000, "p": 0.009}, {"ts": t0 + 5000, "p": 0.001}, {"ts": t0 + 60000, "p": 0.002}, {"ts": t0 + 180000, "p": 0.004}]},
        {"name": "gate_end_inclusive", "mode": "linear", "iv": 1, "tStartMs": t0, "nowMs": t0 + 185000, "windowMode": "end_inclusive", "samples": [{"ts": t0, "p": 0.99}, {"ts": t0 + 60000, "p": 0.001}, {"ts": t0 + 120000, "p": 0.002}, {"ts": t0 + 180000, "p": 0.003}]},
        {"name": "null_and_nan_strict", "mode": "equal", "iv": 1, "tStartMs": t0, "nowMs": t0 + 125000, "windowMode": "start_inclusive", "samples": [{"ts": t0, "p": None}, {"ts": t0 + 60000, "p": ""}]},
        {"name": "bad_close_zero_fallback", "mode": "equal", "iv": 1, "tStartMs": t0, "nowMs": t0 + 200, "windowMode": "start_inclusive", "samples": [{"ts": t0, "closeTimeMs": 0, "p": 0.001}]},
        {"name": "close_59999_vs_60000", "mode": "equal", "iv": 1, "tStartMs": t0, "nowMs": t0 + 59999, "windowMode": "start_inclusive", "samples": [{"ts": t0, "closeTimeMs": t0 + 59999, "p": 0.001}, {"ts": t0 + 60000, "closeTimeMs": t0 + 120000, "p": 0.002}]},
        {"name": "confirmed_false_never_closed", "mode": "equal", "iv": 1, "tStartMs": t0, "nowMs": t0 + 120000, "windowMode": "start_inclusive", "samples": [{"ts": t0, "closeTimeMs": t0 + 59999, "confirmed": False, "p": 0.001}]},
    ]
    mode_checks = [
        ("binance", 1, "equal"),
        ("binance", 4, "linear"),
        ("binance", 8, "linear"),
        ("aster", 1, "equal"),
        ("aster", 4, "linear"),
        ("bybit", 1, "linear"),
        ("bybit", 4, "linear"),
        ("okx", 4, "linear"),
        ("gate", 4, "linear"),
        ("bitget", 1, "linear"),
        ("hyperliquid", 1, "equal"),
    ]

    if find_js_runtime() is None:
        return {"ok": False, "reason": "未找到 jsc 或 node 运行时"}

    payload = json.dumps({
        "evalCases": eval_cases,
        "hlCases": hl_cases,
        "weightCases": weight_cases,
        "modeChecks": mode_checks,
    })
    driver_code = f"""
import {{
  getWeightMode,
  computeFundingFromPbar,
  computeCriticalPbars,
  solveRequiredRemainingPremium,
  computeWeightedPremiumState,
  computeHyperliquidState,
  evaluateMarketPrediction,
}} from "{MATH_JS.as_uri()}";
const input = {payload};
const clean = (x) => (typeof x === "number" && !Number.isFinite(x) ? null : x);
const evalOut = input.evalCases.map((c) => ({{
  name: c.name,
  res: evaluateMarketPrediction({{ ...c, pNow: c.pNow === undefined || c.pNow === null ? NaN : c.pNow }}),
}}));
const hlOut = input.hlCases.map((c) => {{
  const st = computeHyperliquidState(c.funding, c.premium, c.nowMs);
  const pred = evaluateMarketPrediction({{ ...st, isHyperliquid: true, hlCapped: st.isCapped, hlDeadzone: st.isDeadzone }});
  return {{ name: c.name, st: {{ ...st, pBarPastLow: clean(st.pBarPastLow), pBarPastHigh: clean(st.pBarPastHigh) }}, pred }};
}});
const weightOut = input.weightCases.map((c) => ({{
  name: c.name,
  res: computeWeightedPremiumState(c.samples, c.iv, {{
    tStartMs: c.tStartMs,
    weightMode: c.mode,
    nowMs: c.nowMs,
    windowMode: c.windowMode,
  }}),
}}));
const modeOut = input.modeChecks.map(([ex, iv]) => getWeightMode(ex, iv));
const out = JSON.stringify({{ evalOut, hlOut, weightOut, modeOut }});
if (typeof print === "function") print(out); else console.log(out);
"""
    runtime_name, js_data = run_js_module(driver_code, timeout=20)

    max_err = 0.0
    # Verify independent piecewise formula matches py_funding_from_pbar on grid
    for n in (1, 2, 4, 8):
        for i8 in (0.0, 0.0001, 0.0002):
            for p_bar in (-0.1, -0.02, -0.0004, 0.0, 0.0001, 0.0006, 0.02, 0.1):
                a = py_funding_from_pbar(p_bar, n, i8, -0.02, 0.005)
                b = independent_piecewise_rate(p_bar, n, i8, -0.02, 0.005)
                max_err = max(max_err, abs(a - b))
                assert abs(a - b) < 1e-15

    for (_, _, exp_mode), got_mode in zip(mode_checks, js_data["modeOut"]):
        assert exp_mode == got_mode, f"weightMode mismatch: {exp_mode} != {got_mode}"

    for c, js_item in zip(eval_cases, js_data["evalOut"]):
        py_res = py_eval_prediction(c)
        js_res = js_item["res"]
        for field in ("fPred", "pBarUpper", "pBarLower", "pCap", "pFloor", "deltaToCap", "deltaToFloor", "deltaToCapFromAssumed", "deltaToFloorFromAssumed"):
            if field in py_res and field in js_res:
                max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{field}", py_res[field], js_res[field]))
        for bfield in ("statusCode", "statusLabel", "isLocked", "lockLikelyText"):
            if bfield in py_res and bfield in js_res:
                assert py_res[bfield] == js_res[bfield], f"{c['name']}.{bfield}: py={py_res[bfield]} js={js_res[bfield]}"

    for c, js_item in zip(hl_cases, js_data["hlOut"]):
        py_st = py_hl_state(c["funding"], c["premium"], c["nowMs"])
        py_pred = py_eval_prediction(py_st)
        js_st = js_item["st"]
        js_pred = js_item["pred"]
        for f in ("k", "M", "wTot", "wPast", "wRem", "isCapped", "isDeadzone", "pBarPastBoundOp", "observedCount", "sampleCountIsEstimated"):
            assert py_st[f] == js_st[f], f"{c['name']}.{f}: py={py_st[f]} js={js_st[f]}"
        for f in ("sPast", "pBarPast", "pBarPastLow", "pBarPastHigh"):
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{f}", py_st[f], js_st[f]))
        for f in ("fPred", "pCap", "pFloor"):
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{f}", py_pred[f], js_pred[f]))
        for f in ("fPredBoundOp", "pCapBoundOp", "pFloorBoundOp"):
            assert py_pred[f] == js_pred[f], f"{c['name']}.{f}: py={py_pred[f]} js={js_pred[f]}"
        for rf in ("fPredRange", "pCapRange", "pFloorRange"):
            if py_pred[rf] is None:
                assert js_pred[rf] is None
            else:
                max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{rf}[0]", py_pred[rf][0], js_pred[rf][0]))
                max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{rf}[1]", py_pred[rf][1], js_pred[rf][1]))

    for c, js_item in zip(weight_cases, js_data["weightOut"]):
        py_st = py_weighted_state(c["samples"], c["iv"], c["tStartMs"], c["mode"], c["nowMs"], window_mode=c["windowMode"])
        js_st = js_item["res"]
        for f in ("weightMode", "M", "k", "observedCount", "filledCount", "missingCount", "leadingMissingCount", "trailingMissingCount", "duplicateCount", "provisionalCount", "isSamplingComplete", "dataSufficient", "dataDegraded"):
            assert py_st[f] == js_st[f], f"{c['name']}.{f}: py={py_st[f]} js={js_st[f]}"
        for f in ("wTot", "wPast", "wMissing", "wRem", "sPast", "pBarPast"):
            max_err = max(max_err, _assert_close_or_none(f"{c['name']}.{f}", py_st[f], js_st[f]))

    total_cases = len(eval_cases) + len(hl_cases) + len(weight_cases) + len(mode_checks)
    return {"ok": True, "runtime": runtime_name, "cases": total_cases, "max_abs_err": max_err}


def run_js_parity_check() -> bool:
    print("=== [1/3] 独立参考公式 & JS <-> Python 核心一致性校验 (< 1e-12) ===")
    res = verify_js_math_parity()
    if not res["ok"]:
        print(f"[SKIP] {res['reason']}")
        return False
    print(f"[PASS] runtime={res['runtime']} cases={res['cases']} max_abs_err={res['max_abs_err']:.3e}")
    return True


def http_json(url: str, method: str = "GET", body: Optional[dict] = None, timeout: int = 12) -> Any:
    hdrs = {"User-Agent": "funding-cap-predictor-verify/2.0"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def calc_period_rate(closes: List[float], interval_hours: float, i8: float, f_min: float, f_max: float, weight_mode: str) -> Tuple[float, float]:
    m = len(closes)
    if weight_mode == "equal":
        p_bar = sum(closes) / m
    else:
        w_tot = m * (m + 1) / 2.0
        p_bar = sum((i + 1) * p for i, p in enumerate(closes)) / w_tot
    return independent_piecewise_rate(p_bar, interval_hours, i8, f_min, f_max), p_bar


def run_tier1_backtest() -> None:
    print("\n=== [2/3] Tier 1 已结算历史周期回归验证 (按各所权重模型) ===")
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

    print(f"{'Venue':<8} {'Symbol':<14} {'N':>3} {'Mode':<6} {'M':>4} {'Pred':>10} {'Actual':>10} {'Err(bp)':>9}")
    print("-" * 74)
    for sym, iv, flr, cap in chosen_binance:
        hist = http_json(f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={sym}&limit=3")
        last = hist[-1]
        t_end = round(int(last["fundingTime"]) / 60000) * 60000
        t_start = t_end - iv * 3600000
        actual = float(last["fundingRate"])
        kl = http_json(f"https://fapi.binance.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&endTime={t_end - 1}&limit=1000")
        closes = [float(x[4]) for x in kl]
        mode = py_weight_mode("binance", iv)
        pred, _ = calc_period_rate(closes, iv, DEFAULT_I8H, flr, cap, mode)
        print(f"{'Binance':<8} {sym:<14} {iv:>2}h {mode:<6} {len(closes):>4} {pred*100:>9.5f}% {actual*100:>9.5f}% {(pred-actual)*10000:>+8.3f}bp")

    for sym in ("BTCUSDT", "INITUSDT"):
        ii = http_json(f"https://api.bybit.com/v5/market/instruments-info?category=linear&symbol={sym}")["result"]["list"][0]
        iv = int(ii["fundingInterval"]) / 60.0
        flr, cap = float(ii["lowerFundingRate"]), float(ii["upperFundingRate"])
        hist = http_json(f"https://api.bybit.com/v5/market/funding/history?category=linear&symbol={sym}&limit=2")["result"]["list"]
        last = hist[0]
        t_end = round(int(last["fundingRateTimestamp"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        actual = float(last["fundingRate"])
        kl = http_json(f"https://api.bybit.com/v5/market/premium-index-price-kline?category=linear&symbol={sym}&interval=1&start={t_start}&end={t_end - 60000}&limit=1000")["result"]["list"]
        kl.sort(key=lambda x: int(x[0]))
        closes = [float(x[4]) for x in kl]
        mode = py_weight_mode("bybit", iv)
        pred, _ = calc_period_rate(closes, iv, DEFAULT_I8H, flr, cap, mode)
        print(f"{'Bybit':<8} {sym:<14} {iv:>2g}h {mode:<6} {len(closes):>4} {pred*100:>9.5f}% {actual*100:>9.5f}% {(pred-actual)*10000:>+8.3f}bp")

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
        kl = http_json(f"https://fapi.asterdex.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&endTime={t_end - 1}&limit=1000")
        closes = [float(x[4]) for x in kl]
        mode = py_weight_mode("aster", iv)
        pred, _ = calc_period_rate(closes, iv, i8, flr, cap, mode)
        print(f"{'Aster':<8} {sym:<14} {iv:>2g}h {mode:<6} {len(closes):>4} {pred*100:>9.5f}% {actual*100:>9.5f}% {(pred-actual)*10000:>+8.3f}bp")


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
        now_ms = int(pi.get("time", time.time() * 1000))
        t_end = round(int(pi["nextFundingTime"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        kl = http_json(f"https://fapi.binance.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&endTime={t_end - 1}&limit=1000")
        samples = [{"ts": int(x[0]), "closeTimeMs": int(x[6]), "p": float(x[4])} for x in kl]
        mode = py_weight_mode("binance", iv)
        st = py_weighted_state(samples, iv, t_start, mode, now_ms)
        p_now = float(kl[-1][4]) if kl else None
        ev = py_eval_prediction({**st, "intervalHours": iv, "interest8h": float(pi["interestRate"]), "fMin": flr, "fMax": cap, "pNow": p_now})
        return {"venue": "Binance", "status": "ok", "contract": sym, "N": iv, "mode": mode, "k": st["k"], "M": st["M"], **ev}

    def probe_bybit() -> Dict[str, Any]:
        cat = catalogs["bybit"]
        sym = next((f"{m}{base}USDT" for m in MULTIPLIERS if f"{m}{base}USDT" in cat), None)
        if not sym:
            return {"venue": "Bybit", "status": "unlisted"}
        ii = cat[sym]
        iv = float(ii["fundingInterval"]) / 60.0
        flr, cap = float(ii["lowerFundingRate"]), float(ii["upperFundingRate"])
        tk_res = http_json(f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={sym}")
        now_ms = int(tk_res.get("time", time.time() * 1000))
        tk = tk_res["result"]["list"][0]
        t_end = round(int(tk["nextFundingTime"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        kl = http_json(f"https://api.bybit.com/v5/market/premium-index-price-kline?category=linear&symbol={sym}&interval=1&start={t_start}&end={t_end - 1}&limit=1000")["result"]["list"]
        kl.sort(key=lambda x: int(x[0]))
        samples = [{"ts": int(x[0]), "p": float(x[4])} for x in kl]
        st = py_weighted_state(samples, iv, t_start, "linear", now_ms)
        p_now = float(kl[-1][4]) if kl else None
        ev = py_eval_prediction({**st, "intervalHours": iv, "interest8h": DEFAULT_I8H, "fMin": flr, "fMax": cap, "pNow": p_now})
        return {"venue": "Bybit", "status": "ok", "contract": sym, "N": iv, "mode": "linear", "k": st["k"], "M": st["M"], **ev}

    def probe_aster() -> Dict[str, Any]:
        cat = catalogs["aster"]
        sym = next((f"{m}{base}USDT" for m in MULTIPLIERS if f"{m}{base}USDT" in cat), None)
        if not sym:
            return {"venue": "Aster", "status": "unlisted"}
        fi = cat[sym]
        iv = float(fi["fundingIntervalHours"])
        flr, cap = float(fi["fundingFeeFloor"]), float(fi["fundingFeeCap"])
        pi = http_json(f"https://fapi.asterdex.com/fapi/v1/premiumIndex?symbol={sym}")
        now_ms = int(pi.get("time", time.time() * 1000))
        t_end = round(int(pi["nextFundingTime"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        kl = http_json(f"https://fapi.asterdex.com/fapi/v1/premiumIndexKlines?symbol={sym}&interval=1m&startTime={t_start}&endTime={t_end - 1}&limit=1000")
        samples = [{"ts": int(x[0]), "closeTimeMs": int(x[6]), "p": float(x[4])} for x in kl]
        mode = py_weight_mode("aster", iv)
        st = py_weighted_state(samples, iv, t_start, mode, now_ms)
        p_now = float(kl[-1][4]) if kl else None
        ev = py_eval_prediction({**st, "intervalHours": iv, "interest8h": float(pi["interestRate"]), "fMin": flr, "fMax": cap, "pNow": p_now})
        return {"venue": "Aster", "status": "ok", "contract": sym, "N": iv, "mode": mode, "k": st["k"], "M": st["M"], **ev}

    def probe_okx() -> Dict[str, Any]:
        cat = catalogs["okx"]
        sym = next((f"{m}{base}-USDT-SWAP" for m in MULTIPLIERS if f"{m}{base}-USDT-SWAP" in cat), None)
        if not sym:
            return {"venue": "OKX", "status": "unlisted"}
        fr = http_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={sym}")["data"][0]
        now_ms = int(fr.get("ts", time.time() * 1000))
        t_end = round(int(fr["fundingTime"]) / 60000) * 60000
        prev_t = int(fr["prevFundingTime"])
        iv = max(1.0, round((t_end - prev_t) / 3600000.0, 2))
        t_start = int(t_end - iv * 3600000)
        by_ts: Dict[int, float] = {}
        after = ""
        for _ in range(10):
            url = f"https://www.okx.com/api/v5/public/premium-history?instId={sym}&limit=100" + (f"&after={after}" if after else "")
            rows = http_json(url)["data"]
            if not rows:
                break
            oldest = min(int(r["ts"]) for r in rows)
            for r in rows:
                by_ts[int(r["ts"])] = float(r["premium"])
            if oldest <= t_start or str(oldest) == after:
                break
            after = str(oldest)
        samples = [{"ts": t, "p": p} for t, p in sorted(by_ts.items())]
        st = py_weighted_state(samples, iv, t_start, "linear", now_ms)
        p_now = float(fr["premium"]) if fr.get("premium") not in (None, "") else (samples[-1]["p"] if samples else None)
        ev = py_eval_prediction({**st, "intervalHours": iv, "interest8h": float(fr["interestRate"]), "fMin": float(fr["minFundingRate"]), "fMax": float(fr["maxFundingRate"]), "pNow": p_now})
        return {"venue": "OKX", "status": "ok", "contract": sym, "N": iv, "mode": "linear", "k": st["k"], "M": st["M"], "note": fr.get("method"), **ev}

    def probe_gate() -> Dict[str, Any]:
        cat = catalogs["gate"]
        sym = next((f"{m}{base}_USDT" for m in MULTIPLIERS if f"{m}{base}_USDT" in cat), None)
        if not sym:
            return {"venue": "Gate", "status": "unlisted"}
        ct = http_json(f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{sym}")
        iv = float(ct["funding_interval"]) / 3600.0
        t_end = round(int(ct["funding_next_apply"]) * 1000 / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        now_ms = int(time.time() * 1000)
        rows = http_json(f"https://api.gateio.ws/api/v4/futures/usdt/premium_index?contract={sym}&interval=1m&from={t_start // 1000}&to={min(t_end, now_ms) // 1000}&limit=1000")
        samples = [{"ts": int(r["t"]) * 1000, "p": float(r["c"])} for r in rows]
        st = py_weighted_state(samples, iv, t_start, "linear", now_ms, window_mode="end_inclusive")
        p_now = samples[-1]["p"] if samples else None
        lim = abs(float(ct["funding_rate_limit"]))
        ev = py_eval_prediction({**st, "intervalHours": iv, "interest8h": float(ct["interest_rate"]) / 3.0, "fMin": -lim, "fMax": lim, "pNow": p_now})
        return {"venue": "Gate", "status": "ok", "contract": sym, "N": iv, "mode": "linear", "k": st["k"], "M": st["M"], **ev}

    def probe_bitget() -> Dict[str, Any]:
        cat = catalogs["bitget"]
        sym = next((f"{m}{base}USDT" for m in MULTIPLIERS if f"{m}{base}USDT" in cat), None)
        if not sym:
            return {"venue": "Bitget", "status": "unlisted"}
        fr_res = http_json(f"https://api.bitget.com/api/v2/mix/market/current-fund-rate?symbol={sym}&productType=USDT-FUTURES")
        now_ms = int(fr_res.get("requestTime", time.time() * 1000))
        fr = fr_res["data"][0]
        iv = float(fr["fundingRateInterval"])
        t_end = round(int(fr["nextUpdate"]) / 60000) * 60000
        t_start = int(t_end - iv * 3600000)
        rows = http_json(f"https://api.bitget.com/api/v3/market/candles?category=USDT-FUTURES&symbol={sym}&interval=1m&type=premium&limit=1000")["data"]
        samples = sorted(
            [{"ts": int(r[0]), "p": float(r[4])} for r in rows],
            key=lambda s: s["ts"],
        )
        st = py_weighted_state(samples, iv, t_start, "linear", now_ms)
        p_now = samples[-1]["p"] if samples else None
        ev = py_eval_prediction({**st, "intervalHours": iv, "interest8h": DEFAULT_I8H, "fMin": float(fr["minFundingRate"]), "fMax": float(fr["maxFundingRate"]), "pNow": p_now})
        return {"venue": "Bitget", "status": "ok", "contract": sym, "N": iv, "mode": "linear", "k": st["k"], "M": st["M"], **ev}

    def probe_hl() -> Dict[str, Any]:
        hl_map = catalogs["hl"]
        hit = next((hl_map[c] for c in (base, f"k{base}", f"1000{base}", f"10000{base}") if c in hl_map), None)
        if not hit:
            return {"venue": "HL", "status": "unlisted"}
        name, ctx = hit
        st = py_hl_state(float(ctx["funding"]), float(ctx["premium"]), int(time.time() * 1000))
        ev = py_eval_prediction(st)
        note = "capped" if st["isCapped"] else ("deadzone" if st["isDeadzone"] else "normal")
        return {"venue": "HL", "status": "ok", "contract": name, "N": 1, "mode": "equal", "k": st["k"], "M": st["M"], "note": note, **ev}

    fns = [probe_binance, probe_bybit, probe_aster, probe_okx, probe_gate, probe_bitget, probe_hl]
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        return [f.result() for f in [ex.submit(fn) for fn in fns]]


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify funding-cap formulas and 7-exchange live parsing.")
    parser.add_argument("--offline", action="store_true", help="Run only offline JS/Python formula parity checks.")
    args = parser.parse_args()

    ok_parity = run_js_parity_check()
    if not ok_parity:
        return 1
    if args.offline:
        return 0
    run_tier1_backtest()

    print("\n=== [3/3] 7 所并发解析实盘验证 (BTC / INIT / PEPE / 已下架 MATIC / 不存在币容错) ===")
    bybit_cat: Dict[str, Any] = {}
    by_cursor = ""
    for _ in range(4):
        by_url = "https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000" + (
            f"&cursor={urllib.parse.quote(by_cursor, safe='')}" if by_cursor else ""
        )
        by_res = http_json(by_url)["result"]
        for x in by_res.get("list") or []:
            if x.get("status") == "Trading":
                bybit_cat[x["symbol"]] = x
        by_cursor = by_res.get("nextPageCursor") or ""
        if not by_cursor:
            break
    bn_ei = {
        s["symbol"]
        for s in http_json("https://fapi.binance.com/fapi/v1/exchangeInfo").get("symbols", [])
        if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT"
    }
    catalogs = {
        "binance": {x["symbol"]: x for x in http_json("https://fapi.binance.com/fapi/v1/fundingInfo") if x["symbol"] in bn_ei},
        "bybit": bybit_cat,
        "aster": {x["symbol"]: x for x in http_json("https://fapi.asterdex.com/fapi/v1/fundingInfo")},
        "okx": {x["instId"]: x for x in http_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP")["data"] if x.get("state") == "live"},
        "gate": {x["name"]: x for x in http_json("https://api.gateio.ws/api/v4/futures/usdt/contracts") if x.get("status") == "trading"},
        "bitget": {x["symbol"]: x for x in http_json("https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES")["data"] if x.get("symbolStatus") == "normal"},
        "hl": {},
    }
    hl_raw = http_json("https://api.hyperliquid.xyz/info", method="POST", body={"type": "metaAndAssetCtxs"})
    for u, c in zip(hl_raw[0]["universe"], hl_raw[1]):
        if u.get("isDelisted") is True:
            continue
        catalogs["hl"][u["name"]] = (u["name"], c)

    all_ok = True
    for sym in ("BTC", "INIT", "PEPE", "NONEXISTENTXYZ999"):
        print(f"\n-- Symbol: {sym} --")
        rows = probe_all_7_for_symbol(sym, catalogs)
        for r in rows:
            if r["status"] == "ok":
                f_str = f"{r['fPred']*100:>+8.4f}%" if r["fPred"] is not None else "   N/A   "
                p_cap_s = f"{r['pCap']*100:+.2f}%" if r["pCap"] is not None else "NONE"
                p_flr_s = f"{r['pFloor']*100:+.2f}%" if r["pFloor"] is not None else "NONE"
                extra = f" [{r['statusLabel']}]" + (f" [{r['note']}]" if r.get("note") else "")
                print(
                    f"  {r['venue']:<8} {r['contract']:<16} N={r['N']:g}h {r['mode']:<6} k={r['k']:>3}/{r['M']:<3} "
                    f"F_pred={f_str} p_cap={p_cap_s:<9} p_floor={p_flr_s:<9}{extra}"
                )
            elif r["status"] == "unlisted":
                print(f"  {r['venue']:<8} UNLISTED")
                if sym != "NONEXISTENTXYZ999":
                    all_ok = False
            else:
                print(f"  {r['venue']:<8} ERROR: {r}")
                all_ok = False
    if "MATIC" in catalogs["hl"]:
        print("[FAIL] Hyperliquid isDelisted MATIC was not filtered")
        all_ok = False
    if not all_ok:
        print("\n[FAIL] 部分预期已上架标的未命中或解析失败")
        return 1
    print("\n[PASS] 全部 7 所并发解析验证通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
